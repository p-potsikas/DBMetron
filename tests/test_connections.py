"""Existing Cassandra clusters. Keep these tests runnable without network access."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dbmetron.adapters import IP_ADAPTERS
from dbmetron.api import create_app
from dbmetron.connections import IPStore, addresses
from dbmetron.experiment import dataset, plan
from dbmetron.settings import LabError

IPS = ["192.0.2.10", "192.0.2.11"]
MODE = "?engine=cassandra&mode=ip"


def identify(node):
    return dict(
        cluster_name="test",
        datacenter="dc1",
        host_id="id" + node["ip"],
        version="5.0.3",
        peers=["id" + ip for ip in IPS if ip != node["ip"]],
    )


class Connections(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.client = create_app(root).test_client()
        self.db = IP_ADAPTERS["cassandra"]
        self.store = IPStore(self.db, root)
        fake = patch(
            "dbmetron.adapters.cassandra_ip.identify_one", side_effect=identify
        )
        self.identify = fake.start()
        self.addCleanup(fake.stop)

    def post(self, path, **kwargs):
        return self.client.post("/api/" + path + MODE, json=kwargs)

    def connect(self, ips=IPS, **kwargs):
        r = self.post("connect", ips=ips, **kwargs)
        self.assertEqual(r.status_code, 200, r.get_json())
        return r.get_json()["profile"]

    def test_runs_are_not_limited_by_default(self):
        profile = self.connect()
        self.assertEqual(self.store.test({"profile": profile})["target"], 0)

    def test_address_formats_and_invalid_input(self):
        self.assertEqual(addresses(" 192.0.2.10,\n192.0.2.11;"), IPS)
        for raw in (
            "",
            None,
            ["bad"],
            "host.local",
            "192.0.2.1:9042",
            "10.0.0.1 10.0.0.1",
            "0.0.0.0",
            "224.1.1.1",
        ):
            with self.subTest(raw=raw), self.assertRaises(LabError):
                addresses(raw)
        for bad in (dict(port=65536), dict(port=0), dict(ssh_user="bad user")):
            self.assertEqual(self.post("connect", ips=IPS, **bad).status_code, 400)
        self.identify.assert_not_called()

    def test_endpoints_are_persistent_and_do_not_need_ssh(self):
        with patch("dbmetron.metrics.Stream") as stream:
            profile = self.connect("\n".join(IPS), port=9142)
            stream.assert_not_called()
        cfg = (
            create_app(self.store.root)
            .test_client()
            .get("/api/config" + MODE)
            .get_json()
        )
        self.assertEqual(cfg["profile"], profile)
        self.assertEqual(self.store.state()["active"], IPS)
        self.assertEqual(self.client.get("/api/config").get_json()["nodes"], [])
        t = self.store.test(dict(profile=profile, rf=2))
        properties = self.db.properties(cfg["nodes"], t)
        self.assertEqual(properties["hosts"], ",".join(IPS))
        self.assertEqual(properties["port"], 9142)
        self.assertEqual(properties["cassandra.keyspace"], t["keyspace"])
        self.assertEqual(self.identify.call_count, 2)

    def test_foreign_alias_and_unreachable_nodes_preserve_previous_config(self):
        self.connect(IPS[:1])
        cfg = self.store.config()
        self.assertEqual(cfg["cluster"]["port"], 9042)
        for override in (
            dict(peers=[]),
            dict(host_id="id" + IPS[0]),
            dict(cluster_name="other"),
        ):
            self.identify.side_effect = lambda n: {
                **identify(n),
                **(override if n["ip"] == IPS[1] else {}),
            }
            self.assertEqual(self.post("connect", ips=IPS).status_code, 400)
            self.assertEqual(self.store.config(), cfg)
        self.identify.side_effect = LabError("unreachable")
        self.assertEqual(self.post("connect", ips=IPS).status_code, 400)
        self.assertEqual(self.store.config(), cfg)

    def test_recheck_identity_before_writes(self):
        profile = self.connect()
        nodes = self.store.config()["nodes"]
        t = self.store.test(dict(profile=profile))
        nodes[0]["host_id"] = "replaced"
        with self.assertRaises(LabError):
            self.db.preflight(nodes, t, None)

    def test_ssh_is_opt_in_and_checked_on_every_host(self):
        with patch("dbmetron.metrics.Stream") as stream:
            self.connect(ssh_user="lab")
            self.assertEqual([x.args[0]["ip"] for x in stream.call_args_list], IPS)
            self.assertEqual([x.args[1] for x in stream.call_args_list], ["", ""])
            self.assertEqual(stream.return_value.close.call_count, 2)
            stream.return_value.sample.side_effect = TimeoutError("timeout")
            self.assertEqual(
                self.post("connect", ips=IPS, ssh_user="new").status_code, 400
            )
            self.assertEqual(stream.return_value.close.call_count, 3)
            self.assertEqual(self.store.config()["cluster"]["ssh_user"], "lab")

    def test_stale_browser_and_managed_actions_are_rejected(self):
        profile = self.connect()
        for endpoint in (
            "cluster/start",
            "cluster/stop",
            "cluster/wipe",
            "cluster/status",
            "check",
            "config",
        ):
            self.assertEqual(self.post(endpoint).status_code, 400)
        for change in (dict(action="add"), dict(action="remove"), dict(rf=3)):
            self.assertEqual(
                self.post("plan", profile=profile, **change).status_code, 400
            )
        self.assertEqual(self.post("test", profile=profile).status_code, 400)
        self.connect(IPS[:1])
        self.assertEqual(
            self.post("test", profile=profile, confirm_load=True).status_code, 400
        )

    def test_reuse_follows_host_ids_and_dataset_settings(self):
        args = dict(profile=self.connect(), keyspace="system")
        t = self.store.test(args)
        self.assertRegex(t["keyspace"], "^dbmetron_[a-f0-9]{16}$")
        self.assertTrue(plan(self.store, t)["load"])
        self.store.update(dataset=dataset(self.db, t))
        args["profile"] = self.connect(IPS[::-1])
        self.assertFalse(plan(self.store, self.store.test(args))["load"])
        for change in (
            dict(gb=2),
            dict(reload=True),
            dict(rf=2),
            dict(compression=not t["compression"]),
        ):
            other = self.store.test({**args, **change})
            self.assertNotEqual(other["keyspace"], t["keyspace"])
            self.assertTrue(plan(self.store, other)["load"])
        self.connect(IPS[:1])
        self.assertIsNone(self.store.state()["dataset"])

    def test_prepare_creates_only_a_private_keyspace_and_table(self):
        t = self.store.test(dict(profile=self.connect()))
        with patch("dbmetron.adapters.cassandra_ip.session") as session:
            conn = session.return_value.__enter__.return_value
            self.db.prepare(self.store.config()["nodes"], t)
            queries = [c.args[0] for c in conn.execute.call_args_list]
            self.assertEqual(len(queries), 2)
            self.assertTrue(
                queries[0].startswith("CREATE KEYSPACE " + t["keyspace"] + " ")
            )
            self.assertTrue(
                queries[1].startswith("CREATE TABLE " + t["keyspace"] + ".usertable ")
            )
            with self.assertRaises(LabError):
                self.db.prepare(self.store.config()["nodes"], {**t, "keyspace": "ycsb"})
            self.assertEqual(conn.execute.call_count, 2)
