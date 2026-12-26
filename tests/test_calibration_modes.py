"""Mode-specific data selection, shared deadlines and audit records."""

import csv
import json
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

from dbmetron import calibration as c
from dbmetron.job import Job
from dbmetron.settings import LabError


class Settings(unittest.TestCase):
    def test_sizes_and_defaults(self):
        for mode, records, seconds in (
            ("fast", 100_000, 15),
            ("standard", 5_000_000, 30),
            ("research", 50_000_000, 60),
        ):
            opts = c.settings(dict(mode=mode, records=5), gb=50)
            self.assertEqual((opts["records"], opts["seconds"]), (records, seconds))
            self.assertEqual(opts["timeout_minutes"], 60)
            self.assertEqual(opts["saturation_pct"], 3)
            self.assertEqual(opts["repeats"], 5)
        self.assertEqual(
            c.settings({"mode": "research"}, gb=2000)["records"], 2_000_000_000
        )

    def test_standalone_resolves_live_size(self):
        store = Mock()
        store.db.key = "cassandra"
        store.test.return_value = {"target": 350, "gb": 80}
        _, opts = c.validate(
            store,
            dict(
                confirm_calibration=True,
                calibration={
                    "mode": "standard",
                    "timeout_minutes": 90,
                    "saturation_pct": 1.5,
                },
            ),
        )
        self.assertEqual(
            (opts["records"], opts["saturation_pct"], opts["timeout_minutes"]),
            (8_000_000, 1.5, 90),
        )

    def test_reject_invalid_parameters(self):
        for override in (
            dict(mode="slow"),
            dict(mode=[]),
            dict(timeout_minutes=True),
            dict(timeout_minutes=0),
            dict(timeout_minutes=10081),
            dict(saturation_pct=float("nan")),
            dict(saturation_pct=0),
            dict(saturation_pct=-1),
            dict(saturation_pct=True),
            dict(saturation_pct=100.1),
            dict(saturation_pct=2.05),
            dict(mode="research", seconds=59),
            dict(mode="research", seconds=121),
        ):
            with self.subTest(override=override), self.assertRaises(LabError):
                c.settings(override, automatic=True)

    def test_fractional_saturation(self):
        scores = [
            dict(threads=n, ops=x) for n, x in enumerate([100, 101, 102, 102.5], 1)
        ]
        self.assertFalse(c.stop_reason(scores, [1, 2, 3, 4], 2.5))
        self.assertIn("2.6%", c.stop_reason(scores, [1, 2, 3, 4], 2.6))


class Sweep(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Mock(mode="ip", runs=Path(temp.name))
        self.store.config.return_value = dict(profile="a")
        self.store.node.return_value = dict(ip="192.0.2.1", name="first")
        self.store.state.return_value = {"active": ["first"]}
        self.test = dict(
            workload="B",
            distribution="uniform",
            compression=False,
            rf=1,
            cl="ONE",
            gb=1,
        )
        self.job = Job()
        self.conn = Mock()
        self.clock = 100
        self.calls = []
        self.delay = 0
        for stub in (
            patch.object(c, "JOB", self.job),
            patch.object(c.ycsb, "preflight"),
            patch.object(c.IP_ADAPTERS["cassandra"], "preflight"),
            patch.object(c, "session", return_value=nullcontext(self.conn)),
            patch.object(c, "trial", side_effect=self.trial),
            patch.object(c, "time", monotonic=lambda: self.clock),
        ):
            stub.start()
            self.addCleanup(stub.stop)

    def trial(self, db, nodes, test, options, load, log):
        self.calls.append((load, options))
        self.clock += self.delay
        return dict(ok=True, ops=100, p99_ms=2)

    def metadata(self):
        return json.loads((self.store.runs / self.job.run_id / "run.json").read_text())

    def test_research_loads_one_complete_table_even_after_plateau(self):
        opts = c.settings(
            dict(mode="research", threads=[4, 8, 16, 32, 64, 128], seconds=120)
        )
        c.run(self.store, self.test, opts)
        inserts = [x for load, x in self.calls if load]
        self.assertEqual(len(inserts), 21)
        end = 0
        for batch in inserts:
            self.assertEqual(batch["insertstart"], end)
            end += batch["insertcount"]
        self.assertEqual(end, 1_000_000)
        self.assertEqual({x["table"] for _, x in self.calls}, {"research_data"})
        self.assertEqual(
            sum(
                "CREATE TABLE" in call.args[0]
                for call in self.conn.execute.call_args_list
            ),
            1,
        )
        self.assertEqual(sum(not load for load, x in self.calls), 20)
        meta = self.metadata()
        self.assertEqual(meta["result"]["stops"]["load"]["skipped"], [64, 128])
        self.assertEqual(meta["cleanup"], "removed")
        self.assertEqual(meta["policy"]["minimum_gain"], 0.03)
        self.assertTrue(meta["complete"])

    def test_standard_deadline_covers_both_phases(self):
        opts = c.settings(
            dict(mode="standard", threads=[1, 2], timeout_minutes=1, repeats=1)
        )
        self.delay = 21
        with self.assertRaises(c.BudgetExpired):
            c.run(self.store, self.test, opts)
        self.assertEqual([load for load, x in self.calls], [True, True, False])
        self.assertEqual({x["deadline"] for _, x in self.calls}, {160})
        meta = self.metadata()
        self.assertEqual(meta["status"], "timed_out")
        self.assertFalse(meta["complete"])
        self.assertIsNone(self.job.calibration_deadline)
        self.assertEqual(meta["cleanup"], "removed")
        with (self.store.runs / self.job.run_id / "calibration.csv").open() as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[-1]["reason"], "Total calibration timeout")

    def test_research_fill_timeout_blocks_benchmarks(self):
        opts = c.settings(
            dict(
                mode="research", threads=[1, 2, 4, 8, 16], timeout_minutes=1, repeats=1
            )
        )
        self.delay = 13
        with self.assertRaises(c.BudgetExpired):
            c.run(self.store, self.test, opts)
        self.assertTrue(all(load for load, x in self.calls))
        self.assertEqual(self.metadata()["result"]["trials"][-1]["phase"], "fill")
        self.assertFalse(self.job.calibration["complete"])

    def test_expired_before_creation_never_drops_unowned_keyspace(self):
        with patch.object(
            c.ycsb, "preflight", side_effect=lambda db: setattr(self, "clock", 170)
        ):
            with self.assertRaises(c.BudgetExpired):
                c.run(self.store, self.test, c.settings(dict(timeout_minutes=1)))
        self.conn.execute.assert_not_called()
        self.assertEqual(self.metadata()["cleanup"], "not created")
