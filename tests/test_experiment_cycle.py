"""Safety boundaries, progress and adaptive calibration for Cassandra experiments."""

import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from dbmetron import calibration, cold, experiment
from dbmetron.adapters import fresh, node_agent
from dbmetron.job import Job
from dbmetron.settings import LabError, write_json
from dbmetron.workloads import ycsb


class AdaptiveCalibration(unittest.TestCase):
    def test_limit_and_sample_count(self):
        opts = calibration.settings(calibration.DEFAULTS, True)
        self.assertEqual(opts["threads"], [2**n for n in range(13)])
        self.assertEqual(opts["repeats"], 5)
        for override in (
            dict(threads=[16, 4097]),
            dict(repeats=4),
            dict(threads=list(range(1, 15))),
        ):
            with self.assertRaises(LabError):
                calibration.settings({**opts, **override}, True)

    def test_confirm_plateau_and_reset_counter(self):
        def stop(speeds):
            counts = [16 * 2**i for i in range(len(speeds))]
            return calibration.stop_reason(
                [dict(threads=n, ops=s) for n, s in zip(counts, speeds)], counts
            )

        self.assertFalse(stop([100, 101, 102]))
        self.assertIn("128", stop([100, 101, 102, 100]))
        self.assertFalse(stop([100, 100, 99, 104, 101, 100]))
        self.assertIn("unsuccessful", calibration.stop_reason([], [4096]))

    def test_auto_applies_separate_choices_and_skips_higher_counts(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            store = Mock(mode="ip", runs=folder, home=folder)
            node = dict(name="a", host_id="aaa", ip="192.0.2.1")
            store.state.return_value = {"active": ["a"]}
            store.node.return_value = node
            store.config.return_value = dict(profile="p")
            store.db = Mock()
            opts = {
                **calibration.DEFAULTS,
                "threads": [8, 16, 32, 64, 128, 256, 512, 1024, 2048, 4096],
            }
            t = dict(
                workload="A",
                distribution="uniform",
                rf=1,
                cl="ONE",
                compression=False,
                target=350,
                action="none",
                reset=dict(nodes=[], keyspaces=[]),
                calibration=opts,
            )
            parent = dict(id="cycle", test=t)
            out = folder / "cycle"
            out.mkdir()
            job = Job()

            def trial(db, nodes, test, options, load, log):
                self.assertEqual(test["target"], 0)
                return dict(
                    ok=True, ops=min(test["threads"], 16 if load else 8), p99_ms=1000
                )

            with (
                patch.object(calibration, "JOB", job),
                patch.object(experiment, "JOB", job),
                patch.object(calibration, "trial", side_effect=trial) as invoke,
                patch.object(calibration, "session", return_value=nullcontext(Mock())),
                patch.object(calibration.ycsb, "preflight"),
                patch.object(calibration.IP_ADAPTERS["cassandra"], "preflight"),
                patch.object(fresh, "reset", return_value=[]),
                patch.object(experiment.cleanup, "sweep", return_value=[]),
                patch.object(experiment, "write_json", wraps=write_json),
            ):
                experiment.autotune(store, t, [node], parent, out)
            self.assertEqual(invoke.call_count, 45)
            self.assertEqual(
                (t["load_threads"], t["threads"], t["target"]), (16, 8, 350)
            )
            self.assertEqual(experiment.saved_threads(store)["threads"], 8)
            self.assertEqual(job.calibration["stops"]["load"]["skipped"][0], 256)
            self.assertEqual(job.calibration["stops"]["benchmark"]["skipped"][0], 128)
            self.assertEqual(parent["calibration"]["cleanup"], "removed")
            self.assertTrue((out / "calibration.csv").exists())
            node["host_id"] = "replacement"
            self.assertIsNone(experiment.saved_threads(store))

    def test_live_progress_uses_operation_count_and_bounded_tail(self):
        job = Job()
        job.step("Load", 50, 75, 1000, "records")
        with patch.object(ycsb, "JOB", job):
            for _ in range(95):
                ycsb.report(
                    "2026-12-26 07:31:45:012 5 sec: 640 operations; 128.0 current ops/sec;"
                )
        self.assertEqual(job.progress["percent"], 66)
        self.assertEqual(job.progress["rate"], 128)
        self.assertEqual(len(job.output), 70)
        job.advance(1001)
        self.assertEqual(job.progress["percent"], 75)


class CleanStart(unittest.TestCase):
    def test_scope_and_confirmed_names_only(self):
        with tempfile.TemporaryDirectory() as work:
            store = Mock(mode="ip", home=Path(work))
            store.state.return_value = dict(active=["first"])
            node = dict(host_id="abc", ip="192.0.2.1")
            store.node.return_value = node
            mine = "dbmetron_" + "0" * 16
            other = "dbmetron_" + "1" * 16
            write_json(
                store.home / fresh.LEDGER,
                {
                    mine: dict(hosts=["abc"]),
                    other: dict(hosts=["xyz"]),
                    "system": dict(hosts=["abc"]),
                },
            )
            review = fresh.owned(store)
            self.assertEqual(review["keyspaces"], [mine])
            conn = Mock()
            with (
                patch.object(fresh, "session", return_value=nullcontext(conn)),
                patch.object(fresh, "tables", return_value={"usertable": "id"}),
            ):
                with self.assertRaises(LabError):
                    fresh.reset(store, [node], dict(review, keyspaces=[other]))
                store.update.assert_not_called()
                self.assertEqual(fresh.reset(store, [node], review), [mine])
                # Without this option Cassandra keeps the dropped data on disk.
                self.assertEqual(
                    [c.args[0] for c in conn.execute.call_args_list[-2:]],
                    [
                        f'ALTER TABLE "{mine}"."usertable" WITH allow_auto_snapshot = false',
                        f'DROP KEYSPACE "{mine}"',
                    ],
                )
                self.assertEqual(fresh.owned(store)["keyspaces"], [])

    def test_replaced_table_blocks_a_load_retry(self):
        store = Mock(mode="managed")
        store.state.return_value = dict(active=["first"])
        store.node.return_value = dict(ip="192.0.2.1")
        selection = dict(nodes=["192.0.2.1"], keyspaces=["ycsb"])
        for found in ({"usertable": "new"}, {"usertable": "old", "extra": "x"}):
            conn = Mock()
            with (
                patch.object(fresh, "session", return_value=nullcontext(conn)),
                patch.object(fresh, "tables", return_value=found),
                self.assertRaisesRegex(LabError, "identity"),
            ):
                fresh.reset(store, [dict(ip="192.0.2.1")], selection, retry_id="old")
            conn.execute.assert_not_called()

    def test_mismatch_refuses_restart(self):
        with (
            patch.object(node_agent, "admin_tool", return_value=b"ID : aaaa-bbbb"),
            patch.object(node_agent, "run") as run,
        ):
            with self.assertRaises(node_agent.Refused):
                node_agent.check_identity("", "cccc-dddd")
            run.assert_not_called()

    def test_failure_does_not_restart_the_next_node(self):
        targets = [(dict(ip="192.0.2." + str(i)), {}, str(i)) for i in (1, 2)]
        with (
            patch.object(cold, "command", side_effect=LabError("Not ready")) as invoke,
            patch.object(cold, "JOB", Job()),
        ):
            with self.assertRaises(LabError):
                cold.restart(Mock(), targets, {}, [])
            invoke.assert_called_once()

    def test_cold_includes_first_report(self):
        with tempfile.TemporaryDirectory() as work:
            job = Job()
            store = Mock()
            store.db.container = ""
            data = dict(cold_start=True, warmup=0, threads=8, before=10, action="none")
            meta = dict(
                id="cold", measurement=dict(host_monitoring=False), events=[], result={}
            )

            def wait(n, **kw):
                self.assertEqual(job.phase, "before")
                job.series.append(dict(phase=job.phase, ops=100, errors=0, boundary=0))

            with (
                patch.object(experiment, "JOB", job),
                patch.object(ycsb, "Traffic") as traffic,
                patch.object(experiment, "Monitor") as monitor,
            ):
                monitor.return_value.close.return_value = {}
                monitor.return_value.warnings = {}
                traffic.return_value.wait.side_effect = wait
                experiment.measure(store, [], None, data, meta, Path(work))
                self.assertEqual(traffic.return_value.wait.call_count, 1)
                self.assertEqual(meta["events"][0]["phase"], "before")
