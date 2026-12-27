"""Freeing space on a single node. Run the real file commands in a temporary folder."""

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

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


if __name__ == "__main__":
    unittest.main()
