"""Regression tests for the CoreWorkload mix, phase statistics and Excel export."""

import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch
from xml.etree import ElementTree

from dbmetron import calibration, export
from dbmetron.api import create_app
from dbmetron.settings import LabError, write_json
from dbmetron.workloads import ycsb
from dbmetron.workloads.mix import OPERATIONS, PRESETS, configure


class Workloads(unittest.TestCase):
    def properties(self, name, **options):
        t = dict(workload=name, gb=2, target=0, distribution="uniform")
        configure(t, options)
        return ycsb.props(Mock(properties=lambda *_: {}), [], t)

    def test_core_presets(self):
        for name, expected in zip(
            "ABCDEF",
            [
                (50, 50, 0, 0, 0),
                (95, 5, 0, 0, 0),
                (100, 0, 0, 0, 0),
                (95, 0, 5, 0, 0),
                (0, 0, 5, 95, 0),
                (50, 0, 0, 0, 50),
            ],
        ):
            p = self.properties(name)
            self.assertEqual(
                p["requestdistribution"], "latest" if name == "D" else "zipfian"
            )
            self.assertEqual(
                [p[k + "proportion"] for k in OPERATIONS], [v / 100 for v in expected]
            )
        self.assertEqual(self.properties("E")["maxscanlength"], 100)

    def test_custom_values(self):
        p = self.properties(
            "custom",
            mix=dict(zip(OPERATIONS, ["1.25", 50, 0, 25, "23.75"])),
            maxscanlength=19,
        )
        self.assertEqual(p["readproportion"], 0.0125)
        self.assertEqual(p["readmodifywriteproportion"], 0.2375)
        self.assertEqual(p["maxscanlength"], 19)
        for raw in [
            None,
            {},
            dict(PRESETS["E"], read=1),
            dict(PRESETS["C"], scan=-1),
            dict(PRESETS["C"], read=True),
            dict(PRESETS["C"], update="NaN"),
            dict(PRESETS["C"], read="99.001", update=".999"),
            dict(PRESETS["A"], unknown=0),
        ]:
            with self.assertRaises(LabError):
                self.properties("custom", mix=raw)
        with self.assertRaises(LabError):
            self.properties("custom", mix=PRESETS["E"], maxscanlength=0)

    def test_extra_histograms_and_intended_latency(self):
        line = "2026-01-01 11:10:00 5 sec: 60 operations; 12 current ops/sec; [READ-MODIFY-WRITE: Count=5, 99=1000] [SCAN: Count=3, 99=2400] [INSERT: Count=7, 99=2100] [Intended-SCAN: Count=3, 99=4200] [INSERT-FAILED: Count=1, 99=100]"
        row = ycsb.parse_status(line, False)
        self.assertEqual(row["errors"], 1)
        self.assertEqual(ycsb.parse_status(line, True)["scan_p99_ms"], 4.2)
        self.assertTrue(set(row) <= set(ycsb.COLUMNS))
        summary = ycsb.summarize([dict(row, phase="before", boundary=0)])["before"]
        for k, n in (("readmodifywrite", 1), ("scan", 2.4), ("insert", 2.1)):
            self.assertEqual(summary[k + "_p99_median_ms"], n)
            self.assertEqual(summary[k + "_p99_worst_ms"], n)

    def test_composite_transactions_count_once(self):
        report = "[OVERALL], Throughput(ops/sec), 10\n[OVERALL], RunTime(ms), 10000\n"
        for key, n in [
            ("READ", 60),
            ("UPDATE", 40),
            ("SCAN", 20),
            ("INSERT", 10),
            ("READ-MODIFY-WRITE", 30),
        ]:
            report += (
                f"[{key}], Operations, {n}\n[{key}], 99thPercentileLatency(us), 3000\n"
            )
            if key != "READ-MODIFY-WRITE":
                report += f"[{key}], Return=OK, {n}\n"
        self.assertEqual(
            calibration.result(report, 0, False, {"seconds": 10})["operations"], 100
        )
        bad = report.replace("Return=OK, 40", "Return=OK, 39")
        self.assertFalse(calibration.result(bad, 0, False, {"seconds": 10})["ok"])


class Excel(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.client = create_app(root).test_client()
        self.folder = root / "runs" / "trial_1"
        self.folder.mkdir(parents=True, exist_ok=True)
        self.meta = dict(
            complete=True,
            status="done",
            engine="cassandra",
            nodes=[dict(name="n", ip="192.0.2.1")],
            test=dict(workload="A", note="=1+1"),
            result=dict(
                phases=dict(before=dict(ops_mean=125.4, read_p99_median_ms=1.15)),
                resources=dict(before=dict(n=dict(cpu_pct_mean=0, rx_mbps_mean=1.3))),
            ),
        )
        write_json(self.folder / "run.json", self.meta)
        (self.folder / "series.csv").write_text(
            "phase,sec,ops\nbefore,5,125.4\nbefore,10,180\n"
        )

    def test_excel_real_cells_and_charts(self):
        with self.client.post(
            "/api/runs/export", json={"ids": ["trial_1", "trial_1"]}
        ) as response:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, export.MIME)
            with zipfile.ZipFile(io.BytesIO(response.data)) as z:
                self.assertIsNone(z.testzip())
                self.assertIn("xl/charts/chart1.xml", z.namelist())
                self.assertIn(b"192.0.2.1", z.read("xl/worksheets/sheet4.xml"))
                self.assertIn(b"<v>125.4</v>", z.read("xl/worksheets/sheet5.xml"))
                sheet = ElementTree.fromstring(z.read("xl/worksheets/sheet2.xml"))
                self.assertEqual(len(sheet.findall(".//{*}row")), 2)
                self.assertFalse(sheet.findall(".//{*}f"))
                self.assertIn("=1+1", list(sheet.itertext()))

    def test_no_traversal_or_unfinished_runs(self):
        for ids in [[], [".."], ["../trial_1"], ["missing"], {}, [None]]:
            self.assertEqual(
                self.client.post("/api/runs/export", json={"ids": ids}).status_code, 400
            )
        write_json(self.folder / "run.json", dict(self.meta, status="running"))
        self.assertEqual(
            self.client.post("/api/runs/export", json={"ids": ["trial_1"]}).status_code,
            400,
        )

    def test_split_overflow_rows_without_data_loss(self):
        with (
            patch.object(export, "MAX_ROWS", 2),
            export.workbook(self.folder.parent, ["trial_1"]) as file,
            zipfile.ZipFile(file) as z,
        ):
            self.assertIn(b"YCSB intervals 2", z.read("xl/workbook.xml"))
            self.assertIn(b"<v>180</v>", z.read("xl/worksheets/sheet6.xml"))
