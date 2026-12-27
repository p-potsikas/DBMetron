"""Failed operations, lost probes, the error log and deletion of saved results."""

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_reliability
from dbmetron import api, errorlog, metrics, probe, research
from dbmetron import experiment as ex
from dbmetron.job import Job
from dbmetron.settings import LabError
from dbmetron.workloads import ycsb

STATUS = "2026-12-27 01:00:00:000 {} sec: {} operations; "


class Series(test_reliability.Reliability):
    """Reuse the pipeline fixture without repeating its tests."""

    fail = unittest.TestCase.fail

    def run_series(self, load=None, errors=0, total=1000):
        self.pipeline()
        self.stub(ex, "measure_load", side_effect=load)
        # Keep the keyspace that the fixture reports as owned.
        self.stub(ex.secrets, "token_hex", return_value="0123456789abcdef")

        def measure(store, nodes, peer, t, meta, out, origin):
            self.job.series.append(
                dict(phase="before", errors=errors, elapsed_s=5, operations=total)
            )
            meta["result"]["phases"] = dict(
                before=dict(ops_mean=10, errors=errors, operations=total)
            )

        self.run_stage.side_effect = measure
        self.t.update(
            sweep_rates=[10, 20], repetitions=2, execution_mode="sweep", target=0
        )
        ex.run(self.store, self.t)
        return [
            json.loads(p.read_text())
            for p in sorted(self.store.runs.glob("*/run.json"))
        ]

    def test_failed_operations_do_not_stop_the_series(self):
        runs = self.run_series(errors=32)
        self.assertEqual([m["status"] for m in runs], ["done"] * 4)
        self.assertEqual(runs[0]["result"]["phases"]["before"]["errors"], 32)
        self.assertEqual(runs[0]["failure_diagnostics"]["phase"], "before")

    def test_run_without_a_successful_operation_fails(self):
        with self.assertRaisesRegex(LabError, "Every measured operation failed"):
            self.run_series(errors=1000)

    def test_load_retry_does_not_change_later_runs(self):
        calls = []

        def load(db, nodes, t, meta, out):
            calls.append(t["load_threads"])
            if len(calls) == 1:
                test_reliability.Reliability.fail(self, db, nodes, t, meta, out)

        self.run_series(load=load)
        self.assertEqual(calls, [128, 64, 128, 128, 128])


# The shared fixture is a TestCase. Keep only the tests defined here.
for _name in dir(test_reliability.Reliability):
    if _name.startswith("test_"):
        setattr(Series, _name, None)


class ZeroIntervals(unittest.TestCase):
    def test_status_without_rate_and_idle_windows(self):
        self.assertEqual(
            ycsb.parse_status(STATUS.format(5, 0) + "est completion", False)["ops"], 0
        )
        self.assertTrue(ycsb.idle_window(dict(sec=20), 15, 100, 200))
        self.assertFalse(ycsb.idle_window(dict(sec=16), 15, 100, 200))
        self.assertFalse(ycsb.idle_window(dict(sec=20), 15, 200, 200))

    def test_stalled_load_interval_is_kept(self):
        output = [
            STATUS.format(5, 400_000) + "80000 current ops/sec;",
            STATUS.format(10, 400_000) + "0 current ops/sec;",
            STATUS.format(15, 1_000_000) + "120000 current ops/sec;",
            "[OVERALL], RunTime(ms), 15000",
            "[INSERT], Return=OK, 1000000",
        ]
        job = Job()
        job.progress = {}
        with (
            tempfile.TemporaryDirectory() as work,
            patch.object(ycsb, "JOB", job),
            patch.object(ycsb, "spawn", return_value=Mock(wait=lambda: 0)),
            patch.object(ycsb, "lines") as lines,
        ):
            lines.return_value.__enter__ = lambda _: iter(o + "\n" for o in output)
            lines.return_value.__exit__ = lambda *a: None
            ycsb.load_records(Mock(), [], dict(gb=1), Path(work) / "load.log")
        self.assertEqual([r["ops"] for r in job.series], [80000, 0, 120000])
        self.assertEqual([r["interval_s"] for r in job.series], [5, 5, 5])

    def load(self, *output):
        job = Job()
        job.progress = {}
        with (
            tempfile.TemporaryDirectory() as work,
            patch.object(ycsb, "JOB", job),
            patch.object(ycsb, "spawn", return_value=Mock(wait=lambda: 0)),
            patch.object(ycsb, "lines") as lines,
        ):
            lines.return_value.__enter__ = lambda _: iter(o + "\n" for o in output)
            lines.return_value.__exit__ = lambda *a: None
            return ycsb.load_records(Mock(), [], dict(gb=1), Path(work) / "load.log")

    def test_retried_inserts_complete_the_load_and_are_reported(self):
        result = self.load(
            STATUS.format(5, 1_000_000) + "200000 current ops/sec;",
            "[OVERALL], RunTime(ms), 5000",
            "[INSERT], Return=OK, 1000000",
            "[INSERT], Return=ERROR, 128",
        )
        self.assertEqual((result["operations"], result["errors"]), (1_000_000, 128))
        meta = dict(test=dict(gb=1), result=dict(phases=dict(load=result)))
        research.phase_costs(meta)
        self.assertEqual(result["successful_operations"], 1_000_000)
        self.assertAlmostEqual(result["error_pct"], 0.012798, places=6)

    def test_a_missing_record_still_fails_the_load(self):
        with self.assertRaises(ycsb.LoadFailure) as caught:
            self.load(
                "[INSERT], Return=OK, 999999",
                "[INSERT], Return=ERROR, 11",
            )
        self.assertEqual(
            (caught.exception.inserted, caught.exception.errors), (999999, 11)
        )

    def test_only_the_real_load_retries(self):
        db = Mock(binding="b", key="cassandra")
        db.properties.return_value = {}
        t = dict(
            threads=1,
            load_threads=1,
            load_retries=7,
            target=0,
            gb=1,
            distribution="uniform",
            workload="A",
        )
        trial = dict(records=10, table="x", seconds=1)
        for load, calibration, expected in (
            (True, None, True),
            (True, trial, False),
            (False, None, False),
        ):
            with (
                patch.object(ycsb, "JOB", Job()),
                patch.object(ycsb.shutil, "which", return_value="java"),
                patch.object(ycsb.subprocess, "Popen") as popen,
            ):
                ycsb.spawn(db, [], t, load, calibration=calibration)
            args = popen.call_args[0][0]
            self.assertEqual("workload=dbmetron.Load" in args, expected)
            self.assertEqual("core_workload_insertion_retry_limit=7" in args, expected)


class Probes(unittest.TestCase):
    def test_monitor_reconnects_and_keeps_the_warning(self):
        opened = []

        class Stream:
            def __init__(self, node, container):
                opened.append(self)
                self.n = 0

            def sample(self):
                self.n += 1
                if len(opened) == 1 and self.n == 3:
                    raise TimeoutError("SSH timeout")
                at = len(opened) * 100 + self.n
                return dict(
                    at=at,
                    cpu=[at, 0, 0, at, 0, 0, 0, 0],
                    used=1,
                    total=2,
                    nic="e",
                    rx=at,
                    tx=at,
                )

            def close(self):
                pass

        job = Job()
        with (
            tempfile.TemporaryDirectory() as work,
            patch.object(metrics, "JOB", job),
            patch.object(metrics, "Stream", Stream),
            patch.object(metrics, "INTERVAL", 0.02),
            patch.object(metrics, "RECONNECT", 0.02),
        ):
            node = dict(name="n1", ip="192.0.2.1")
            monitor = metrics.Monitor(
                [node], "", Path(work) / "r.csv", time.monotonic(), "id", "x", "before"
            )
            deadline = time.monotonic() + 5
            while len(monitor.rows) < 4 and time.monotonic() < deadline:
                time.sleep(0.01)
            monitor.close()
        self.assertEqual(len(opened), 2)
        self.assertGreaterEqual(len(monitor.rows), 4)
        self.assertIn("SSH timeout · No samples for", monitor.warnings["n1"])
        self.assertEqual(job.errors, {})
        self.assertEqual(monitor.ended, set())

    def test_unreachable_host_is_not_retried(self):
        with (
            tempfile.TemporaryDirectory() as work,
            patch.object(metrics, "JOB", Job()) as job,
            patch.object(metrics, "Stream", side_effect=OSError("denied")) as stream,
        ):
            node = dict(name="n1", ip="192.0.2.1")
            monitor = metrics.Monitor(
                [node], "", Path(work) / "r.csv", time.monotonic(), "id", "x"
            )
            monitor.close()
        self.assertEqual(stream.call_count, 1)
        self.assertEqual(monitor.ended, {"n1"})
        self.assertEqual(job.errors, {"n1": "denied"})

    def test_slow_jmx_answer_keeps_the_connection(self):
        jmx = probe.Jmx("", "", "")
        jmx.p = Mock()
        jmx.p.stdout.readline.return_value = b"1 2 3 4 5 6 - 5.0\n"
        with patch.object(probe.select, "select") as select:
            select.return_value = ([], [], [])
            self.assertEqual(jmx.read(), {})
            self.assertEqual(jmx.read(), {})
            self.assertEqual(jmx.p.stdin.write.call_count, 1)
            select.return_value = ([1], [], [])
            self.assertEqual(jmx.read()["gc_ms"], 2)
        # The late answer and the fresh one.
        self.assertEqual(jmx.p.stdout.readline.call_count, 2)


class Logs(unittest.TestCase):
    def test_only_errors_are_recorded(self):
        with tempfile.TemporaryDirectory() as work:
            log = errorlog.ErrorLog(Path(work), "run")
            log.line(
                STATUS.format(5, 10) + "2 current ops/sec; [READ: Count=10, Max=1]",
                "before",
            )
            log.line(
                STATUS.format(10, 20)
                + "2 current ops/sec; [READ-FAILED: Count=3, Max=1] [Intended-READ-FAILED: Count=3, Max=1]",
                "before",
            )
            for _ in range(3):
                log.line("DBMETRON_DRIVER ReadTimeoutException", "before")
            log.add("DBMetron", "first\nsecond")
            self.assertEqual(log.close(), dict(entries=5))
            text = log.path.read_text()
            self.assertIn("Interval ending at 10 s · 3 failed READ\n", text)
            self.assertEqual(text.count("ReadTimeoutException"), 1)
            self.assertIn("Repeated 2 more times.", text)
            self.assertIn("first\n    second", text)
            empty = errorlog.ErrorLog(Path(work), "run")
            self.assertEqual(empty.close(), dict(entries=0))
            self.assertIn("No errors were reported.", empty.path.read_text())


class Delete(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.job = Job()
        p = patch.object(api, "JOB", self.job)
        p.start()
        self.addCleanup(p.stop)
        self.client = api.create_app(self.root).test_client()
        self.runs = next(p for p in self.root.rglob("runs") if p.is_dir())
        for name in ("a", "b"):
            (self.runs / name).mkdir()
            (self.runs / name / "run.json").write_text(
                json.dumps(dict(id=name, status="done", engine="cassandra"))
            )

    def post(self, **data):
        return self.client.post("/api/runs/delete", json=data).status_code

    def test_only_selected_and_confirmed_runs(self):
        self.assertEqual(self.post(ids=["a"]), 400)
        self.assertEqual(self.post(ids=["a"], confirm=["b"]), 400)
        for bad in (["../a"], [], ["a", "a"], ["a", "missing"], "a", [1]):
            self.assertEqual(self.post(ids=bad, confirm=bad), 400)
        self.assertTrue((self.runs / "a").is_dir())
        self.assertEqual(self.post(ids=["a"], confirm=["a"]), 200)
        self.assertEqual([p.name for p in self.runs.iterdir()], ["b"])
        self.assertFalse((self.runs.parent / ".deleted").exists())

    def test_refused_during_a_job_and_for_links(self):
        self.job.status = "running"
        self.assertEqual(self.post(ids=["a"], confirm=["a"]), 400)
        self.job.status = "done"
        (self.runs / "link").symlink_to(self.runs / "a")
        self.assertEqual(self.post(ids=["link"], confirm=["link"]), 400)
        self.assertTrue((self.runs / "a").is_dir())


if __name__ == "__main__":
    unittest.main()
