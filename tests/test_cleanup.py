"""Cleaning every node before a test, and on request from the dashboard."""

import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace as Row
from unittest.mock import Mock, patch

from dbmetron import api, cleanup, experiment
from dbmetron.adapters import cassandra_admin, fresh, node_agent
from dbmetron.job import Job
from dbmetron.settings import LabError, write_json

MINE = "dbmetron_" + "0" * 16
LOST = "dbmetron_" + "1" * 16
TRIAL = "dbmetron_tune_" + "2" * 20
NODES = [dict(name=ip, ip=ip, port=9042) for ip in ("192.0.2.1", "192.0.2.2")]


class Cluster:
    """Answer the schema queries from a dictionary of keyspaces and their tables."""

    def __init__(self, keyspaces):
        self.keyspaces = keyspaces
        self.statements = []

    def execute(self, sql, params=(), timeout=None):
        if not sql.startswith("SELECT"):
            self.statements.append(sql)
            return []
        rows = []
        if "FROM system_schema.keyspaces" in sql:
            rows = [Row(keyspace_name=k) for k in self.keyspaces]
        elif "FROM system_schema.tables" in sql and "allow_auto_snapshot" not in sql:
            rows = [Row(table_name=t, id=t) for t in self.keyspaces[params[0]]]
        elif "allow_auto_snapshot" in sql:
            rows = [Row(column_name="allow_auto_snapshot")]
        if params and "FROM system_schema.keyspaces" in sql:
            rows = [r for r in rows if r.keyspace_name == params[0]]
        return Result(rows)


class Result(list):
    def one(self):
        return self[0] if self else None


class Cleanup(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.store = Mock(mode="ip", home=Path(work.name))
        self.store.state.return_value = dict(active=["a"], stopped=False)
        self.store.node.return_value = dict(host_id="abc", ip="192.0.2.1", port=9042)
        self.store.config.return_value = dict(cluster=dict(ssh_user="lab"))
        write_json(self.store.home / fresh.LEDGER, {MINE: dict(hosts=["abc"])})
        self.job = Job()
        self.stub(cleanup, "JOB", new=self.job)
        self.stub(fresh, "JOB", new=self.job)

    def stub(self, obj, key, **kwargs):
        p = patch.object(obj, key, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def cluster(self):
        data = {
            "system": ["local"],
            "system_auth": ["roles"],
            "ycsb": ["usertable"],
            "Shop": ["Orders", "customers"],
            MINE: ["usertable"],
            TRIAL: ["trial_1_8"],
        }
        conn = Cluster(data)
        self.stub(fresh, "session", side_effect=lambda n: nullcontext(conn))
        return conn

    def test_review_lists_everything_except_system_keyspaces(self):
        self.cluster()
        self.assertEqual(fresh.owned(self.store)["keyspaces"], [MINE])
        self.assertEqual(
            fresh.review(self.store)["keyspaces"], ["Shop", MINE, TRIAL, "ycsb"]
        )

    def test_reset_drops_only_the_confirmed_selection(self):
        conn = self.cluster()
        reset = dict(nodes=["192.0.2.1"], keyspaces=["Shop", MINE])
        fresh.reset(self.store, NODES[:1], reset)
        self.assertEqual(
            conn.statements,
            [
                'ALTER TABLE "Shop"."Orders" WITH allow_auto_snapshot = false',
                'ALTER TABLE "Shop"."customers" WITH allow_auto_snapshot = false',
                'DROP KEYSPACE "Shop"',
                f'ALTER TABLE "{MINE}"."usertable" WITH allow_auto_snapshot = false',
                f'DROP KEYSPACE "{MINE}"',
            ],
        )

    def test_selection_rejects_system_and_malformed_names(self):
        nodes = ["192.0.2.1"]
        self.assertTrue(
            fresh.approved(self.store, dict(nodes=nodes, keyspaces=[MINE, "ycsb"]))
        )
        for names in (
            [TRIAL],
            [MINE, MINE],
            [MINE, "system"],
            [MINE, "system_auth"],
            [MINE, "SYSTEM_schema"],
            [MINE, 'x"; DROP'],
            [MINE, None],
        ):
            reset = dict(nodes=nodes, keyspaces=names)
            self.assertFalse(fresh.approved(self.store, reset), names)
        self.assertFalse(fresh.approved(self.store, None))
        self.assertFalse(
            fresh.approved(self.store, dict(nodes=["192.0.2.9"], keyspaces=[MINE]))
        )

    def test_space_is_checked_after_cleaning_and_waits_for_deletion(self):
        meta = {}
        self.stub(experiment, "JOB", new=Mock())
        check = self.stub(experiment.validation, "check")
        full = LabError("Disk space preflight stopped")

        def space(meta, report, stage, calibration):
            meta.setdefault("disk_preflight", []).append(stage)
            if check.call_count == 1:
                raise full

        self.stub(experiment.reliability, "space", side_effect=space)
        experiment.check_free_space(self.store, {}, NODES, meta, None, {})
        self.assertEqual(meta["disk_preflight"], ["After cleaning"])
        self.assertEqual(check.call_count, 2)
        self.stub(experiment, "SPACE_WAIT", new=-1)
        check.reset_mock()
        with self.assertRaises(LabError):
            experiment.check_free_space(self.store, {}, NODES, meta, None, {})

    def looks(self, *states):
        rows = [
            dict(host_id=h, peers={"h1", "h2"} - {h}, keyspaces=k, snapshots=s)
            for h, k, s in states
        ]
        return self.stub(cleanup, "look", side_effect=rows)

    def test_every_node_is_swept_and_read_back(self):
        self.looks(
            ("h1", [], {LOST: 5_000_000}),
            ("h1", [], {}),
            ("h2", [], {}),
            ("h2", [], {}),
        )
        clear = self.stub(cleanup, "clear_snapshots")
        rows = cleanup.sweep(self.store, NODES, [MINE])
        clear.assert_called_once_with(self.store, NODES[0], "h1")
        self.assertEqual([r["clean"] for r in rows], [True, True])
        self.assertEqual(rows[0]["cleared_bytes"], 5_000_000)
        cleanup.require_clean(rows)

    def test_remaining_snapshots_are_reported(self):
        self.store.config.return_value = dict(cluster=dict(ssh_user=""))
        self.looks(("h1", [], {LOST: 5_000_000}))
        rows = cleanup.sweep(self.store, NODES[:1], [])
        self.assertIn("Enable SSH", rows[0]["detail"])
        self.assertIn("5.0 MB", rows[0]["detail"])
        with self.assertRaisesRegex(LabError, "not fully clean"):
            cleanup.require_clean(rows)

    def test_node_that_keeps_the_keyspace_stops_the_run(self):
        self.stub(cleanup, "SCHEMA_WAIT", new=-1)
        self.looks(("h1", [MINE], {}))
        with self.assertRaisesRegex(LabError, "still holds"):
            cleanup.sweep(self.store, NODES[:1], [MINE])

    def test_node_agent_checks_the_host_before_clearing(self):
        tool = self.stub(node_agent, "admin_tool", return_value=b"ID : aa-bb")
        with self.assertRaises(node_agent.Refused):
            node_agent.clear_snapshots("", "x", dict(expected_host_id="cc-dd"))
        tool.assert_called_once_with("", "info")
        node_agent.clear_snapshots("", "x", dict(expected_host_id="aa-bb"))
        self.assertEqual(tool.call_args.args, ("", "clearsnapshot", "--all"))
        with self.assertRaises(LabError):
            cassandra_admin.validate("clear_snapshots", dict(kind="native"))


class CleanRoutes(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.job = Job()
        for module in (api, cleanup):
            p = patch.object(module, "JOB", self.job)
            p.start()
            self.addCleanup(p.stop)
        root = Path(work.name)
        self.client = api.create_app(root).test_client()
        self.config = root / "cassandra" / "ip" / "config.json"
        for path in root.rglob("ip"):
            self.config = path / "config.json"
        write_json(
            self.config,
            dict(
                engine="cassandra",
                cluster=dict(port=9042, ssh_user=""),
                nodes=[dict(NODES[0], host_id="abc")],
                profile="p1",
            ),
        )

    def post(self, data):
        return self.client.post("/api/clean?mode=ip", json=data)

    def test_confirmation_profile_and_lock(self):
        reset = dict(nodes=["192.0.2.1"], keyspaces=[LOST])
        with patch.object(self.job, "start") as start:
            for data in (
                {},
                dict(profile="old", confirm=reset),
                dict(profile="p1"),
                dict(profile="p1", confirm=dict(reset, keyspaces=["system"])),
            ):
                self.assertEqual(self.post(data).status_code, 400)
            start.assert_not_called()
            ok = self.post(dict(profile="p1", confirm=reset))
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(start.call_args.args[-1], reset)
        self.job.status = "running"
        self.assertEqual(self.post(dict(profile="p1", confirm=reset)).status_code, 400)


if __name__ == "__main__":
    unittest.main()
