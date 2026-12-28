"""Execution modes, automatic series, measurement coverage and uncertainty."""

import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from dbmetron import experiment, metrics, research
from dbmetron.job import Job
from dbmetron.settings import LabError
from dbmetron.timing import RunTimer
from dbmetron.workloads import ycsb


class ResearchTests(unittest.TestCase):
    def setUp(self):
        self.test = dict(action="none", target=500, threads=8, load_threads=16)
        self.job = Job()

    def test_defaults_and_sweep(self):
        self.assertEqual(
            research.configure(self.test, {}),
            dict(mode="time", targets=[500], repetitions=1, runs=1),
        )
        plan = research.configure(
            self.test, dict(execution_mode="sweep", repetitions=5)
        )
        self.assertEqual((plan["runs"], plan["targets"]), (5, [0]))
        self.assertEqual(self.test["target"], 0)

    def test_maximum_rate_runs_last(self):
        for rates, expected in (
            ([0], [0]),
            ([50], [50]),
            ([0, 30], [30, 0]),
            ([30, 60, 0], [30, 60, 0]),
        ):
            plan = research.configure(
                self.test, dict(execution_mode="sweep", sweep_rates=rates)
            )
            self.assertEqual(plan["targets"], expected)
            self.assertEqual(self.test["target"], expected[0])

    def test_invalid_plans(self):
        for rates in ([], [5, 4], [25, 25], [0, 0], [-1, 5], list(range(1, 66)), None):
            with self.assertRaises(LabError):
                research.configure(
                    self.test, dict(execution_mode="sweep", sweep_rates=rates)
                )
        for opts in [
            dict(execution_mode="abc"),
            dict(execution_mode="hybrid"),
            dict(execution_mode="operations", operation_count=3, thread_mode="manual"),
            dict(repetitions=31),
        ]:
            with self.assertRaises(LabError):
                research.configure(self.test, opts)
        with self.assertRaises(LabError):
            research.configure(dict(self.test, action="add"), dict(repetitions=2))

    def test_batch_keeps_threads_rotates_keyspaces_and_clears_passwords(self):
        self.test.update(
            keyspace="dbmetron_0",
            reset=dict(nodes=["test"], keyspaces=[]),
            calibration={},
        )
        research.configure(
            self.test,
            dict(execution_mode="sweep", sweep_rates=[50, 150], repetitions=2),
        )
        children = []

        def run_one(store, t, passwords):
            self.assertEqual(passwords, {"test": "secret"})
            passwords.clear()
            if children:
                self.assertNotIn("calibration", t)
                self.assertEqual((t["threads"], t["load_threads"]), (21, 42))
            else:
                t.update(threads=21, load_threads=42)
            children.append(t)

        def review(store):
            return dict(nodes=["test"], keyspaces=[children[-1]["keyspace"]])

        passwords = {"test": "secret"}
        with (
            patch.object(experiment, "JOB", self.job),
            patch.object(experiment, "run_one", run_one),
            patch.object(experiment.fresh, "owned", review),
        ):
            experiment.run(SimpleNamespace(mode="ip"), self.test, passwords)
        self.assertFalse(passwords)
        self.assertEqual([c["target"] for c in children], [50, 50, 150, 150])
        self.assertEqual(len({c["keyspace"] for c in children}), 4)
        self.assertEqual([c["batch"]["repetition"] for c in children], [1, 2, 1, 2])

    def test_series_stops_when_ownership_changes(self):
        self.test.update(
            keyspace="dbmetron_0", reset=dict(nodes=[], keyspaces=[]), repetitions=3
        )
        with (
            patch.object(experiment, "JOB", self.job),
            patch.object(experiment, "run_one") as run_one,
            patch.object(
                experiment.fresh,
                "owned",
                return_value=dict(nodes=[], keyspaces=["other"]),
            ),
        ):
            with self.assertRaisesRegex(LabError, "ownership"):
                experiment.run(SimpleNamespace(mode="ip"), self.test)
        run_one.assert_called_once()

    def counted(self, limit=120, mode="operations", rate=12):
        t = dict(
            self.test, operation_count=limit, execution_mode=mode, before=10, warmup=0
        )
        lines = [
            "date time 5 sec: 60 operations; 12 current ops/sec",
            "date time 10 sec: 120 operations; 12 current ops/sec",
            "[OVERALL], RunTime(ms), 10000",
            f"[OVERALL], Throughput(ops/sec), {rate}",
        ]
        proc = Mock()
        proc.wait.return_value = 0
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(ycsb, "JOB", self.job),
            patch.object(ycsb, "spawn", return_value=proc),
            patch.object(ycsb, "lines", return_value=nullcontext(lines)),
            patch.object(ycsb.time, "monotonic", side_effect=[0, 5, 10, 10]),
        ):
            return ycsb.counted(None, [], t, Path(tmp) / "ycsb.log", 0)

    def test_counted_and_hybrid(self):
        self.assertEqual(self.counted()["stop_reason"], "operations")
        self.assertEqual([r["operations"] for r in self.job.series], [60, 60])
        self.assertEqual(self.counted(200, "hybrid")["stop_reason"], "time")
        self.assertEqual(self.counted(120, "hybrid")["stop_reason"], "operations")
        with self.assertRaisesRegex(LabError, "ended before"):
            self.counted(200)
        with self.assertRaisesRegex(LabError, "disagree"):
            self.counted(rate=15)

    def test_live_hybrid_progress_and_estimate(self):
        settings = dict(
            self.test, execution_mode="hybrid", operation_count=10000, before=60
        )
        timer = RunTimer(settings)
        self.job.timer = timer
        self.job.step("Hybrid", 75, 99, 10000, "operations")
        self.job.progress.update(seconds=0, time_limit=60)
        with patch.object(ycsb, "JOB", self.job):
            ycsb.report("date time 30 sec: 2100 operations; 70 current ops/sec")
        p = self.job.progress
        self.assertEqual(p["percent"], 87)
        timer.step_start = 0
        timer.reported_at = 30
        self.assertEqual(timer.estimate("before", p, None, None, 30)[0], 30)
        self.assertEqual(
            timer.estimate("before", dict(p, rate=790), None, None, 30)[0], 10
        )

    def test_coverage_and_normalization(self):
        a = dict(at=0, nic="eth0", cpu=[0] * 8, rx=0, tx=0)
        b = dict(
            a,
            at=10,
            cpu=[600, 0, 0, 1300, 50, 0, 0, 50],
            rx=400,
            tx=100,
            used=1024,
            total=2048,
            logical_cpus=2,
            ticks_per_s=100,
        )
        row = metrics.delta(a, b)
        self.assertEqual(row["cpu_seconds"], 6)
        hosts = metrics.summarize(
            [dict(row, phase="before", node=n) for n in ("A", "B")]
        )
        p = dict(operations=101, duration_s=10, errors=1, ops_mean=10.1)
        m = dict(
            nodes=[dict(name=n) for n in ("A", "B")],
            test=self.test,
            result=dict(resources=hosts, phases=dict(before=p)),
        )
        research.phase_costs(m)
        self.assertEqual(
            (
                p["successful_ops_s"],
                p["cpu_s_per_million"],
                p["ops_per_core"],
                p["bytes_per_op"],
            ),
            (10, 120000, 2.525, 10),
        )
        del hosts["before"]["B"]
        p.pop("cpu_seconds")
        research.phase_costs(m)
        self.assertNotIn("cpu_seconds", p)

    def test_independent_repetitions(self):
        def run(i):
            return dict(
                id=str(i),
                batch=dict(id="study", total=4),
                complete=i != 3,
                elapsed_s=60,
                test=dict(target=30 if i == 4 else 20),
                result=dict(
                    phases=dict(before=dict(ops_mean=i * 10, intervals=99)),
                    resources=dict(before={"node": dict(cpu_pct_mean=5 * i)}),
                ),
                nodes=[dict(name="node", ip="192.0.2.1")],
            )

        (study,) = research.studies([run(i) for i in range(1, 5)])
        self.assertEqual(study["completed"], 3)
        a, b = study["points"]
        rate = a["metrics"][""]["ops_mean"]
        self.assertEqual((rate["n"], rate["mean"]), (2, 15))
        self.assertAlmostEqual(rate["high"], 78.531, places=3)
        self.assertEqual(a["metrics"]["192.0.2.1"]["cpu_pct_mean"]["mean"], 7.5)
        self.assertNotIn("sd", b["metrics"][""]["ops_mean"])

    def test_relative_timeline_with_missing_readings(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "resources.csv"
            path.write_text(
                "phase,ip,interval_s,elapsed_s,cpu_pct,ram_pct,ram_used_mib\nwarmup,host,5,5,8,7,9\nbefore,host,5,10,,9,10\n"
            )
            self.assertEqual(
                research.trends(path, "before"), {"host": [[5, None, 9, 10]]}
            )
            self.assertEqual(len(research.trends(path, "")["host"]), 2)
