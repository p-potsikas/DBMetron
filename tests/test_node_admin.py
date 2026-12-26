"""Offline tests of node authorization, settings and deployment boundaries."""

import json
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dbmetron import api, provision
from dbmetron.adapters import cassandra_admin as admin
from dbmetron.adapters import node_agent as agent

IP = "172.16.79.135"
OTHER = "172.16.79.136"
ID = "a" * 64
READY = """kernel=Linux
distro=ubuntu
os=Ubuntu
apt=yes
sudo=yes
python3=/usr/bin/python3
version=Python 3.12
iproute2=/usr/bin/ip
check=complete
"""
NATIVE = READY + "cassandra=active\n"
DOCKER = READY + "docker_cli=yes\ncassandra_docker=running\ncontainer_id=" + ID + "\n"


class NodeActions(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.client = api.create_app(self.root).test_client()
        for module, attr, options in (
            (provision, "sh", dict(return_value=READY)),
            (admin, "sh", dict(return_value='{"target":"node","ready":true}')),
        ):
            mock = patch.object(module, attr, **options)
            setattr(self, "check" if module == provision else "run", mock.start())
            self.addCleanup(mock.stop)

    def review(self, read=READY):
        self.check.return_value = read
        rows = self.client.post(
            "/api/provision/check?mode=ip",
            json=dict(connection=dict(ips=[IP, OTHER], ssh_user="lab")),
        ).get_json()["rows"]
        return rows[0]["node_token"]

    def post(self, token, action, ip=IP, **args):
        return self.client.post(
            "/api/node/" + action + "?mode=ip",
            json=dict(ip=ip, node_token=token, **args),
        )

    def test_expired_replaced_wrong_address_and_busy(self):
        old = self.review()
        token = self.review()
        self.assertEqual(self.post(old, "info").status_code, 400)
        self.assertEqual(self.post(token, "info", OTHER).status_code, 400)
        with patch.object(provision.time, "monotonic", return_value=10**14):
            self.assertEqual(self.post(token, "info").status_code, 400)
        with patch.object(api.JOB, "busy", return_value=True):
            self.assertEqual(
                self.post(token, "restart", confirm=True, kind="native").status_code,
                400,
            )
        self.run.assert_not_called()

    def test_info_only_reads_requested_node(self):
        token = self.review()
        with patch.object(
            provision.environment,
            "collect",
            return_value=dict(cpu=dict(logical_cpus=8)),
        ) as collect:
            res = self.post(token, "info")
            self.assertEqual(res.get_json()["hardware"]["cpu"]["logical_cpus"], 8)
            self.assertEqual(collect.call_args.args[0]["ip"], IP)
        self.run.assert_not_called()
        self.assertFalse(any(self.root.rglob("config.json")))

    def test_install_requires_consent_and_no_existing_database(self):
        token = self.review()
        for bad in (
            dict(kind="native"),
            dict(confirm=True, kind="other"),
            dict(confirm=True, kind="native", command="ignored"),
            dict(confirm=True, kind="native", network="true"),
        ):
            self.assertEqual(self.post(token, "install", **bad).status_code, 400)
        self.check.return_value = NATIVE
        self.assertEqual(
            self.post(token, "install", kind="native", confirm=True).status_code, 400
        )
        self.assertEqual(
            self.post(
                self.review(NATIVE), "install", kind="native", confirm=True
            ).status_code,
            400,
        )
        self.run.assert_not_called()

    def test_install_both_methods_and_redaction(self):
        for kind in ("native", "docker"):
            token = self.review()
            options = dict(
                kind=kind,
                confirm=True,
                network=kind == "native",
                engine=kind == "docker",
                sudo_password="only-this-request",
            )
            res = self.post(token, "install", **options)
            self.assertEqual(res.status_code, 200)
            node, cmd = self.run.call_args.args
            self.assertEqual(node["ip"], IP)
            self.assertNotIn("only-this-request", cmd + res.get_data(as_text=True))
            self.assertEqual(
                self.run.call_args.kwargs["sudo_password"], "only-this-request"
            )
            args = json.loads(shlex.split(cmd)[-1])
            self.assertEqual(args["kind"], kind)
            self.assertEqual(args["address"], IP if kind == "native" else "127.0.0.1")
            self.assertEqual(self.post(token, "install", **options).status_code, 400)

    def test_only_whitelisted_edits_and_explicit_restart(self):
        token = self.review(NATIVE)
        opts = dict(kind="native", confirm=True, revision="c" * 64)
        for changes in (
            {"cluster_name": "bad"},
            {"concurrent_reads": True},
            {"concurrent_reads": "5\nfoo: x"},
            {"write_request_timeout": -1},
            {},
        ):
            self.assertEqual(
                self.post(token, "save", changes=changes, **opts).status_code, 400
            )
        self.run.assert_not_called()
        self.run.return_value = '{"target":"cassandra.service","backup":"config.bak"}'
        response = self.post(token, "save", changes={"concurrent_reads": 20}, **opts)
        self.assertEqual(response.status_code, 200)
        self.run.assert_called_once()
        token = response.get_json()["row"]["node_token"]
        self.assertEqual(self.post(token, "restart", kind="native").status_code, 400)
        self.assertEqual(
            self.post(token, "restart", kind="native", confirm=True).status_code, 200
        )

    def test_docker_replacement_rejected(self):
        token = self.review(DOCKER)
        self.check.return_value = DOCKER.replace(ID, "b" * 64)
        self.assertEqual(
            self.post(token, "restart", kind="docker", confirm=True).status_code, 400
        )
        self.run.assert_not_called()


class AgentTests(unittest.TestCase):
    def test_native_backup_and_stale_edits(self):
        raw = b"# original\nconcurrent_reads: 32  # note\nread_request_timeout: 5s\nother: value\n"
        with (
            tempfile.TemporaryDirectory() as work,
            patch.object(agent, "CONFIG", Path(work) / "cassandra.yaml"),
        ):
            agent.CONFIG.write_bytes(raw)
            view = agent.settings("", "native", dict(action="settings"))
            self.assertEqual(
                view["values"], dict(concurrent_reads=32, read_request_timeout=5000)
            )
            changes = dict(
                action="save",
                changes={"concurrent_reads": 48},
                revision=view["revision"],
            )
            result = agent.settings("", "native", changes)
            self.assertEqual(Path(result["backup"]).read_bytes(), raw)
            self.assertEqual(agent.CONFIG.read_bytes(), raw.replace(b"32", b"48"))
            with self.assertRaises(agent.Refused):
                agent.settings("", "native", changes)

    def test_unrecognized_yaml_and_duplicates_fail_closed(self):
        for raw in (
            b"concurrent_reads: 3\nconcurrent_reads: 4",
            b"# concurrent_reads: 4",
            b"concurrent_reads: *alias",
        ):
            with self.assertRaises(agent.Refused):
                agent.edit(raw, {"concurrent_reads": 10})

    def test_docker_paths_and_conflicts(self):
        with patch.object(
            agent, "docker", side_effect=[b"dbmetron-cassandra-data\n"]
        ) as docker:
            with (
                patch.object(Path, "exists", return_value=True),
                self.assertRaises(agent.Refused),
            ):
                agent.install_docker("127.0.0.1", False)
            docker.assert_called_once()
        with (
            patch.object(
                agent, "docker", side_effect=[b"", b"ok", ID.encode()]
            ) as docker,
            patch.object(Path, "exists", return_value=True),
            patch.object(agent.os, "geteuid", return_value=1000),
        ):
            agent.install_docker(IP, False)
            args = docker.call_args.args
            self.assertIn(IP + ":9042:9042", args)
            self.assertIn("dbmetron-cassandra-conf:/etc/cassandra", args)
            self.assertEqual(args[-1], "docker.io/library/cassandra:" + agent.VERSION)

    def test_restart_exact_container_and_readiness(self):
        with (
            patch.object(agent, "target", return_value=(ID, "dbmetron-cassandra")),
            patch.object(agent, "docker", side_effect=[b"ok", b"running\n"]) as docker,
            patch.dict(agent.os.environ),
        ):
            result = agent.main(dict(kind="docker", action="restart", container_id=ID))
            self.assertTrue(result["ready"])
            self.assertEqual(
                docker.call_args_list[0].args, ("restart", "--time", "120", ID)
            )
            self.assertEqual(
                docker.call_args.args, ("exec", ID, "nodetool", "statusbinary")
            )
