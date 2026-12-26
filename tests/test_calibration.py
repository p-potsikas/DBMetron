"""Calibration behavior without a database or Java."""

import json
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

from dbmetron import calibration as c
from dbmetron.job import Cancelled, Job
from dbmetron.settings import LabError

OPTIONS = dict(threads=[1, 4], repeats=2, records=1000, seconds=10)
SAMPLE = """[OVERALL], Throughput(ops/sec), 100
[OVERALL], RunTime(ms), 10000
[READ], Operations, 900
[READ], Return=OK, 900
[READ], 99thPercentileLatency(us), 700
[UPDATE], Operations, 100
[UPDATE], Return=OK, 100
[UPDATE], 99thPercentileLatency(us), 9000
"""


class Calibration(unittest.TestCase):
    def test_require_confirmation_and_validate_range(self):
        store = Mock()
        store.db.key = "cassandra"
        store.test.return_value = {"target": 250}
        data = dict(calibration=OPTIONS)
        with self.assertRaises(LabError):
            c.validate(store, data)
        data["confirm_calibration"] = True
        self.assertEqual(c.validate(store, data)[0]["target"], 0)
        for threads in ([1], [1, 1], [True, 2], [0, 2], [1, 4097], ["x", 4]):
            with self.assertRaises(LabError):
                c.validate(
                    store, {**data, "calibration": dict(OPTIONS, threads=threads)}
                )

    def test_final_stats_and_failed_trials(self):
        r = c.result(SAMPLE, 0, False, OPTIONS)
        self.assertEqual((r["ops"], r["p99_ms"]), (100, 9))
        for bad in (
            SAMPLE.replace("OK, 900", "OK, 800"),
            SAMPLE + "[UPDATE-FAILED], Operations, 1\n",
            SAMPLE.replace("10000", "500"),
            "",
        ):
            self.assertFalse(c.result(bad, 0, False, OPTIONS)["ok"])
        self.assertFalse(c.result(SAMPLE, 1, False, OPTIONS)["ok"])
        self.assertFalse(c.result(SAMPLE, 0, True, OPTIONS)["ok"])

    def test_highest_median_even_with_high_p99(self):
        rows = [
            dict(phase="benchmark", threads=n, ops=ops, p99_ms=latency, ok=True)
            for n, ops, latency in [
                (1, 100, 1),
                (1, 120, 1),
                (4, 95, 900),
                (4, 165, 800),
            ]
        ]
        self.assertEqual(c.rank(rows, OPTIONS, "benchmark")[0]["threads"], 4)
        rows[-1]["ok"] = False
        self.assertEqual(c.rank(rows, OPTIONS, "benchmark")[0]["threads"], 1)
        self.assertEqual(c.rank(rows, OPTIONS, "load"), [])

    def test_isolated_tables_and_cleanup_on_cancellation(self):
        with tempfile.TemporaryDirectory() as work:
            for cancel in (True, False):
                store = Mock(mode="ip", runs=Path(work))
                store.state.return_value = {"active": ["first"]}
                store.node.return_value = dict(ip="192.0.2.1", name="first")
                store.config.return_value = dict(profile="p")
                trial = (
                    Mock(side_effect=Cancelled)
                    if cancel
                    else Mock(return_value=dict(ok=True, ops=100, p99_ms=20))
                )
                conn = Mock()
                job = Job()
                t = dict(
                    workload="A",
                    distribution="uniform",
                    compression=False,
                    rf=1,
                    cl="ONE",
                )
                with (
                    patch.object(c, "JOB", job),
                    patch.object(c.ycsb, "preflight"),
                    patch.object(c.IP_ADAPTERS["cassandra"], "preflight"),
                    patch.object(c, "session", return_value=nullcontext(conn)),
                    patch.object(c, "trial", trial),
                ):
                    if cancel:
                        with self.assertRaises(Cancelled):
                            c.run(store, t, OPTIONS)
                    else:
                        c.run(store, t, OPTIONS)
                        self.assertEqual(trial.call_count, 8)
                        self.assertEqual(
                            len({x.args[3]["table"] for x in trial.call_args_list[:4]}),
                            4,
                        )
                        self.assertTrue(
                            all(x.args[2]["target"] == 0 for x in trial.call_args_list)
                        )
                        self.assertTrue(job.calibration["complete"])
                result = json.loads((Path(work) / job.run_id / "run.json").read_text())
                self.assertEqual(result["cleanup"], "removed")
                key = result["test"]["keyspace"]
                self.assertRegex(key, "^dbmetron_tune_[0-9a-f]{20}$")
                self.assertEqual(conn.execute.call_args.args[0], "DROP KEYSPACE " + key)
                store.update.assert_not_called()
