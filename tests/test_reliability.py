"""Regression tests for sustained calibration, failure evidence and recovery boundaries."""

import json
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

from dbmetron import calibration as c
from dbmetron import experiment as ex
from dbmetron import log_probe, research
from dbmetron import reliability as rel
from dbmetron.adapters import fresh
from dbmetron.api import create_app
from dbmetron.job import Job
from dbmetron.settings import LabError
from dbmetron.workloads import ycsb


class Reliability(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.store = Mock(mode="ip", runs=self.root / "runs", home=self.root)
        self.store.runs.mkdir()
        self.store.config.return_value = dict(cluster=dict(ssh_user="lab"))
        self.store.node.return_value = dict(
            name="a", ip="192.0.2.1", host_id="original"
        )
        self.store.state.return_value = dict(active=["a"], dataset=None)
        self.store.db = Mock(
            key="cassandra",
            label="Cassandra",
            container="",
            binding="test",
            dataset_fields=("gb",),
        )
        self.store.db.status.return_value = "UN"
        self.t = dict(
            gb=10,
            threads=64,
            load_threads=128,
            action="none",
            node="",
            workload="A",
            distribution="uniform",
            rf=1,
            cl="ONE",
            compression=False,
            target=0,
            reload=True,
            thread_mode="manual",
            keyspace="dbmetron_0123456789abcdef",
            reset=dict(nodes=["192.0.2.1"], keyspaces=[]),
            load_recovery=True,
        )
        self.job = Job()
        for module in (rel, ex, c, ycsb):
            self.stub(module, "JOB", new=self.job)
        self.report = dict(
            stages=[dict(nodes=[dict(name="a", data_free_bytes=25_000_000_000)])]
        )

    def stub(self, obj, key, **kwargs):
        p = patch.object(obj, key, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def pipeline(self):
        self.stub(ex.validation, "check", return_value=self.report)
        self.stub(ex.validation, "coverage")
        self.stub(ex.environment, "capture")
        self.stub(ycsb, "preflight")
        self.stub(fresh, "session", side_effect=lambda n: nullcontext(Mock()))
        self.stub(fresh, "table_id", return_value="original-table")
        self.stub(fresh, "remember")
        self.reset = self.stub(fresh, "reset", return_value=[])
        self.stub(
            fresh,
            "owned",
            side_effect=lambda s: dict(
                nodes=["192.0.2.1"], keyspaces=[self.t["keyspace"]]
            ),
        )
        self.sweep = self.stub(ex.cleanup, "sweep", return_value=[])
        self.stub(rel, "cursors", return_value={})
        self.run_stage = self.stub(ex, "measure")

    def fail(self, db, nodes, t, meta, out):
        (out / "load.log").write_text(
            "DBMETRON_DRIVER com.datastax.driver.core.exceptions.WriteTimeoutException\n[INSERT], Return=OK, 2030426\n[INSERT], Return=ERROR, 128\n"
        )
        (out / "resources.csv").write_text(
            "node,phase,elapsed_s,interval_s,cpu_pct,ram_pct,heap_pct,gc_ms,disk_util_pct,disk_await_ms,pending_compactions\na,load,5,5,100,10,40,0,20,1,0\na,load,40,5,32,93,91,520,99,36,8\n"
        )
        self.job.series.append(dict(phase="load", errors=128, elapsed_s=45))
        raise ycsb.LoadFailure("failed inserts", 2030426, 128, 42)

    def test_strict_server_rejects_recovery(self):
        for value in (True, "false", 1):
            with self.assertRaises(LabError):
                research.configure(
                    dict(action="none"), dict(strict_research=True, load_recovery=value)
                )

    def test_strict_stops_without_retry_even_if_called_directly(self):
        self.pipeline()
        self.t["strict_research"] = True
        load = self.stub(ex, "measure_load", side_effect=self.fail)
        with self.assertRaises(ycsb.LoadFailure):
            ex.run(self.store, self.t)
        load.assert_called_once()
        self.run_stage.assert_not_called()
        self.assertEqual(self.t["load_threads"], 128)
        self.assertEqual(self.t["threads"], 64)
        m = json.loads((self.store.runs / self.job.run_id / "run.json").read_text())
        self.assertEqual(
            m["measurement"]["thread_counts"], dict(load=128, benchmark=64, locked=True)
        )

    def test_recovery_keeps_archive_and_uses_verified_reset(self):
        self.pipeline()
        history = []

        def action(*args):
            self.assertEqual(self.job.series, [])
            history.append((args[2]["load_threads"], args[2]["threads"]))
            if len(history) < 3:
                self.fail(*args)
            return 0

        self.stub(ex, "measure_load", side_effect=action)
        ex.run(self.store, self.t)
        self.run_stage.assert_called_once()
        self.assertEqual(history, [(128, 64), (64, 64), (32, 64)])
        self.assertEqual(self.reset.call_count, 3)
        self.assertEqual(self.reset.call_args.kwargs["retry_id"], "original-table")
        client = create_app(self.root).test_client()
        runs = client.get("/api/runs").json
        self.assertEqual([r["status"] for r in runs], ["done", "error", "error"])
        self.assertEqual(len({r["test"]["keyspace"] for r in runs}), 3)
        self.assertEqual(runs[0]["test"]["retry_of"], runs[1]["id"])
        for m in runs[1:]:
            with client.get("/api/runs/" + m["id"] + "/failure.json") as reply:
                f = reply.json
                self.assertEqual(f["driver"]["inserted"], 2030426)
                self.assertEqual(f["driver"]["exceptions"], ["WriteTimeoutException"])
                self.assertEqual(f["nodes"][0]["peaks"]["cpu_pct"], 32)
                self.assertIn("Disk latency", f["nodes"][0]["signals"])
                self.assertIn("JVM GC", f["nodes"][0]["signals"])

    def test_retries_bounded(self):
        self.pipeline()
        load = self.stub(ex, "measure_load", side_effect=self.fail)
        with self.assertRaises(ycsb.LoadFailure):
            ex.run(self.store, self.t)
        self.assertEqual(load.call_count, 3)
        self.run_stage.assert_not_called()

    def test_storage_errors_block_retry(self):
        self.pipeline()
        rel.cursors.return_value = {"a": {"epoch": 1}}
        self.stub(
            rel,
            "remote_log",
            return_value=dict(events={"Storage full": dict(count=1)}, status="Read"),
        )
        load = self.stub(ex, "measure_load", side_effect=self.fail)
        with self.assertRaises(ycsb.LoadFailure):
            ex.run(self.store, self.t)
        load.assert_called_once()

    def test_no_retry_of_run_error_or_cancellation(self):
        self.pipeline()
        self.stub(ex, "measure_load", return_value=0)
        self.run_stage.side_effect = LabError("Run failed")
        with self.assertRaisesRegex(LabError, "Run failed"):
            ex.run(self.store, self.t)
        self.reset.assert_called_once()
        self.run_stage.assert_called_once()

    def test_ownership_change_blocks_recovery(self):
        self.pipeline()
        fresh.owned.side_effect = None
        fresh.owned.return_value = dict(nodes=["192.0.2.1"], keyspaces=["unrelated"])
        self.stub(ex, "measure_load", side_effect=self.fail)
        with self.assertRaisesRegex(LabError, "ownership changed"):
            ex.run(self.store, self.t)
        self.reset.assert_called_once()

    def test_a_disk_stall_is_named_and_a_wrapped_timeout_is_a_timeout(self):
        (self.root / "load.log").write_text(
            "DBMETRON_DRIVER a.WriteTimeoutException\n"
            "DBMETRON_DRIVER a.NoHostAvailableException a.OperationTimedOutException\n"
        )
        (self.root / "resources.csv").write_text(
            "node,phase,elapsed_s,interval_s,disk_util_pct,disk_iops\na,load,95,5,100,4.8\n"
        )
        meta = dict(measurement=dict(host_monitoring=False, record_count=10))
        exc = ycsb.LoadFailure("failed", 5, 16, 95)
        rel.investigate(self.root, meta, [dict(name="a")], "", {}, "load", exc)
        found = meta["failure_diagnostics"]
        self.assertIn("Disk stall", found["nodes"][0]["signals"])
        self.assertIn(rel.RULES["Disk stall"], found["advice"])
        self.assertTrue(found["retry_safe"])
        self.assertFalse(any("schema" in advice for advice in found["advice"]))

    def test_disk_checks_per_node_and_watch(self):
        meta = dict(test=self.t, nodes=[{}])
        rel.space(
            meta,
            self.report,
            "start",
            c.settings(dict(mode="standard", sustainable=True), gb=10),
        )
        self.assertEqual(meta["disk_preflight"][0]["status"], "Watch")
        self.assertEqual(rel.record_budget(meta), 12_500_000)
        self.report["stages"][0]["nodes"].append(
            dict(name="b", data_free_bytes=9_999_999_999)
        )
        with self.assertRaisesRegex(LabError, "b · start"):
            rel.space(meta, self.report, "start")
        self.report["stages"][0]["nodes"][1].pop("data_free_bytes")
        rel.space(meta, self.report, "start")
        self.t["strict_research"] = True
        with self.assertRaisesRegex(LabError, "unavailable"):
            rel.space(meta, self.report, "start")

    def test_log_cursor_and_sanitization(self):
        stub = self.root / "system.log"
        stub.write_text("Old OutOfMemoryError\n")
        self.stub(log_probe, "SYSTEM", new=stub)
        cursor = log_probe.probe("", None)
        with stub.open("a") as f:
            f.write(
                "WARN 2026-01-01 01:02:03 WriteTimeoutException key=private\nGCInspector\n"
            )
        events = log_probe.probe("", cursor)
        self.assertEqual(set(events["events"]), {"Write timeout", "GC pause"})
        self.assertNotIn("private", json.dumps(events))
        stub.write_text("x")
        self.assertEqual(log_probe.probe("", cursor)["status"], "Log rotated")

    def test_stalled_tail_is_ineligible_even_on_timeout(self):
        opts = c.settings(dict(threads=[16, 128], sustainable=True))
        fail = c.stability(
            dict(ok=True, elapsed_s=65),
            [80, 100, 102, 105, 66, 55],
            dict(opts, dataset_records=1_000_000),
        )
        self.assertFalse(fail["ok"])
        self.assertEqual(fail["early_ops"], 100)
        rows = [
            dict(phase="load", threads=n, ok=True, ops=n, p99_ms=2)
            for n in opts["threads"]
        ]
        rows.append(dict(phase="stability", threads=128, **fail))
        self.assertEqual(c.rank(rows, opts, "load", partial=True)[0]["threads"], 16)

    def test_calibration_rejects_peak_and_checks_runner_up(self):
        self.store.config.return_value = dict(profile="a")
        self.stub(ycsb, "preflight")
        self.stub(c.IP_ADAPTERS["cassandra"], "preflight")
        self.stub(c, "session", return_value=nullcontext(Mock()))

        def sample(db, nodes, t, opts, load, log):
            if load and opts.get("stability_trial") and t["threads"] == 128:
                return dict(ok=False, reason="Write timeout")
            return dict(ok=True, ops=t["threads"] * 100, p99_ms=4)

        self.stub(c, "trial", side_effect=sample)
        opts = c.settings(dict(threads=[32, 128], sustainable=True))
        selected = c.run(self.store, self.t, opts)
        self.assertEqual(selected, dict(threads=128, load_threads=32))
        self.assertEqual(
            [
                r["threads"]
                for r in self.job.calibration["trials"]
                if r["phase"] == "stability"
            ],
            [128, 32],
        )

    def test_invalid_stability_settings(self):
        for opts in (
            dict(stability_seconds=14),
            dict(stability_seconds=301),
            dict(sustainable="yes"),
        ):
            with self.assertRaises(LabError):
                c.settings(opts)

    def test_strict_operation_limit_never_clamps_benchmark_threads(self):
        self.pipeline()
        self.t.update(strict_research=True, operation_count=8, load_recovery=False)
        self.stub(ex, "measure_load")
        with self.assertRaisesRegex(LabError, "will not reduce"):
            ex.run(self.store, self.t)
        self.assertEqual(self.t["threads"], 64)
        ex.measure_load.assert_not_called()

    def test_cancelled_load_never_retries(self):
        self.pipeline()
        load = self.stub(ex, "measure_load", side_effect=ex.Cancelled)
        with self.assertRaises(ex.Cancelled):
            ex.run(self.store, self.t)
        load.assert_called_once()
        self.assertEqual(
            json.loads((self.store.runs / self.job.run_id / "run.json").read_text())[
                "status"
            ],
            "cancelled",
        )

    def test_validation_does_not_cross_phases(self):
        opts = c.settings(dict(threads=[16, 64], repeats=1))
        rows = [
            dict(phase=phase, threads=n, ok=True, ops=n, p99_ms=2)
            for n in opts["threads"]
            for phase in ("load", "benchmark")
        ]
        rows.append(
            dict(phase="benchmark_stability", threads=64, ok=False, reason="Overload")
        )
        self.assertEqual(c.rank(rows, opts, "load")[0]["threads"], 64)
        self.assertEqual(c.rank(rows, opts, "benchmark")[0]["threads"], 16)

    def test_partial_duration_and_stalls(self):
        opts = dict(records=5000, dataset_records=10000, stability_seconds=15)
        self.assertFalse(c.stability(dict(ok=True, elapsed_s=10), [30, 30], opts)["ok"])
        self.assertFalse(
            c.stability(dict(ok=True, elapsed_s=15), [30, 0, 30], opts)["ok"]
        )
        self.assertTrue(
            c.stability(dict(ok=True, elapsed_s=15), [100, 90, 80], opts)["ok"]
        )
        opts["records"] = 10000
        self.assertTrue(c.stability(dict(ok=True, elapsed_s=10), [30, 30], opts)["ok"])

    def test_driver_evidence_uses_only_exception_types(self):
        path = self.root / "ycsb.log"
        path.write_text(
            "DBMETRON_DRIVER com.datastax.driver.core.exceptions.OperationTimedOutException key=private\n"
        )
        result = rel.driver_evidence(path)
        self.assertEqual(result["exceptions"], ["OperationTimedOutException"])
        self.assertNotIn("private", json.dumps(result))
