"""Verify execution contracts, phase isolation and dataset-volume analytics."""

import csv
import tempfile
import unittest
import zipfile
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from dbmetron import experiment, export, metrics, research
from dbmetron.api import create_app
from dbmetron.job import Job
from dbmetron.settings import LabError, write_json
from dbmetron.workloads import ycsb


class Volume(unittest.TestCase):
    def setUp(self):
        self.test = dict(
            action="none",
            target=0,
            threads=32,
            load_threads=8,
            gb=10,
            workload="C",
            warmup=60,
        )
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_sweep_plan(self):
        plan = research.configure(
            self.test,
            dict(
                execution_mode="size_sweep",
                dataset_sizes=[5, 100, 2000],
                dataset_passes=2,
                repetitions=3,
            ),
        )
        self.assertEqual(
            (plan["runs"], plan["access_order"], plan["size_protocol"]),
            (9, "random", "coverage"),
        )
        self.assertEqual(
            (self.test["gb"], self.test["operation_count"], self.test["warmup"]),
            (5, 10000000, 0),
        )
        reset = dict(nodes=["192.0.2.1"], keyspaces=["ycsb"])
        self.test.update(reset=reset, thread_mode="manual")
        with (
            patch.object(experiment, "JOB", Job()),
            patch.object(experiment.fresh, "owned", return_value=reset),
            patch.object(experiment, "run_one") as trial,
        ):
            experiment.run(SimpleNamespace(mode="managed"), self.test)
        self.assertEqual(
            [x.args[1]["operation_count"] for x in trial.call_args_list],
            [10000000] * 3 + [200000000] * 3 + [4000000000] * 3,
        )
        self.assertEqual(
            [x.args[1]["batch"]["gb"] for x in trial.call_args_list],
            [5] * 3 + [100] * 3 + [2000] * 3,
        )

    def test_timed_size_sweep_preserves_workload(self):
        t = dict(self.test, workload="A")
        plan = research.configure(
            t,
            dict(
                execution_mode="size_sweep", size_protocol="time", dataset_sizes=[1, 2]
            ),
        )
        self.assertEqual(plan["size_protocol"], "time")
        self.assertNotIn("operation_count", t)
        self.assertEqual(t["warmup"], 60)

    def test_guards(self):
        for sizes in (
            [5],
            [5, 5],
            [2, 1],
            [0, 10],
            [2, 2001],
            ["a", 3],
            [False, 2],
            list(range(1, 34)),
        ):
            with self.assertRaises(LabError):
                research.configure(
                    self.test.copy(),
                    dict(execution_mode="size_sweep", dataset_sizes=sizes),
                )
        for opts in (
            dict(dataset_passes=0),
            dict(coverage_seed=-1),
            dict(access_order="zipfian"),
        ):
            with self.assertRaises(LabError):
                research.configure(
                    self.test.copy(), dict(execution_mode="coverage", **opts)
                )
        for change in (dict(workload="A"), dict(action="add")):
            with self.assertRaises(LabError):
                research.configure(
                    dict(self.test, **change), dict(execution_mode="coverage")
                )

    def test_order_and_calibration_isolation(self):
        research.configure(self.test, dict(execution_mode="coverage"))
        db = SimpleNamespace(
            binding="example", key="dummy", properties=lambda nodes, t: {}
        )

        def cmd(**opts):
            with patch.object(ycsb.subprocess, "Popen") as launch:
                ycsb.spawn(db, [], self.test, **opts)
                return launch.call_args.args[0]

        self.assertIn("insertorder=ordered", cmd(load=True))
        self.assertIn("workload=dbmetron.Coverage", cmd())
        self.assertIn("operationcount=10000000", cmd())
        self.assertNotIn(
            "workload=dbmetron.Coverage",
            cmd(calibration=dict(table="test", records=100, seconds=10)),
        )

    def test_proof_required_and_pass_budget(self):
        self.test["gb"] = 1
        research.configure(self.test, dict(execution_mode="coverage", dataset_passes=2))

        def execute(verified):
            lines = [
                "date time 5 sec: 1000000 operations; 200000 current ops/sec",
                "[READ], Return=OK, 1000000",
                "[OVERALL], RunTime(ms), 5000",
                "[OVERALL], Throughput(ops/sec), 200000",
                "[COVERAGE], Issued, 1000000",
                f"[COVERAGE], Verified, {verified}",
            ]
            job = Job()
            proc = Mock()
            proc.wait.return_value = 0
            with (
                patch.object(ycsb, "JOB", job),
                patch.object(ycsb, "spawn", return_value=proc),
                patch.object(
                    ycsb, "lines", side_effect=lambda *a, **kw: nullcontext(lines)
                ),
            ):
                result = ycsb.counted(None, [], self.test, self.root / "test.log", 0)
            self.assertEqual([r["dataset_pass"] for r in job.series], [1, 2])
            self.assertEqual(
                (
                    result["verified_records"],
                    result["duration_s"],
                    result["coverage_pct"],
                ),
                (2000000, 10, 100),
            )

        execute(1000000)
        with self.assertRaisesRegex(LabError, "coverage incomplete"):
            execute(999999)

    def test_io_and_jmx(self):
        a = dict(
            at=0,
            nic="eth",
            cpu=[0] * 8,
            rx=0,
            tx=0,
            disks={"vda": [0] * 7},
            jmx=dict(gc_count=7, gc_ms=100, compactions=1, compacted_bytes=0),
        )
        b = dict(
            a,
            at=2,
            cpu=[80] * 8,
            total=8 * 1024,
            used=1024,
            disks={"vda": [20, 2000, 90, 10, 500, 30, 1500]},
            jmx=dict(
                gc_count=10,
                gc_ms=125,
                compactions=3,
                storage_bytes=2**20,
                compacted_bytes=2**21,
            ),
        )
        r = metrics.delta(a, b)
        self.assertEqual(
            [
                r[k]
                for k in (
                    "disk_iops",
                    "disk_await_ms",
                    "disk_util_pct",
                    "disk_read_mb_s",
                    "disk_write_mb_s",
                )
            ],
            [15, 4, 75, 0.512, 0.128],
        )
        self.assertEqual(
            (r["gc_count"], r["gc_ms"], r["compactions"], r["storage_ram_pct"]),
            (3, 25, 2, 12.5),
        )
        stats = metrics.summarize([dict(r, node="a", phase="load")] * 2)["load"]["a"]
        self.assertEqual(
            (
                stats["gc_ms_total"],
                stats["compacted_mib_total"],
                stats["storage_mib_end"],
            ),
            (50, 4, 1),
        )
        self.assertNotIn("disk_iops", metrics.delta(a, dict(b, disks={"vdb": [1] * 7})))

    def test_load_and_run_normalize_separately(self):
        r = dict(
            seconds=10,
            ram_total_mib_mean=1000,
            storage_mib_end=500,
            cpu_seconds=4,
            logical_cpus=2,
        )
        p = dict(operations=500, ops_mean=50, duration_s=10, errors=0)
        meta = dict(
            nodes=[dict(name="node")],
            test=dict(self.test, target=50),
            result=dict(
                phases=dict(load=p.copy(), before=p.copy()),
                resources=dict(load=dict(node=r), before=dict(node=r)),
                monitor_warnings={"node": "missing"},
            ),
        )
        research.phase_costs(meta)
        load = meta["result"]["phases"]["load"]
        self.assertEqual(load["storage_ram_ratio"], 0.5)
        self.assertAlmostEqual(load["dataset_ram_ratio"], 9.536743, places=5)
        self.assertNotIn("target_pct", load)
        self.assertIn("cpu_seconds", load)
        self.assertNotIn("cpu_seconds", meta["result"]["phases"]["before"])

    def test_phase_export_and_trends(self):
        items = []
        for i in [1, 2]:
            t = dict(self.test, gb=i, execution_mode="size_sweep")
            meta = dict(
                id=f"run{i}",
                batch=dict(id="id", total=2),
                test=t,
                elapsed_s=60,
                complete=True,
                result=dict(
                    phases=dict(
                        before=dict(ops_mean=300 * i), load=dict(ops_mean=200 * i)
                    )
                ),
            )
            items.append(meta)
            path = self.root / "runs" / meta["id"]
            path.mkdir(parents=True)
            write_json(path / "run.json", meta)
            with (path / "series.csv").open("w") as stream:
                writer = csv.DictWriter(stream, fieldnames=ycsb.COLUMNS)
                writer.writeheader()
                writer.writerow(
                    dict(phase="load", ops=500, interval_s=5, insert_p95_ms=10)
                )
        (study,) = research.studies(items)
        self.assertEqual([p["gb"] for p in study["points"]], [1, 2])
        self.assertEqual(study["points"][1]["load"][""]["ops_mean"]["mean"], 400)
        self.assertEqual(study["points"][1]["metrics"][""]["ops_mean"]["mean"], 600)
        client = create_app(self.root).test_client()
        self.assertEqual(
            client.get("/api/runs/run1/trends?phase=load&detail=all").json["workload"][
                "insert_p95_ms"
            ],
            [[5, 10]],
        )
        with (
            export.workbook(
                self.root / "runs", ["run1", "run2"], dict(phase="load")
            ) as output,
            zipfile.ZipFile(output) as archive,
        ):
            xml = archive.read("xl/workbook.xml")
            self.assertIn(b"Size 1 Load", xml)
            self.assertIn(b"Size 1 Run", xml)
            self.assertIsNone(archive.testzip())
