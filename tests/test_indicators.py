"""Research indicators of a run, and comparisons of protocols and cluster sizes."""

import tempfile
import unittest
import zipfile
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch

from dbmetron import api, export, indicators, research
from dbmetron.job import Job
from dbmetron.settings import read_json, write_json
from dbmetron.workloads import ycsb
from dbmetron.workloads.mix import PRESETS


def series(*rates, phase="before"):
    return [dict(phase=phase, ops=v, interval_s=5) for v in rates]


def node(cpu, disk=1, **extra):
    return dict(
        dict(
            samples=12,
            seconds=60,
            cpu_pct_mean=cpu,
            cpu_seconds=cpu,
            logical_cpus=2,
            ram_total_mib_mean=1000,
            network_complete=True,
            rx_bytes=cpu * 100,
            tx_bytes=0,
            disk_read_mb_s_mean=disk,
            disk_read_mb_s_samples=12,
            disk_write_mb_s_mean=0.5,
            disk_write_mb_s_samples=12,
            storage_mib_end=cpu,
        ),
        **extra,
    )


def run(rid, ops=100, nodes=1, p99=2.0, **test):
    names = [f"n{i}" for i in range(nodes)]
    return dict(
        id=rid,
        engine="cassandra",
        connection_mode="ip",
        dbmetron_version="0.25.0",
        complete=True,
        status="done",
        cluster={},
        measurement=dict(host_monitoring=True),
        nodes=[
            dict(name=n, ip=f"192.0.2.{i + 1}", version="5.0.6")
            for i, n in enumerate(names)
        ],
        test=dict(
            dict(
                workload="C",
                mix=PRESETS["C"],
                distribution="uniform",
                gb=1,
                rf=1,
                cl="ONE",
                threads=32,
                load_threads=16,
                target=0,
                warmup=10,
                before=60,
                action="none",
                note="",
            ),
            **test,
        ),
        result=dict(
            phases=dict(
                load=dict(ops_mean=ops * 2),
                before=dict(
                    ops_mean=ops,
                    operations=ops * 60,
                    duration_s=60,
                    errors=0,
                    read_p99_median_ms=p99,
                ),
            ),
            resources=dict(before={n: node(50) for n in names}),
        ),
    )


class SteadyState(unittest.TestCase):
    def found(self, *rows):
        return indicators.steady(list(rows), "before")

    def test_warmup_long_enough(self):
        found = self.found(
            *series(20, phase="startup"),
            *series(60, 98, 101, phase="warmup"),
            *series(*[100, 99, 102] * 5),
        )
        self.assertEqual(found, dict(steady_state_s=10))

    def test_measurement_includes_the_ramp(self):
        found = self.found(*series(*[50] * 6, *[100] * 14))
        self.assertEqual(found["steady_state_s"], 30)
        self.assertIn("at least 30 s", found["steady_note"])

    def test_one_slow_interval_is_not_a_change_of_level(self):
        self.assertEqual(
            self.found(*series(*[100] * 9, 10, *[100] * 9)), dict(steady_state_s=0)
        )

    def test_never_steady_or_too_short(self):
        for rates in (range(20, 100), [100, 100, 100, 50, 50, 50] * 4, [0] * 20):
            found = self.found(*series(*rates))
            self.assertNotIn("steady_state_s", found)
            self.assertIn("did not stay", found["steady_note"])
        self.assertIn("at least 12", self.found(*series(*[9] * 11))["steady_note"])


class PerRun(unittest.TestCase):
    def test_disk_cost_and_client(self):
        m = run("a", nodes=2)
        m["result"]["client"] = dict(before=dict(cpu_pct_mean=40, link_pct_mean=85))
        research.phase_costs(m)
        indicators.add(m, series(*[100] * 20))
        p = m["result"]["phases"]["before"]
        self.assertEqual(p["disk_read_bytes_per_op"], 2 * 1e6 * 60 / 6000)
        self.assertEqual(p["disk_write_bytes_per_op"], 10000)
        self.assertEqual(p["disk_bytes_per_op"], 30000)
        self.assertEqual(p["client_saturation_pct"], 85)
        self.assertEqual(p["steady_state_s"], 0)
        self.assertEqual(p["node_imbalance_pct"], 0)

    def test_unknown_values_stay_absent(self):
        m = run("a", nodes=2)
        host = m["result"]["resources"]["before"]
        host["n1"]["disk_read_mb_s_samples"] = 11
        m["result"]["client"] = dict(
            before=dict(cpu_pct_mean=90, assessment=dict(code="shared"))
        )
        research.phase_costs(m)
        indicators.add(m, ())
        p = m["result"]["phases"]["before"]
        for key in ("disk_bytes_per_op", "client_saturation_pct", "steady_state_s"):
            self.assertNotIn(key, p)
        self.assertNotIn("node_imbalance_disk_pct", p)
        self.assertIn("node_imbalance_pct", p)
        # A node with a monitoring gap makes totals over the cluster unreliable.
        m = run("a", nodes=2)
        m["result"]["monitor_warnings"] = dict(n1="lost")
        research.phase_costs(m)
        indicators.add(m, ())
        self.assertNotIn("node_imbalance_pct", m["result"]["phases"]["before"])

    def test_imbalance(self):
        self.assertEqual(indicators.imbalance([30, 10]), 50)
        self.assertEqual(indicators.imbalance([9, 0, 0]), 200)
        for values in ([5], [5, None], [0, 0]):
            self.assertIsNone(indicators.imbalance(values))

    def test_older_runs_are_completed_without_changing_the_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "runs" / "old"
            folder.mkdir(parents=True)
            m = run("old")
            research.phase_costs(m)
            write_json(folder / "run.json", m)
            (folder / "series.csv").write_text(
                "phase,ops,interval_s\n" + "before,100,5\n" * 15
            )
            (item,) = api.create_app(root).test_client().get("/api/runs").get_json()
            p = item["result"]["phases"]["before"]
            self.assertEqual(p["steady_state_s"], 0)
            self.assertIn("disk_bytes_per_op", p)
            self.assertNotIn("node_imbalance_pct", p)
            self.assertEqual(read_json(folder / "run.json", {}), m)


class Coverage(unittest.TestCase):
    def test_marks_follow_phases(self):
        class Process:
            """Answers each request the way the YCSB extension does."""

            def __init__(self):
                self.lines = ycsb.queue.Queue()
                self.stdin = Mock(write=self.answer)
                self.stdout = self
                self.counts = iter((400, 250_000))
                self.done = False

            def answer(self, _):
                self.lines.put(f"[ACCESS], Unique, {next(self.counts)}\n")

            def __iter__(self):
                return iter(self.lines.get, None)

            def poll(self):
                return 0 if self.done else None

            def stop(self, _):
                self.done = True
                self.lines.put("[ACCESS], Unique, 3\n")  # The report at exit.
                self.lines.put(None)

            def close(self):
                pass

        job = Job()
        process = Process()
        test = dict(workload="C", mix=PRESETS["C"], gb=1, target=0)
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(ycsb, "JOB", job),
            patch.object(ycsb, "spawn", return_value=process),
            patch.object(ycsb, "kill", process.stop),
            patch.object(ycsb, "recover_p95"),
        ):
            traffic = ycsb.Traffic(None, [], test, Path(tmp) / "ycsb.log", 0)
            traffic.mark("warmup")
            traffic.mark("before")
            traffic.close()
        self.assertEqual(traffic.unique, dict(warmup=400, before=250_000))
        self.assertEqual(ycsb.access(250_000, test)["coverage_pct"], 25)

    def test_only_mixes_without_scans(self):
        db = Mock(key="cassandra", binding="b", properties=lambda *_: {})
        for name, expected in (("A", True), ("E", False)):
            test = dict(
                workload=name,
                mix=PRESETS[name],
                gb=1,
                target=0,
                threads=1,
                load_threads=1,
                distribution="zipfian",
            )
            with (
                patch.object(ycsb.subprocess, "Popen") as start,
                patch.object(ycsb.shutil, "which", return_value="java"),
                patch.object(ycsb, "JOB", Job()),
            ):
                ycsb.spawn(db, [], test)
                self.assertEqual(
                    "dbmetron.access=true" in start.call_args[0][0], expected
                )
                ycsb.spawn(db, [], test, True)
                self.assertNotIn("dbmetron.access=true", start.call_args[0][0])


class Protocols(unittest.TestCase):
    def items(self):
        coverage = dict(
            execution_mode="coverage",
            size_protocol="coverage",
            access_order="random",
            coverage_seed=42,
            dataset_passes=1,
            operation_count=1_000_000,
            warmup=0,
        )
        return [
            run("c", 80, p99=3.0, **coverage),
            run("t1", 90),
            run("t2", 110),
            run("o", 105, execution_mode="operations", operation_count=5000),
        ]

    def test_deviation_from_time_based(self):
        (found,) = indicators.protocols(self.items())
        rows = {r["protocol"]: r for r in found["rows"]}
        self.assertEqual(found["rows"][0]["protocol"], "time")
        self.assertEqual(rows["time"]["stats"]["ops_mean"]["n"], 2)
        self.assertEqual(rows["time"]["deviation"]["ops_mean"], 0)
        self.assertEqual(rows["coverage"]["deviation"]["ops_mean"], -20)
        self.assertEqual(rows["coverage"]["deviation"]["read_p99_median_ms"], 50)
        self.assertEqual(rows["operations"]["deviation"]["ops_mean"], 5)

    def test_other_conditions_are_not_compared(self):
        for change in (
            dict(gb=2),
            dict(threads=64),
            dict(distribution="zipfian"),
            dict(target=50),
            dict(rf=2),
        ):
            items = self.items()[:2]
            items[1]["test"].update(change)
            self.assertEqual(indicators.protocols(items), [], change)
        items = self.items()[:2]
        items[0]["complete"] = False
        self.assertEqual(indicators.protocols(items), [])

    def test_calibrated_threads_may_differ(self):
        items = self.items()[:2]
        for m, threads in zip(items, (16, 64)):
            m["test"].update(thread_mode="automatic", threads=threads)
        self.assertEqual(len(indicators.protocols(items)), 1)


class Scaling(unittest.TestCase):
    def test_speedup_and_efficiency(self):
        items = [
            run("a", 90, 1, note="one"),
            run("b", 110, 1, note="one"),
            run("c", 170, 2, note="two"),
            run("d", 240, 4),
        ]
        original = deepcopy(items)
        (found,) = indicators.scaling(items)
        self.assertEqual(items, original)
        values = [
            (
                r["nodes"],
                r["phases"]["before"]["speedup"],
                r["phases"]["before"]["efficiency_pct"],
            )
            for r in found["rows"]
        ]
        self.assertEqual(values, [(1, 1, 100), (2, 1.7, 85), (4, 2.4, 60)])
        self.assertEqual(found["rows"][1]["phases"]["load"]["speedup"], 1.7)

    def test_smallest_cluster_is_the_reference(self):
        (found,) = indicators.scaling([run("a", 300, 6), run("b", 200, 3)])
        self.assertEqual(found["rows"][1]["phases"]["before"]["efficiency_pct"], 75)

    def test_targets_and_other_hardware_are_excluded(self):
        capped = [run("a", 50, 1, target=50), run("b", 50, 2, target=50)]
        self.assertEqual(indicators.scaling(capped), [])
        other = [run("a", 50, 1), run("b", 90, 2)]
        for n in other[1]["nodes"]:
            n["version"] = "4.1.0"
        self.assertEqual(indicators.scaling(other), [])
        self.assertEqual(indicators.scaling([run("a"), run("b", gb=2, nodes=2)]), [])

    def test_history_and_excel(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            items = [run("r1", 100), run("r2", 150, 2)]
            items.append(run("r3", 80, execution_mode="operations", operation_count=9))
            for m in items:
                (root / "runs" / m["id"]).mkdir(parents=True)
                write_json(root / "runs" / m["id"] / "run.json", m)
            found = api.create_app(root).test_client().get("/api/runs").get_json()
            self.assertEqual(sum("scaling" in m for m in found), 1)
            self.assertEqual(sum("protocols" in m for m in found), 1)
            with (
                export.workbook(root / "runs", ["r1", "r2", "r3"]) as output,
                zipfile.ZipFile(output) as z,
            ):
                names = z.read("xl/workbook.xml")
                self.assertIn(b'name="Protocol deviation"', names)
                self.assertIn(b'name="Scaling"', names)


if __name__ == "__main__":
    unittest.main()
