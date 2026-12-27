"""CPU and network of the YCSB machine, and which side they point to."""

import csv
import sys
import tempfile
import time
import unittest
import zipfile
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from dbmetron import client, experiment, export, metrics
from dbmetron.api import create_app
from dbmetron.job import Job
from dbmetron.settings import write_json
from dbmetron.workloads import ycsb


def reading(at, busy, total, rx=0, tx=0, speed=1000, ycsb_s=None, pid=7):
    return {
        "at": at,
        "busy": busy,
        "total": total,
        "cpus": 4,
        "ycsb": ((pid, 1.0), ycsb_s) if ycsb_s is not None else None,
        "nics": {"eth0": (rx, tx, speed)},
    }


class Samples(unittest.TestCase):
    def test_rates_between_two_readings(self):
        row = client.delta(
            reading(10, 100, 400, 0, 0, ycsb_s=2),
            reading(15, 110, 420, 62_500_000, 6_250_000, ycsb_s=12),
        )
        self.assertEqual(row["cpu_pct"], 50)
        self.assertEqual(row["ycsb_cpu_cores"], 2)
        self.assertEqual((row["rx_mbps"], row["tx_mbps"]), (100, 10))
        self.assertEqual((row["link_mbps"], row["link_pct"]), (1000, 10))

    def test_missing_values_are_not_zero(self):
        row = client.delta(
            reading(0, 0, 0, speed=0, ycsb_s=50), reading(5, 1, 20, speed=0)
        )
        for key in ("ycsb_cpu_cores", "link_pct", "link_mbps"):
            self.assertNotIn(key, row)
        # A second YCSB process must not be compared with the first one.
        row = client.delta(
            reading(0, 0, 0, ycsb_s=50), reading(5, 1, 20, ycsb_s=1, pid=8)
        )
        self.assertNotIn("ycsb_cpu_cores", row)
        # Counters that restarted give no rate.
        row = client.delta(reading(0, 0, 0, rx=100), reading(5, 1, 20, rx=5))
        self.assertNotIn("rx_mbps", row)

    def test_busiest_interface_decides_the_link_usage(self):
        a, b = reading(0, 0, 0), reading(1, 1, 4)
        a["nics"] = {"eth0": (0, 0, 1000), "eth1": (0, 0, 1000)}
        b["nics"] = {"eth0": (112_500_000, 0, 1000), "eth1": (0, 0, 1000)}
        row = client.delta(a, b)
        self.assertEqual((row["link_pct"], row["link_mbps"]), (90, 2000))

    def test_summary_weights_by_time(self):
        rows = [
            {"phase": "before", "interval_s": 1, "logical_cpus": 4, "cpu_pct": 100},
            {"phase": "before", "interval_s": 9, "logical_cpus": 4, "cpu_pct": 50},
        ]
        stats = client.summarize(rows)["before"]
        self.assertEqual((stats["cpu_pct_mean"], stats["cpu_pct_peak"]), (55, 100))
        self.assertNotIn("link_pct_mean", stats)

    def test_route_to_this_machine_is_shared(self):
        self.assertTrue(client.routes(["127.0.0.1"])[1])


class Assessment(unittest.TestCase):
    def code(self, cpu, node=None, link=5, **kw):
        nodes = {} if node is None else {"n1": {"cpu_pct_mean": node}}
        return client.assess({"cpu_pct_mean": cpu, "link_pct_mean": link}, nodes, **kw)

    def test_every_finding(self):
        self.assertEqual(self.code(85, 30)["code"], "client")
        self.assertEqual(self.code(20, 30, link=93)["code"], "client")
        self.assertEqual(self.code(20, 95)["code"], "nodes")
        self.assertEqual(self.code(85, 95)["code"], "both")
        self.assertEqual(self.code(20, 30)["code"], "open")
        self.assertEqual(self.code(20, 30, target_pct=99)["code"], "target")
        self.assertEqual(self.code(20, 30, target_pct=70)["code"], "open")
        self.assertEqual(self.code(20)["code"], "headroom")
        self.assertEqual(self.code(95, 95, shared=True)["code"], "shared")
        self.assertIsNone(self.code(None))

    def test_busy_disk_counts_for_the_nodes_and_unknown_link_is_stated(self):
        found = client.assess(
            {"cpu_pct_mean": 10},
            {"n1": {"cpu_pct_mean": 10, "disk_util_pct_mean": 92}},
        )
        self.assertEqual(found["code"], "nodes")
        self.assertIn("n1 (disk 92%)", found["text"])
        self.assertIn("link speed", found["text"])

    def test_a_stalled_disk_comes_first(self):
        rows = [
            dict(
                phase="load",
                node="n1",
                interface="eth0",
                interval_s=5,
                disk_util_pct=util,
                disk_iops=iops,
            )
            for util, iops in ((20, 172), (100, 4.8), (99.9, 0.2), (100, 250), (0, 0))
        ]
        row = metrics.summarize(rows)["load"]["n1"]
        self.assertEqual(row["disk_stall_s"], 10)
        found = client.assess({"cpu_pct_mean": 10}, {"n1": row})
        self.assertEqual(found["code"], "stall")
        self.assertIn("n1 (10 s)", found["text"])
        self.assertNotIn("disk_stall_s", metrics.summarize(rows[:1])["load"]["n1"])

    def test_live_uses_only_the_current_phase(self):
        def row(phase, at, cpu, **kw):
            return {
                "phase": phase,
                "elapsed_s": at,
                "interval_s": 5,
                "cpu_pct": cpu,
                "logical_cpus": 4,
                **kw,
            }

        job = Job()
        job.timer = SimpleNamespace(test={"target": 1000})
        job.client = {
            "rows": deque([row("load", 5, 99), row("before", 10, 20, link_pct=1)]),
            "shared": False,
            "error": None,
        }
        job.trends = {"n1": deque([row("load", 5, 99), row("before", 10, 30)])}
        job.series = [{"phase": "before", "ops": 990, "elapsed_s": 10}]
        data = client.live(job)
        self.assertEqual(data["assessment"]["code"], "target")
        self.assertEqual(len(data["trend"]), 2)


class Recording(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.job = Job()

    def test_monitor_follows_phases_and_appends(self):
        path = self.folder / "client.csv"
        result = {}
        with patch.object(client, "JOB", self.job):
            for phases in (("load",), ("startup", "before")):
                m = client.ClientMonitor(
                    [{"ip": "127.0.0.1"}],
                    path,
                    time.monotonic(),
                    "r",
                    "cassandra",
                    phases[0],
                )
                for phase in phases[1:]:
                    time.sleep(0.15)
                    m.switch(phase)
                time.sleep(0.15)
                m.finish(result)
        self.assertEqual(set(result["client"]), {"load", "startup", "before"})
        self.assertNotIn("client_warning", result)
        with path.open(newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual([r["phase"] for r in rows], ["load", "startup", "before"])
        self.assertTrue(all(r["cpu_pct"] and r["interface"] for r in rows))

    def test_failure_is_reported_and_does_not_raise(self):
        for change in (
            patch.object(client, "psutil", None),
            patch.object(client, "read", side_effect=OSError("denied")),
        ):
            result = {}
            with patch.object(client, "JOB", self.job), change:
                client.ClientMonitor(
                    [{"ip": "127.0.0.1"}],
                    self.folder / "none.csv",
                    0,
                    "r",
                    "x",
                    "load",
                ).finish(result)
            self.assertTrue(result["client_warning"])
            self.assertEqual(self.job.client["error"], result["client_warning"])

    def test_spawn_publishes_the_ycsb_process(self):
        db = Mock(binding="b", key="cassandra")
        db.properties.return_value = {}
        t = {
            "threads": 1,
            "load_threads": 1,
            "target": 0,
            "gb": 1,
            "distribution": "uniform",
            "workload": "A",
        }
        with (
            patch.object(ycsb, "JOB", self.job),
            patch.object(ycsb.shutil, "which", return_value=sys.executable),
            patch.object(ycsb.subprocess, "Popen") as popen,
        ):
            popen.return_value.pid = 4321
            ycsb.spawn(db, [], t, True)
        self.assertEqual(self.job.ycsb_pid, 4321)

    def test_measured_without_ssh(self):
        store = Mock()
        store.db.container = ""
        store.db.key = "cassandra"
        data = {
            "cold_start": True,
            "warmup": 0,
            "threads": 8,
            "before": 1,
            "action": "none",
        }
        meta = {
            "id": "r",
            "measurement": {"host_monitoring": False},
            "events": [],
            "result": {},
        }

        def wait(n, **kw):
            time.sleep(0.2)
            self.job.series.append(
                {"phase": "before", "ops": 100, "errors": 0, "boundary": 0}
            )

        with (
            patch.object(experiment, "JOB", self.job),
            patch.object(client, "JOB", self.job),
            patch.object(ycsb, "Traffic") as traffic,
        ):
            traffic.return_value.wait.side_effect = wait
            experiment.measure(
                store,
                [{"name": "n1", "ip": "127.0.0.1"}],
                None,
                data,
                meta,
                self.folder,
            )
        stats = meta["result"]["client"]["before"]
        self.assertEqual(stats["assessment"]["code"], "shared")
        # The controller never appears as a database node.
        self.assertEqual(meta["result"]["resources"], {})


class Outputs(unittest.TestCase):
    def test_download_and_workbook(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            app = create_app(root).test_client()
            folder = root / "runs" / "r1"
            folder.mkdir(parents=True)
            stats = {
                "interface": "eth0",
                "samples": 3,
                "cpu_pct_mean": 91.5,
                "assessment": {"code": "client", "text": "Near its limit."},
            }
            write_json(
                folder / "run.json",
                {
                    "id": "r1",
                    "status": "done",
                    "complete": True,
                    "engine": "cassandra",
                    "result": {"client": {"before": stats}},
                },
            )
            (folder / "client.csv").write_text(
                "run_id,engine,elapsed_s,phase,interface,cpu_pct\nr1,cassandra,5,before,eth0,91.5\n"
            )
            self.assertIn("client.csv", app.get("/api/runs").get_json()[0]["files"])
            with app.get("/api/runs/r1/client.csv") as response:
                self.assertEqual(response.status_code, 200)
            with (
                export.workbook(root / "runs", ["r1"]) as output,
                zipfile.ZipFile(output) as z,
            ):
                self.assertIn(b'name="YCSB machine"', z.read("xl/workbook.xml"))
                sheets = b"".join(
                    z.read(name)
                    for name in z.namelist()
                    if name.startswith("xl/worksheets/")
                )
            self.assertIn(b"Near its limit.", sheets)
            # One value in the summary and one in the samples.
            self.assertEqual(sheets.count(b"<v>91.5</v>"), 2)


if __name__ == "__main__":
    unittest.main()
