"""YCSB settings, created data and disk space, live and in the saved result."""

import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from dbmetron import export, metrics, probe, storage
from dbmetron.job import Job
from dbmetron.settings import write_json
from dbmetron.workloads import ycsb


def sample(free, data=None):
    return dict(
        space=dict(free=free, total=1000, path="/data"),
        jmx={} if data is None else dict(storage_bytes=data),
    )


class Space(unittest.TestCase):
    def test_first_reading_stays_as_the_start(self):
        job = Job()
        for free, data in ((900, 0), (300, 500), (600, None)):
            storage.keep(job, "a", sample(free, data))
        self.assertEqual(
            storage.snapshot(job)["nodes"]["a"],
            dict(start=900, free=600, lowest=300, total=1000, path="/data", data=500),
        )

    def test_unknown_space_is_not_zero(self):
        job = Job()
        storage.keep(job, "a", dict(space=None, jmx={}))
        self.assertEqual(job.space, {})
        storage.keep(job, "a", dict(space=None, jmx=dict(storage_bytes=5)))
        self.assertEqual(job.space, {"a": dict(data=5)})

    def test_sample_row_and_summary(self):
        a = dict(at=0, nic="eth", cpu=[0] * 8, rx=0, tx=0)
        b = dict(a, at=5, used=1, total=2, **sample(4_000_000_000))
        row = metrics.delta(a, b)
        self.assertEqual(row["disk_free_gb"], 4)
        stats = metrics.summarize([dict(row, node="a", phase="load")])["load"]["a"]
        self.assertEqual(stats["disk_free_gb_end"], 4)
        self.assertNotIn("disk_free_gb", metrics.delta(a, dict(b, space=None)))

    def test_monitor_ignores_samples_of_another_run(self):
        job = Job()
        job.run_id = "now"
        with patch.object(metrics, "JOB", job):
            for run_id in ("old", "now"):
                monitor = metrics.Monitor([], "", Path(), 0, run_id, "cassandra")
                monitor.keep_space(run_id, sample(1))
        self.assertEqual(list(job.space), ["now"])


class Dataset(unittest.TestCase):
    def test_load_and_inserts_are_separate(self):
        series = [
            dict(phase="load", operations=1_500_000, insert_samples=1_500_000),
            dict(phase="warmup", operations=9, insert_samples=1000),
            dict(phase="before", operations=9, insert_samples=2000),
            dict(phase="before", operations=9),
        ]
        self.assertEqual(
            storage.dataset(series, dict(gb=2)),
            dict(target_gb=2, loaded_gb=1.5, inserted_gb=0.003, records=1_503_000),
        )

    def test_reused_dataset_was_not_loaded(self):
        found = storage.dataset([dict(phase="before", operations=5)], dict(gb=2))
        self.assertIsNone(found["loaded_gb"])
        self.assertEqual(found["inserted_gb"], 0)


class DataDirectory(unittest.TestCase):
    def test_container_volume(self):
        mounts = [
            dict(Destination="/var/lib", Source="/other"),
            dict(Destination="/var/lib/cassandra", Source="/data/node"),
        ]
        with patch.object(
            probe.subprocess, "check_output", return_value=json.dumps(mounts)
        ):
            self.assertEqual(
                probe.mount_source("c", "/var/lib/cassandra/data"), "/data/node/data"
            )

    def test_configured_directories(self):
        text = (
            "cluster_name: x\ndata_file_directories:\n"
            "# comment\n  - /disk1/data\n  - '/disk2/data' # second\n"
            "commitlog_directory: /log\nseeds:\n  - /wrong\n"
        )
        with patch.object(probe.Path, "read_text", return_value=text):
            self.assertEqual(probe.configured_dirs(), ["/disk1/data", "/disk2/data"])

    def test_nearest_mount_and_escaped_names(self):
        text = "a / x\nb /data x\nc /data/my\\040disk x\n"
        with patch.object(probe.Path, "read_text", return_value=text):
            self.assertEqual(probe.filesystem("/data/my disk/c"), "/data/my disk")
            self.assertEqual(probe.filesystem("/database"), "/")

    def test_two_directories_on_one_disk_count_once(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(
                probe, "configured_dirs", return_value=[folder, folder + "/."]
            ),
        ):
            volumes = probe.data_volumes("")
        self.assertEqual(len(volumes), 1)
        found = probe.space(volumes)
        self.assertGreaterEqual(found["total"], found["free"])

    def test_missing_directory_gives_no_reading(self):
        with patch.object(probe, "configured_dirs", return_value=["/no/such/dir"]):
            self.assertEqual(probe.data_volumes(""), [])
        self.assertIsNone(probe.space([]))


class Settings(unittest.TestCase):
    def spawn(self, job, load, **extra):
        db = Mock(key="cassandra", binding="site.Binding")
        db.properties.return_value = dict(hosts="192.0.2.1")
        test = dict(
            gb=1,
            workload="A",
            distribution="uniform",
            threads=8,
            load_threads=32,
            target=500,
            _hdr="/tmp/private",
            **extra,
        )
        with (
            patch.object(ycsb, "JOB", job),
            patch.object(ycsb.shutil, "which", return_value="java"),
            patch.object(
                ycsb.subprocess, "Popen", return_value=SimpleNamespace(pid=1)
            ) as popen,
        ):
            ycsb.spawn(db, [], test, load)
        return popen.call_args.args[0]

    def test_each_stage_keeps_the_real_command_settings(self):
        job = Job()
        self.spawn(job, True)
        args = self.spawn(job, False)
        self.assertEqual(list(job.ycsb), ["load", "run"])
        load, run = job.ycsb["load"], job.ycsb["run"]
        self.assertEqual((load["threads"], load["target"]), (32, 0))
        self.assertEqual((run["threads"], run["target"]), (8, 500))
        self.assertEqual(run["java_heap"], "4g")
        for key, value in run["properties"].items():
            self.assertIn(f"{key}={value}", args)
        self.assertNotIn("/tmp/private", json.dumps(job.ycsb))

    def test_export_has_both_sheets(self):
        job = Job()
        self.spawn(job, False)
        storage.keep(job, "n1", sample(500))
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            for rid, extra in (
                (
                    "new",
                    dict(ycsb=job.ycsb, result=dict(storage=storage.snapshot(job))),
                ),
                ("old", dict(result={})),
            ):
                (root / rid).mkdir()
                write_json(
                    root / rid / "run.json",
                    dict(id=rid, status="done", nodes=[], test={}, **extra),
                )
            with (
                export.workbook(root, ["new", "old"]) as output,
                zipfile.ZipFile(output) as archive,
            ):
                xml = archive.read("xl/workbook.xml")
        self.assertIn(b'"Storage"', xml)
        self.assertIn(b'"YCSB settings"', xml)


if __name__ == "__main__":
    unittest.main()
