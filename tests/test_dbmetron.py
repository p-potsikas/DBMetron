"""Offline regression and extension tests. No SSH, Java or Docker required."""

import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dbmetron import cluster, experiment, metrics
from dbmetron.adapters import ADAPTERS
from dbmetron.adapters.base import Adapter
from dbmetron.adapters.cassandra import Cassandra, compactions, folder
from dbmetron.api import create_app
from dbmetron.job import JOB, Cancelled
from dbmetron.settings import LabError, Store, number, read_json, write_json
from dbmetron.workloads import ycsb

NODE = {
    "name": "n1",
    "ip": "192.0.2.1",
    "user": "lab",
    "data_dir": "/data",
    "mem_gb": 8,
    "heap_gb": 3,
    "cpus": "0-1",
}
NODES = [{**NODE, "name": f"n{i}", "ip": f"192.0.2.{i}"} for i in range(1, 4)]
LINE = (
    "2026-12-26 07:31:45:012 5 sec: 6400 operations; 1,280.6 current ops/sec; "
    "[READ: Count=100, Max=5123, Min=17, Avg=124.11, 90=201, 99=1423, 99.9=3121, 99.99=5123] "
    "[Intended-READ: Count=100, Max=7777, Min=21, Avg=420, 90=422, 99=2243, 99.9=6156, 99.99=7777] "
    "[UPDATE-FAILED: Count=3, Max=111, Min=17] [Intended-UPDATE-FAILED: Count=3, Max=312, Min=12]"
)


class Measurements(unittest.TestCase):
    def test_real_format_and_units(self):
        r = ycsb.parse_status(LINE, False)
        self.assertEqual((r["sec"], r["ops"], r["errors"]), (5, 1280.6, 3))
        self.assertEqual(r["read_p99_ms"], 1.423)
        self.assertEqual(r["read_p999_ms"], 3.121)
        self.assertEqual(r["read_p9999_ms"], 5.123)
        self.assertNotIn("update_p99_ms", r)

    def test_intended_never_silently_substituted(self):
        self.assertEqual(ycsb.parse_status(LINE, True)["read_p99_ms"], 2.243)
        self.assertNotIn(
            "read_p99_ms", ycsb.parse_status(LINE.split("[Intended")[0], True)
        )

    def test_skip_startup_noise(self):
        self.assertIsNone(ycsb.parse_status(LINE.replace("5 sec", "0 sec"), False))
        self.assertIsNone(ycsb.parse_status("[OVERALL], Throughput, 17.4", False))

    def test_window_summary(self):
        rows = [
            dict(phase=p, ops=v, errors=1, read_p99_ms=v, boundary=0)
            for p, v in [
                ("warmup", 300),
                ("before", 5),
                ("before", 3),
                ("before", 10),
                ("after", 9),
            ]
        ]
        a = ycsb.summarize(rows)
        self.assertEqual(set(a), {"before", "after"})
        self.assertEqual(a["before"]["read_p99_median_ms"], 5)
        self.assertEqual(a["before"]["read_p99_worst_ms"], 10)
        self.assertEqual(a["before"]["errors"], 3)

    def test_host_and_cgroup_units(self):
        a = dict(at=20, cpu=[0] * 8, rx=30, tx=55, nic="ens3", cg="box", usage=100)
        b = dict(
            at=22,
            cpu=[20, 0, 10, 55, 5, 0, 5, 5],
            rx=2_000_030,
            tx=1_000_055,
            nic="ens3",
            total=8192,
            used=4096,
            cg="box",
            usage=3_000_100,
            memory=2**21,
        )
        row = metrics.delta(a, b)
        self.assertEqual(
            [row[k] for k in metrics.METRICS], [35, 5, 5, 4, 50, 8, 4, 1.5, 2]
        )
        with self.assertRaises(ValueError):
            metrics.delta(a, {**b, "at": 19})
        reset = metrics.delta(a, {**b, "rx": 5, "cg": "new"})
        self.assertNotIn("rx_mbps", reset)
        self.assertNotIn("container_cpu_cores", reset)

    def test_time_weighting_and_missing_values(self):
        data = [
            dict(
                node=n,
                phase="before",
                interval_s=d,
                cpu_pct=c,
                interface="lo",
                tx_bytes=120,
            )
            for n, d, c in [("n1", 1, 100), ("n1", 4, 0), ("n2", 5, 83)]
        ]
        r = metrics.summarize(data)["before"]
        self.assertEqual(r["n1"]["cpu_pct_mean"], 20)
        self.assertEqual(r["n1"]["tx_bytes"], 240)
        self.assertEqual(r["n2"]["cpu_pct_peak"], 83)
        self.assertNotIn("container_ram_mib_mean", r["n2"])

    def test_cassandra_5_compaction_output(self):
        for text in [
            "pending tasks: 4",
            "pending tasks                   4\ncompactions completed 15",
        ]:
            with patch("dbmetron.adapters.cassandra.nodetool", return_value=text):
                self.assertEqual(compactions(NODE), 4)
        with patch("dbmetron.adapters.cassandra.nodetool", return_value="unexpected"):
            with self.assertRaises(LabError):
                compactions(NODE)


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = Cassandra()
        self.s = Store(self.db, self.root)
        self.s.save({"nodes": NODES})
        self.s.update(active=["n1", "n2"])
        JOB.series = []
        JOB.log = []
        JOB.latest = {}
        JOB.run_id = None
        JOB.status = "idle"
        JOB.cancelled.clear()


class Config(Fixture):
    def test_only_cassandra(self):
        self.assertEqual(list(ADAPTERS), ["cassandra"])
        self.assertEqual(folder(NODE), "/data/cassbench")

    def test_legacy_config_and_state(self):
        write_json(
            self.root / "config.json",
            {
                "nodes": [NODE],
                "cluster": {
                    "name": "original",
                    "version": "5.0",
                    "num_tokens": 16,
                    "stream_mib": 24,
                },
            },
        )
        write_json(
            self.root / "state.json",
            {"active": ["n1"], "dataset": {"gb": 5, "rf": 1, "compression": False}},
        )
        self.assertEqual(self.s.config()["cluster"]["name"], "original")
        self.assertFalse(experiment.plan(self.s, self.s.test({}))["load"])

    def test_network_and_ssh_input_guards(self):
        for key, val in [
            ("ip", "bad"),
            ("user", "-x"),
            ("data_dir", "/data/../var"),
            ("data_dir", "/"),
            ("data_dir", "/."),
            ("cpus", "1;2"),
            ("heap_gb", 8),
            ("mem_gb", 3.9),
        ]:
            with self.subTest(key=key), self.assertRaises(LabError):
                self.s.validate({"nodes": [{**NODE, key: val}]})
        with self.assertRaises(LabError):
            self.s.validate({"nodes": [NODE, NODE]})
        with self.assertRaises(LabError):
            self.s.save({"nodes": []})

    def test_cluster_rules(self):
        for action, node, rf in [
            ("add", "n1", 1),
            ("remove", "n1", 1),
            ("remove", "n3", 1),
            ("remove", "n2", 2),
            ("none", "", 3),
        ]:
            with self.assertRaises(LabError):
                self.s.test({"node": node, "action": action, "rf": rf})
        self.assertEqual(
            self.s.test({"action": "add", "node": "n3", "rf": 2})["node"], "n3"
        )
        self.s.update(stopped=True)
        with self.assertRaises(LabError):
            self.s.test({})

    def test_request_distribution_and_mix(self):
        for name, reads in [("A", 0.5), ("B", 0.95), ("C", 1)]:
            t = self.s.test(
                {"workload": name, "distribution": "zipfian", "gb": 2, "target": 1200}
            )
            props = ycsb.props(self.db, [NODE], t)
            self.assertEqual(props["readproportion"], reads)
            self.assertEqual(props["requestdistribution"], "zipfian")
            self.assertEqual(props["recordcount"], 2_000_000)
            self.assertEqual(props["measurement.interval"], "both")
            self.assertEqual(props["cassandra.readconsistencylevel"], "ONE")

    def test_ssh_launch(self):
        with patch("dbmetron.adapters.cassandra.sh") as sh:
            self.db.launch(NODES[1], NODES[0], self.s.config()["cluster"])
            cmd = sh.call_args.args[1]
            for part in [
                "--name cassbench",
                "cassandra:5.0",
                "CASSANDRA_SEEDS=192.0.2.1",
                "/data/cassbench:/var/lib/cassandra",
                "--memory=8g",
            ]:
                self.assertIn(part, cmd)

    def test_preflight_guards_keyspaces_before_decommission(self):
        status = "UN  192.0.2.1  1 GB\nUN  192.0.2.2  1 GB"
        line = json.dumps(
            {
                "keyspace_name": "system_distributed",
                "replication": {
                    "class": "org.apache.cassandra.locator.SimpleStrategy",
                    "replication_factor": "3",
                },
            }
        )
        with patch("dbmetron.adapters.cassandra.sh", return_value=line):
            with self.assertRaisesRegex(LabError, "system_distributed"):
                self.db.preflight(NODES[:2], {"action": "remove"}, status)
            self.db.preflight(NODES[:2], {"action": "none"}, status)
        with self.assertRaises(LabError):
            self.db.preflight(NODES[:2], {"action": "none"}, status.replace("UN", "DN"))

    def test_no_drop_before_space_check(self):
        with patch("dbmetron.adapters.cassandra.sh", return_value="0G") as sh:
            with self.assertRaises(LabError):
                self.db.prepare([NODE], self.s.test({}))
            self.assertNotIn("DROP", str(sh.call_args_list))

    def test_wiping_nonmember_keeps_dataset(self):
        self.s.update(dataset={"gb": 1})
        with patch.object(self.db, "wipe"):
            cluster.wipe(self.s, ["n3"])
        self.assertEqual(self.s.state()["dataset"], {"gb": 1})


class Web(Fixture):
    def setUp(self):
        super().setUp()
        self.client = create_app(self.root).test_client()

    def test_catalog_and_html(self):
        info = self.client.get("/api/engines").get_json()
        self.assertEqual(list(info["engines"]), ["cassandra"])
        self.assertIn("heap_gb", info["engines"]["cassandra"]["node"])
        self.assertEqual(self.client.get("/api/config?engine=other").status_code, 400)
        with self.client.get("/") as resp:
            self.assertIn("DBMetron", resp.get_data(as_text=True))

    def test_cross_origin(self):
        self.assertEqual(self.client.post("/api/test", data="x").status_code, 415)
        self.assertEqual(
            self.client.get(
                "/api/config", headers={"Host": "test.invalid"}
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/api/config", json={}, headers={"Origin": "http://test.invalid"}
            ).status_code,
            403,
        )

    def test_destructive_guards(self):
        with patch.object(JOB, "start") as start:
            self.assertTrue(self.client.post("/api/plan", json={}).get_json()["load"])
            self.assertEqual(self.client.post("/api/test", json={}).status_code, 400)
            for names in [[], ["n1"], ["ghost"], None]:
                self.assertEqual(
                    self.client.post(
                        "/api/cluster/wipe", json={"names": names}
                    ).status_code,
                    400,
                )
            start.assert_not_called()
            reset = self.client.post("/api/plan", json={}).get_json()["reset"]
            self.assertEqual(reset["keyspaces"], ["ycsb"])
            args = dict(confirm_load=True)
            self.assertEqual(self.client.post("/api/test", json=args).status_code, 400)
            args.update(confirm_calibration=True, confirm_reset=reset)
            self.assertEqual(
                self.client.post(
                    "/api/test", json={**args, "cold_start": True}
                ).status_code,
                400,
            )
            self.assertEqual(
                self.client.post(
                    "/api/test",
                    json={
                        **args,
                        "cold_start": True,
                        "confirm_restart": reset["nodes"],
                        "sudo_passwords": {reset["nodes"][0]: "test-secret"},
                    },
                ).status_code,
                200,
            )
            start.assert_called_once()
            t = start.call_args.args[-2]
            self.assertTrue(t["reload"])
            self.assertTrue(t["cold_start"])
            self.assertEqual(t["warmup"], 0)
            self.assertEqual(t["calibration"]["repeats"], 5)
            self.assertNotIn("test-secret", str(t))

    def test_manual_requires_visible_counts_and_reset_confirmation(self):
        reset = self.client.post("/api/plan", json={}).get_json()["reset"]
        args = dict(
            thread_mode="manual",
            threads=33,
            load_threads=42,
            confirm_load=True,
            confirm_reset=reset,
        )
        with patch.object(JOB, "start") as start:
            for changes in (
                {"threads": None},
                {"threads": 0},
                {"load_threads": 4097},
                {"thread_mode": "other"},
                {"confirm_reset": None},
                {"confirm_load": False},
            ):
                self.assertEqual(
                    self.client.post("/api/test", json={**args, **changes}).status_code,
                    400,
                )
            self.assertEqual(
                self.client.post(
                    "/api/test", json={k: v for k, v in args.items() if k != "threads"}
                ).status_code,
                400,
            )
            start.assert_not_called()
            self.assertEqual(self.client.post("/api/test", json=args).status_code, 200)
            test = start.call_args.args[-2]
            self.assertNotIn("calibration", test)
            self.assertEqual((test["load_threads"], test["threads"]), (42, 33))
            self.assertTrue(test["reload"])

    def test_legacy_history_downloads(self):
        p = self.s.runs / "old_1"
        p.mkdir()
        write_json(
            p / "run.json", {"test": {"action": "none"}, "nodes": [], "complete": True}
        )
        (p / "series.csv").write_text("sec,phase\n")
        meta = self.client.get("/api/runs").get_json()[0]
        self.assertEqual(meta["files"], ["series.csv", "run.json"])
        self.assertEqual(meta["engine"], "cassandra")
        self.assertEqual(
            self.client.get("/api/runs/old_1/config.json").status_code, 404
        )
        self.assertEqual(self.client.get("/api/runs/../run.json").status_code, 404)
        with self.client.get("/api/runs/old_1/series.csv") as resp:
            self.assertEqual(resp.status_code, 200)


class Stub(Adapter):
    """Test double for the extension contract. Never registered by the app."""

    key = "stub"
    label = "Fixture"
    binding = "test.Binding"
    container = "test_db"
    test_fields = {"copies": number("Copies", 1, 1, 2)}
    dataset_fields = ("gb", "copies")
    actions = {"none": "none", "add": "add", "remove": "remove"}

    def properties(self, nodes, t):
        return {"fixture": "ok"}

    def launch(self, *args):
        pass

    def status(self, *args):
        return "ok"

    def prepare(self, *args):
        pass

    def wipe(self, *args):
        pass

    def stop(self, *args):
        pass

    def stage(self, *args):
        pass

    def leave(self, *args):
        pass


class EngineContract(Fixture):
    def setUp(self):
        super().setUp()
        inventory = patch("dbmetron.environment.collect", return_value={})
        inventory.start()
        self.addCleanup(inventory.stop)
        self.stub = Store(Stub(), self.root)
        self.stub.save({"nodes": NODES})
        self.stub.update(active=["n1"])

    def test_independent_configuration_and_state(self):
        self.assertEqual(self.s.state()["active"], ["n1", "n2"])
        self.assertEqual(self.stub.state()["active"], ["n1"])
        self.assertNotIn("heap_gb", self.stub.config()["nodes"][0])
        t = self.stub.test({"copies": 2})
        self.assertNotIn("rf", t)
        self.assertEqual(experiment.dataset(self.stub.db, t), {"gb": 5, "copies": 2})
        self.assertNotIn("hosts", ycsb.props(self.stub.db, [NODE], t))
        with patch.dict(ADAPTERS, stub=self.stub.db):
            client = create_app(self.root).test_client()
            self.assertEqual(
                client.get("/api/config?engine=stub").get_json()["engine"], "stub"
            )
            self.assertIn(
                "copies",
                client.get("/api/engines").get_json()["engines"]["stub"]["test"],
            )

    def test_transition_direction_and_state(self):
        for action, key, active, gb in [
            ("add", "rx", ["n1", "n2"], 1),
            ("remove", "tx", ["n1"], 2),
        ]:
            result = {}
            with patch(
                "dbmetron.experiment.net_bytes",
                side_effect=[(1, 2), (1_000_000_001, 2_000_000_002)],
            ):
                experiment.transition(
                    self.stub, [NODE], NODES[1], {}, {"action": action}, result
                )
            self.assertEqual(self.stub.state()["active"], active)
            self.assertEqual(result["network_direction"], key)
            self.assertEqual(result["network_gb"], gb)

    def test_shared_runner_csv_and_reuse(self):
        class Traffic:
            def __init__(self, *args):
                self.unique = {}

            def wait(self, n, **kw):
                JOB.series.append(
                    {
                        "ops": 123,
                        "phase": JOB.phase,
                        "sec": n,
                        "errors": 0,
                        "boundary": 0,
                        "read_p99_ms": 2,
                    }
                )

            def alive(self):
                pass

            def mark(self, phase):
                self.unique[phase] = 250_000

            def close(self):
                pass

        class Probes:
            def __init__(self, nodes, container, path, origin, run_id, engine):
                self.warnings = {}
                path.touch()

            def switch(self, name):
                pass

            def close(self):
                return {"before": {"n1": {"samples": 1}}}

        with (
            patch.object(ycsb, "Traffic", Traffic),
            patch("dbmetron.experiment.Monitor", Probes),
            patch.object(ycsb, "preflight"),
            patch.object(ycsb, "load") as load,
        ):
            for i in range(2):
                JOB.series = []
                experiment.run(self.stub, self.stub.test({}))
                p = self.stub.runs / JOB.run_id
                m = read_json(p / "run.json", {})
                self.assertTrue(m["complete"])
                self.assertEqual(m["engine"], "stub")
                self.assertEqual(
                    m["result"]["phases"]["before"]["read_p99_median_ms"], 2
                )
                self.assertEqual(
                    m["result"]["phases"]["before"]["coverage_pct"],
                    25 / m["test"]["gb"],
                )
                with (p / "series.csv").open() as f:
                    self.assertEqual(next(csv.reader(f)), ycsb.COLUMNS)
            load.assert_called_once()

    def test_incomplete_run_kept(self):
        for exc, status in [
            (LabError("missing jar"), "error"),
            (Cancelled(), "cancelled"),
        ]:
            with (
                patch.object(ycsb, "preflight", side_effect=exc),
                self.assertRaises(type(exc)),
            ):
                experiment.run(self.stub, self.stub.test({}))
            meta = read_json(self.stub.runs / JOB.run_id / "run.json", {})
            self.assertFalse(meta["complete"])
            self.assertEqual(meta["status"], status)


if __name__ == "__main__":
    unittest.main()
