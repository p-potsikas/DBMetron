"""Full YAML, heap management and restoration on temporary files."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dbmetron.adapters import cassandra_admin as admin
from dbmetron.adapters import node_agent as agent
from dbmetron.settings import LabError


class Configuration(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.yaml = Path(directory.name) / "cassandra.yaml"
        self.jvm = self.yaml.with_name(agent.JVM)
        self.yaml.write_text("cluster_name: lab\nconcurrent_reads: 32\n")
        self.jvm.write_text("# JVM\n-Xms1G\n-Xmx2G\n")
        active = patch.object(agent, "CONFIG", self.yaml)
        active.start()
        self.addCleanup(active.stop)
        self.view = self.read()
        self.params = dict(
            kind="native",
            confirm=True,
            revision=self.view["revision"],
            document="cluster_name: lab\nnested:\n  value: 3\n",
            heap=dict(initial=512, maximum=1024),
        )

    def read(self):
        return agent.configuration("", "service", dict(action="config"))

    def test_validate_yaml_without_echoing_content(self):
        admin.validate("apply", self.params)
        for document in (
            "cluster_name: lab\ncluster_name: secret",
            "cluster_name: [secret",
            "cluster_name: lab\nnative_transport_port: 70000",
            "[secret]",
            "cluster_name: !!python/object:secret {}",
        ):
            with self.assertRaises(LabError) as error:
                admin.validate("apply", dict(self.params, document=document))
            self.assertNotIn("secret", str(error.exception))

    def test_validate_heap_and_backup_name(self):
        for heap in (
            {"initial": 1, "maximum": 2},
            {"initial": 1024, "maximum": 512},
            {"maximum": True},
            {"initial": 1024, "maximum": "2G"},
        ):
            with self.assertRaises(LabError):
                admin.validate("apply", dict(self.params, heap=heap))
        with self.assertRaises(LabError):
            admin.validate(
                "restore",
                dict(
                    kind="native",
                    revision=self.view["revision"],
                    confirm=True,
                    backup_id="../invalid",
                ),
            )

    def test_restore_pair_and_preserve_unmanaged_jvm_options(self):
        agent.configuration("", "service", dict(self.params, action="apply"))
        new = self.read()
        self.assertEqual(len(new["backups"]), 1)
        self.assertEqual(new["document"], self.params["document"])
        self.assertEqual(new["heap"], self.params["heap"])
        with self.assertRaises(agent.Refused):
            agent.configuration("", "service", dict(self.params, action="apply"))
        agent.configuration(
            "",
            "service",
            dict(
                action="restore", backup_id=new["backups"][0], revision=new["revision"]
            ),
        )
        restored = self.read()
        self.assertEqual(restored["document"], self.view["document"])
        self.assertEqual(restored["heap"], self.view["heap"])
        self.assertIn("# JVM", self.jvm.read_text())
        self.assertEqual(len(restored["backups"]), 2)

    def test_rollback_if_heap_write_fails(self):
        original = agent.paired_write

        def fail(ident, path, *args):
            if path == self.jvm:
                raise OSError()
            original(ident, path, *args)

        with (
            patch.object(agent, "paired_write", side_effect=fail),
            self.assertRaises(agent.Refused),
        ):
            agent.configuration("", "service", dict(self.params, action="apply"))
        self.assertEqual(self.read()["revision"], self.view["revision"])

    def test_document_uses_stdin_only(self):
        with patch.object(
            admin, "sh", return_value='{"target":"node","backup":"file"}'
        ) as invoke:
            admin.execute(
                {},
                "ip",
                dict(python=True, kind="native"),
                "apply",
                dict(
                    self.params,
                    document="cluster_name: private-value",
                    sudo_password="only-this-request",
                ),
            )
        _, command = invoke.call_args.args
        self.assertNotIn("private-value", command)
        self.assertNotIn("only-this-request", command)
        self.assertIn("private-value", invoke.call_args.kwargs["payload"])
        self.assertNotIn("only-this-request", invoke.call_args.kwargs["payload"])
