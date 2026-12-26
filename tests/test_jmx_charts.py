"""Cross-check live and archived Cassandra data with the editable Excel series."""

import csv
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from dbmetron import api, export, metrics, research
from dbmetron.job import Job
from dbmetron.settings import write_json

CHART = "{http://schemas.openxmlformats.org/drawingml/2006/chart}"


def reading(node, phase, seconds, value):
    return dict(
        node=f"n{node}",
        ip=f"192.0.2.{node}",
        elapsed_s=seconds,
        phase=phase,
        interval_s=5,
        **{k: value for k in metrics.JMX},
    )


class JmxCharts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.job = Job()
        self.job.engine = "cassandra.ip"
        self.job.run_id = "trial"
        self.samples = [
            reading(1, "load", 6, 0),
            reading(2, "load", 6.5, 20),
            reading(1, "load", 11, 3),
            reading(1, "load", 16, 6),
            reading(1, "before", 100, 41),
            reading(2, "before", 101, 42),
        ]
        del self.samples[2]["gc_ms"]

    def save(self, rid, rows):
        folder = self.root / "runs" / rid
        folder.mkdir(parents=True, exist_ok=True)
        write_json(
            folder / "run.json",
            dict(status="done", engine="cassandra", complete=True, result={}),
        )
        with (folder / "resources.csv").open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=metrics.COLUMNS)
            writer.writeheader()
            writer.writerows(rows)

    def test_api_matches_saved_samples_without_mixing_phases(self):
        self.save("trial", self.samples)
        for row in self.samples:
            metrics.keep_jmx(self.job, row)
        with patch.object(api, "JOB", self.job):
            client = api.create_app(self.root).test_client()
            self.assertIsNone(client.get("/api/job").json["jmx"])
            data = client.get("/api/job?mode=ip").json["jmx"]
            self.assertEqual(list(metrics.JMX), data["fields"])
            for phase in ("load", "before"):
                archived = client.get(
                    "/api/runs/trial/trends?detail=all&phase=" + phase
                ).json
                indices = [0] + [
                    1 + archived["fields"].index(k) for k in data["fields"]
                ]
                for n in (1, 2):
                    self.assertEqual(
                        data["phases"][phase][f"n{n}"],
                        [
                            [p[k] for k in indices]
                            for p in archived["hosts"][f"192.0.2.{n}"]
                        ],
                    )
            self.assertEqual(
                [
                    x[1 + metrics.JMX.index("gc_ms")]
                    for x in data["phases"]["load"]["n1"]
                ],
                [0, None, 6],
            )

    def test_rolling_window_preserves_phase_origin_and_load(self):
        for i in range(metrics.LIVE_POINTS + 2):
            metrics.keep_jmx(self.job, reading(1, "load", 10 + i * 5, i))
        metrics.keep_jmx(self.job, reading(1, "before", 5000, 0))
        metrics.keep_jmx(self.job, reading(1, "warmup", 3000, 15))
        data = metrics.live_jmx(self.job)["phases"]
        self.assertEqual(set(data), {"load", "before"})
        self.assertEqual(len(data["load"]["n1"]), metrics.LIVE_POINTS)
        self.assertEqual(data["load"]["n1"][0][0], 15)
        self.assertEqual(data["before"]["n1"][0][0], 5)

    def test_excel_real_charts_filter_and_blank_gaps(self):
        self.save("one", self.samples)
        self.save("two", [dict(r, node="renamed") for r in self.samples])
        with (
            export.workbook(
                self.root / "runs",
                ["one", "two"],
                {"node": "192.0.2.1", "phase": "load"},
            ) as f,
            zipfile.ZipFile(f) as z,
        ):
            self.assertIsNone(z.testzip())
            xml = z.read("xl/workbook.xml")
            for label in ("JMX Load", "JMX Run"):
                self.assertIn(label.encode(), xml)
            charts = [
                z.read(p) for p in z.namelist() if p.startswith("xl/charts/chart")
            ]
            self.assertEqual(len(charts), 2 * len(metrics.JMX))
            for raw in charts:
                self.assertIn(b"192.0.2.1", raw)
                self.assertNotIn(b"192.0.2.2", raw)
                doc = ET.fromstring(raw)
                self.assertIsNotNone(doc.find(".//" + CHART + "scatterChart"))
                self.assertEqual(len(doc.findall(".//" + CHART + "ser")), 2)
            gc = next(
                c
                for c in charts
                if b"JMX Load data" in c and b"JVM collection time" in c
            )
            values = ET.fromstring(gc).find(".//" + CHART + "yVal")
            self.assertIn("$E$2:$E$4", values.find(".//" + CHART + "f").text)
            self.assertEqual([float(v.text) for v in values.iter(CHART + "v")], [0, 6])

    def test_old_runs_have_no_fabricated_jmx_values(self):
        self.save(
            "old",
            [
                {k: v for k, v in r.items() if k not in metrics.JMX}
                for r in self.samples
            ],
        )
        with export.workbook(self.root / "runs", ["old"]) as f, zipfile.ZipFile(f) as z:
            self.assertNotIn(b"JMX Load", z.read("xl/workbook.xml"))
        data = research.trends(
            self.root / "runs" / "old" / "resources.csv", "load", True
        )
        self.assertIsNone(data["192.0.2.1"][0][1 + research.TIMELINE.index("gc_count")])
