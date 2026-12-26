"""Cross-phase alignment, correlation guardrails and scoped heap administration."""

import csv
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from dbmetron import api, diagnostics, export, metrics
from dbmetron.adapters import cassandra_admin
from dbmetron.adapters import node_agent as agent
from dbmetron.job import Job
from dbmetron.settings import LabError, write_json
from dbmetron.workloads import ycsb


class Diagnosis(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "runs" / "trial"
        self.folder.mkdir(parents=True)
        self.work = []
        self.hosts = []
        for i in range(10):
            slow = i in (2, 4, 8)
            self.work.append(
                dict(
                    phase="before",
                    interval_s=5,
                    elapsed_s=100 + 5 * i,
                    ops=1000,
                    read_p99_ms=25 if slow else 8,
                    update_p99_ms=3,
                )
            )
            for n in (1, 2):
                bad = slow and n == 1
                self.hosts.append(
                    dict(
                        phase="before",
                        node=f"node{n}",
                        ip=f"192.0.2.{n}",
                        interval_s=5,
                        elapsed_s=100 + 5 * i + 0.1 * n,
                        interface="eth0",
                        gc_ms=300 if bad else 5,
                        heap_pct=90 if bad else 60,
                        pending_compactions=2 if bad else 0,
                        cpu_pct=96,
                        rx_mbps=940 if bad else 40,
                        tx_mbps=20,
                    )
                )
        self.job = Job()
        self.job.engine = "cassandra.ip"
        self.job.run_id = "trial"
        self.job.series = self.work
        for row in self.hosts:
            metrics.keep_jmx(self.job, row)
        write_json(
            self.folder / "run.json", dict(status="done", engine="cassandra", result={})
        )
        write_json(
            self.folder / "environment.json",
            dict(
                nodes=[
                    dict(
                        ip="192.0.2.1",
                        hardware=dict(network=dict(interface="eth0", link_mbps=1000)),
                    )
                ]
            ),
        )
        for filename, columns, rows in [
            ("resources.csv", metrics.COLUMNS, self.hosts),
            ("series.csv", ycsb.COLUMNS, self.work),
        ]:
            with (self.folder / filename).open("w", newline="") as out:
                writer = csv.DictWriter(out, fieldnames=columns)
                writer.writeheader()
                writer.writerows(rows)

    def test_api_agreement_and_scope(self):
        with patch.object(api, "JOB", self.job):
            c = api.create_app(self.root).test_client()
            path = "/api/job/diagnostics?run=trial&phase=before"
            self.assertEqual(c.get(path).status_code, 404)
            self.assertEqual(
                c.get(path + "&mode=ip").json,
                c.get("/api/runs/trial/diagnostics?phase=before").json,
            )
            self.assertEqual(
                c.get(path.replace("trial", "stale") + "&mode=ip").status_code, 404
            )
            self.assertEqual(
                c.get("/api/runs/trial/diagnostics?phase=bad").status_code, 400
            )

    def test_operation_specific_multiple_candidates(self):
        data = diagnostics.saved(self.folder, "before")
        self.assertEqual(data["operations"], ["read", "update"])
        read = data["nodes"]["192.0.2.1"]["reports"]["read"]
        self.assertEqual(read["status"], "Possible bottleneck")
        self.assertEqual(read["paired"], 10)
        self.assertEqual(read["slow"], 3)
        signals = {s["name"] for s in read["signals"] if s["candidate"]}
        self.assertEqual(
            signals,
            {"JVM GC", "Heap pressure", "Network pressure", "Compaction backlog"},
        )
        self.assertEqual(data["nodes"]["192.0.2.1"]["reports"]["update"]["slow"], 0)
        self.assertEqual(
            data["nodes"]["192.0.2.2"]["reports"]["read"]["status"],
            "No clear association",
        )
        self.assertFalse(diagnostics.saved(self.folder, "load")["nodes"])

    def test_throughput_only_and_short_windows(self):
        work = [
            dict(
                r,
                ops=500 if r["read_p99_ms"] > 10 else 1000,
                read_p99_ms=None,
                update_p99_ms=None,
            )
            for r in self.work
        ]

        def report(series):
            return diagnostics.analyze(series, self.hosts, "before")["nodes"][
                "192.0.2.1"
            ]["reports"]["throughput"]

        self.assertEqual(report(work)["slow"], 3)
        self.assertEqual(report(work[:7])["status"], "Insufficient paired samples")
        self.assertNotIn(
            "Network pressure", [s["name"] for s in report(work)["signals"]]
        )
        self.assertEqual(report([dict(r, boundary=1) for r in work])["paired"], 0)

    def test_half_overlap_or_invalid_counters_are_gaps(self):
        group = [dict(r, elapsed_s=r["elapsed_s"] + 2.4) for r in self.hosts[::2]]
        result = diagnostics.analyze(self.work, group, "before")["nodes"]["192.0.2.1"]
        self.assertEqual(result["reports"]["read"]["paired"], 0)
        self.assertNotIn("gc_ms", result["points"][0])
        self.assertIsNone(diagnostics.value({"ops": "NaN"}, "ops"))
        self.assertEqual(diagnostics.value({"ops": 0}, "ops"), 0)

    def test_evidence_sheet(self):
        with (
            export.workbook(self.root / "runs", ["trial"]) as output,
            zipfile.ZipFile(output) as z,
        ):
            self.assertIn(b"Bottleneck evidence", z.read("xl/workbook.xml"))
            self.assertTrue(
                any(
                    b"Possible bottleneck" in z.read(path)
                    for path in z.namelist()
                    if path.startswith("xl/worksheets/")
                )
            )

    def test_heap_readings(self):
        node = dict(at=5, nic="eth0", cpu=[0] * 8, rx=0, tx=0, used=512, total=1024)
        later = dict(
            node,
            at=10,
            jmx=dict(
                heap_initial=512 * 2**20,
                heap_used=256 * 2**20,
                heap_max=1024 * 2**20,
                heap_committed=768 * 2**20,
            ),
        )
        row = metrics.delta(node, later)
        self.assertEqual(row["heap_pct"], 25)
        self.assertEqual(row["heap_committed_mib"], 768)
        later["jmx"]["heap_max"] = 0
        self.assertNotIn("heap_pct", metrics.delta(node, later))


class NodeHeap(unittest.TestCase):
    def test_heap_only_and_restore(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(agent, "CONFIG", Path(tmp) / "cassandra.yaml"),
        ):
            agent.CONFIG.write_text("unchanged YAML")
            path = Path(tmp) / agent.JVM
            path.write_text("-Xms512M\n-Xmx1G\n-Dprivate=untouched\n")

            def call(action, **args):
                return agent.heap_settings("", "service", dict(action=action, **args))

            original = call("heap_read")
            self.assertNotIn("private", str(original))
            params = dict(
                revision=original["revision"], heap=dict(initial=1024, maximum=2048)
            )
            cassandra_admin.validate(
                "heap_apply", dict(params, kind="native", confirm=True)
            )
            with self.assertRaises(LabError):
                cassandra_admin.validate("heap_apply", dict(params, kind="native"))
            call("heap_apply", **params)
            with self.assertRaises(agent.Refused):
                call("heap_apply", **params)
            self.assertIn("-Xmx2048M", path.read_text())
            current = call("heap_read")
            call(
                "heap_restore",
                revision=current["revision"],
                backup_id=current["backups"][0],
            )
            self.assertEqual(call("heap_read")["heap"], original["heap"])
            self.assertIn("-Dprivate=untouched", path.read_text())
            self.assertEqual(agent.CONFIG.read_text(), "unchanged YAML")
