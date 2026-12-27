"""Freeing space on a single node. Run the real file commands in a temporary folder."""

import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from dbmetron import capacity, provision, reliability
from dbmetron.adapters import cassandra_admin, node_agent
from dbmetron.settings import LabError

LIVE = "a" * 32
GONE = "b" * 32


class FreeSpace(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        yaml = f'x: 1\ndata_file_directories:\n  # note\n  - "{self.root}"\nother:\n  - /no\n'
        self.stub("read_config", return_value=yaml.encode())
        self.tool = self.stub("admin_tool", return_value=b"ID : aa-bb")
        self.stub("HOME", new=self.root / "none")

    def stub(self, key, **kwargs):
        p = patch.object(node_agent, key, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def table(self, name, age=3600):
        folder = self.root / name
        (folder / "snapshots" / "old").mkdir(parents=True)
        (folder / "nb-1-big-Data.db").write_bytes(b"x" * 100)
        (folder / "snapshots" / "old" / "nb-0-big-Data.db").write_bytes(b"x" * 10)
        os.link(folder / "nb-1-big-Data.db", folder / "snapshots" / "old" / "same.db")
        stamp = time.time() - age
        os.utime(folder, (stamp, stamp))
        return folder

    def test_data_folders_come_from_the_configuration(self):
        self.assertEqual(node_agent.data_folders(""), [str(self.root)])
        self.stub("read_config", return_value=b"# data_file_directories:\n#  - /x\n")
        self.assertEqual(node_agent.data_folders(""), ["/var/lib/cassandra/data"])

    def test_only_old_folders_of_unknown_tables_are_dropped_tables(self):
        gone = self.table(f"shop/orders-{GONE}")
        self.table(f"shop/orders-{LIVE}")
        self.table(f"shop/fresh-{'c' * 32}", age=0)
        self.table(f"system/local-{'d' * 32}")
        self.table("shop/notes")
        found = node_agent.dropped_tables("", [str(self.root)], {LIVE})
        self.assertEqual(found, [str(gone)])

    def test_clean_removes_the_dropped_table_and_keeps_live_files(self):
        gone = self.table(f"shop/orders-{GONE}")
        live = self.table(f"shop/orders-{LIVE}")
        params = dict(live=[LIVE], expected_host_id="aa-bb", action="space_scan")
        scan = node_agent.free_space("", "x", params)
        item = next(i for i in scan["items"] if i["key"] == "data")
        # The dropped table's hard-linked pair is not counted. The live snapshot has 10.
        self.assertEqual((item["bytes"], item["folders"]), (20, 1))
        params.update(action="space_clean", items=["data"])
        result = node_agent.free_space("", "x", params)
        self.assertEqual(result["freed"], 10)
        self.assertFalse(gone.exists())
        self.assertTrue((live / "nb-1-big-Data.db").exists())
        self.tool.assert_called_with("", "clearsnapshot", "--all", timeout=600)

    def test_unknown_schema_or_other_host_never_removes_data(self):
        gone = self.table(f"shop/orders-{GONE}")
        params = dict(live=None, action="space_clean", items=["data"])
        with self.assertRaises(node_agent.Refused):
            node_agent.free_space("", "x", params)
        params.update(live=[], expected_host_id="cc-dd")
        with self.assertRaises(node_agent.Refused):
            node_agent.free_space("", "x", params)
        self.assertTrue(gone.exists())

    def test_request_needs_confirmation_and_known_items(self):
        good = dict(kind="native", confirm=True, items=["logs"])
        cassandra_admin.validate("space_clean", good)
        for change in (
            dict(confirm=False),
            dict(items=[]),
            dict(items=["/etc"]),
            dict(items=["logs", "logs"]),
            dict(live=[]),
        ):
            with self.assertRaises(LabError):
                cassandra_admin.validate("space_clean", {**good, **change})

    def test_only_released_commit_log_segments_are_offered(self):
        folder = self.root / "commitlog"
        folder.mkdir()
        self.stub("read_config", return_value=f"commitlog_directory: {folder}".encode())
        for n in range(4):
            (folder / f"CommitLog-7-10{n}.log").write_bytes(b"x")
        item = node_agent.space_items("", [])["commitlog"]
        self.assertEqual(
            [Path(p).name for p in item["paths"]],
            ["CommitLog-7-100.log", "CommitLog-7-101.log"],
        )

    def test_large_folders_are_split_without_double_counting(self):
        sizes = {
            "/": 1000,
            "/home": 600,
            "/home/a": 550,
            "/home/a/x.iso": 500,
            "/var": 300,
            "/var/lib": 40,
        }
        found = node_agent.largest(sizes, "/", 100)
        self.assertEqual(
            found,
            [(500, "/home/a/x.iso", False), (300, "/var", False), (100, "/", True)],
        )

    def test_places_are_named_by_the_closest_parent(self):
        places = {**node_agent.PLACES, "/data/c": "Cassandra data"}
        self.assertEqual(node_agent.describe("/data/c/shop", places), "Cassandra data")
        self.assertEqual(node_agent.describe("/home/me/a", places), "Personal files")
        self.assertEqual(node_agent.describe("/data/other", places), "Not recognized")

    def test_only_disabled_snap_revisions_are_old(self):
        text = (
            "Name    Version  Rev    Tracking       Publisher   Notes\n"
            "core20  1        2318   latest/stable  canonical   base,disabled\n"
            "core20  2        2379   latest/stable  canonical   base\n"
            "mine    0.1      x1     -              -           disabled\n"
        )
        self.stub("attempt", return_value=text)
        self.assertEqual(node_agent.old_snaps(), [("core20", "2318"), ("mine", "x1")])

    def test_docker_reclaimable_counts_images_and_cache_only(self):
        self.stub("Path")
        text = (
            "Images\t1.5GB (60%)\nContainers\t9GB (90%)\n"
            "Local Volumes\t3GB (100%)\nBuild Cache\t20MB\n"
        )
        self.stub("attempt", return_value=text)
        self.assertEqual(node_agent.docker_reclaimable(), [1500000000, 20000000])

    def test_live_disk_reads_the_checked_filesystem_only(self):
        ident = "a" * 64
        cmd = provision.disk_command(
            dict(kind="docker", container_id=ident, disk_path="/var/lib/cassandra")
        )
        self.assertIn(f"exec {ident} df -Pk -- /var/lib/cassandra", cmd)
        out = subprocess.run(
            [
                "sh",
                "-c",
                provision.disk_command(dict(kind="native", disk_path="/tmp /")),
            ],
            capture_output=True,
            text=True,
        ).stdout
        self.assertRegex(out, r"^disk_total_kib=\d+\ndisk_free_kib=\d+\n$")
        for path in (None, "/a;reboot", "$(id)", "relative"):
            self.assertIsNone(provision.disk_command(dict(disk_path=path)))

    def test_live_disk_pauses_during_measurement(self):
        setup, store = provision.Provisioner(), Mock(job_key="k")
        setup.disks = {"1": ("k", {"ip": "1"}, "df"), "2": ("other", {"ip": "2"}, "df")}
        text = "disk_total_kib=10\ndisk_free_kib=4\n"
        with (
            patch.object(provision, "JOB") as job,
            patch.object(provision, "sh", return_value=text) as sh,
        ):
            job.busy.return_value, job.phase = True, "run"
            self.assertEqual(setup.disk(store), dict(paused=True, rows=[]))
            sh.assert_not_called()
            job.phase = "load"
            (row,) = setup.disk(store)["rows"]
            self.assertEqual((row["ip"], row["disk_free_bytes"]), ("1", 4096))
            sh.side_effect = LabError("down")
            self.assertTrue(setup.disk(store)["rows"][0]["failed"])

    def test_disk_usage_needs_root(self):
        with patch("os.geteuid", return_value=1000):
            self.assertEqual(node_agent.disk_usage(""), [])

    def test_forecast_counts_the_space_that_cleaning_returns(self):
        store = Mock()
        store.state.return_value = {"active": ["a", "b"]}
        store.node.side_effect = lambda name: dict(name=name)
        seen = {
            "a": dict(name="a", free=5_000_000_000, reclaim=30_000_000_000),
            "b": dict(name="b", free=None, reclaim=0),
        }
        t = dict(gb=20, rf=2)
        with patch.object(capacity, "look", side_effect=lambda n: seen[n["name"]]):
            result = capacity.forecast(store, t)
            self.assertEqual(result["required"], 40_000_000_000)
            self.assertEqual([r["status"] for r in result["nodes"]], ["Low", "Unknown"])
            self.assertEqual(result["fits_gb"], 17)
            result = capacity.forecast(store, dict(t, gb=17))
            self.assertEqual(result["nodes"][0]["status"], "OK")

    def test_calibration_raises_the_peak_only(self):
        options = dict(mode="standard", threads=[1, 2], repeats=5, records=100_000)
        need = reliability.footprint(dict(gb=1, rf=1), 1, options)
        self.assertEqual(need, (2_000_000_000, 4_000_000_000))
        self.assertEqual(reliability.fit(3_000_000_000, *need), "Watch")


if __name__ == "__main__":
    unittest.main()
