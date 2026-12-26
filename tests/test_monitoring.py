"""SSH monitoring plans, local-only JMX repairs and strict experiment gates."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from dbmetron import experiment, provision, research, validation
from dbmetron.adapters import cassandra_admin, node_agent
from dbmetron.api import create_app
from dbmetron.job import Job
from dbmetron.settings import LabError

ENV = b"""if [ "x$LOCAL_JMX" = "x" ]; then
    LOCAL_JMX=yes
fi
JMX_PORT="7299"
if [ "$LOCAL_JMX" = "yes" ]; then
  # JVM_OPTS="$JVM_OPTS -Dcassandra.jmx.local.port=$JMX_PORT"
  JVM_OPTS="$JVM_OPTS -Dcom.sun.management.jmxremote.authenticate=true"
else
  JVM_OPTS="$JVM_OPTS -Dcassandra.jmx.remote.port=$JMX_PORT"
fi
"""
NODE = dict(name="node1", ip="192.0.2.31", user="lab", host_id="one")
HOST = "kernel=Linux\ndistro=ubuntu\napt=yes\nsudo=yes\npython3=python3\nversion=Python 3.12\niproute2=ip\ncheck=complete\n"


class JmxRepair(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "cassandra-env.sh"
        self.path.write_bytes(ENV)
        config = self.path.with_name("cassandra.yaml")
        config.write_bytes(b"cluster_name: lab\n")
        override = patch.object(node_agent, "CONFIG", config)
        override.start()
        self.addCleanup(override.stop)

    def call(self, action="jmx_plan", **args):
        return node_agent.jmx_configuration(
            "", "cassandra.service", dict(action=action, **args)
        )

    def test_round_trip_and_review(self):
        plan = self.call()
        self.assertTrue(plan["change"])
        self.assertNotIn("JVM_OPTS", str(plan))
        self.assertEqual(self.path.read_bytes(), ENV)
        backup = self.call("jmx_apply", revision=plan["revision"])["backup"]
        self.assertEqual(Path(backup).stat().st_mode & 0o777, 0o600)
        self.assertEqual(Path(backup).read_bytes(), ENV)
        self.assertIn(b'JMX_PORT="7199"', self.path.read_bytes())
        self.assertIn(b"authenticate=true", self.path.read_bytes())
        now = self.call()
        self.assertFalse(now["change"])
        self.call("jmx_restore", revision=now["revision"], backup_id=now["backups"][0])
        self.assertEqual(self.path.read_bytes(), ENV)
        self.assertEqual(len(self.call()["backups"]), 2)

    def test_refuse_tampering_and_stale_review(self):
        plan = self.call()
        self.path.write_bytes(ENV + b"# manual change\n")
        with self.assertRaises(node_agent.Refused):
            self.call("jmx_apply", revision=plan["revision"])
        plan = self.call()
        backup = self.call("jmx_apply", revision=plan["revision"])["backup"]
        Path(backup).write_bytes(ENV + b"echo changed\n")
        now = self.call()
        with self.assertRaises(node_agent.Refused):
            self.call(
                "jmx_restore", revision=now["revision"], backup_id=now["backups"][0]
            )

    def test_reject_ambiguous_remote_or_yaml_policy(self):
        for raw in (
            ENV.replace(b"LOCAL_JMX=yes", b"LOCAL_JMX=no"),
            ENV + b"JMX_PORT=5000\n",
            ENV + b"export LOCAL_JMX=no\n",
            ENV + b"JVM_OPTS=-Dcassandra.jmx.remote.port=42\n",
        ):
            self.path.write_bytes(raw)
            self.assertTrue(self.call()["blocked"])
            self.assertEqual(self.path.read_bytes(), raw)
        self.path.write_bytes(ENV)
        node_agent.CONFIG.write_bytes(b"jmx_server_options:\n  enabled: true\n")
        self.assertTrue(self.call()["blocked"])

    def test_api_guards(self):
        args = dict(kind="native", revision="a" * 64)
        cassandra_admin.validate("jmx_plan", dict(kind="native"))
        cassandra_admin.validate("jmx_apply", dict(args, confirm=True))
        for action, params in [
            ("jmx_apply", args),
            ("jmx_apply", dict(args, confirm=True, document="x")),
            ("jmx_restore", dict(args, confirm=True, backup_id="../x")),
        ]:
            with self.assertRaises(LabError):
                cassandra_admin.validate(action, params)


class Verification(unittest.TestCase):
    def test_package_scope(self):
        with patch.object(provision, "sh") as sh:
            sh.return_value = HOST + "cassandra=active\ntools_checked=yes\njava=11.0\n"
            self.assertEqual(
                provision.inspect(NODE)["missing"],
                ["openjdk-17-jre-headless", "coreutils"],
            )
            sh.return_value = (
                HOST + "cassandra_docker=running\ntools_checked=yes\njava=11.0\n"
            )
            self.assertEqual(provision.inspect(NODE)["missing"], [])
            sh.return_value = (
                HOST
                + "cassandra=active\ntools_checked=yes\njava=21.0.2\ncoreutils=yes\n"
            )
            self.assertTrue(provision.inspect(NODE)["java_ok"])

    def test_idle_counters_are_valid_but_missing_measurements_are_not(self):
        row = dict(
            ssh=True,
            kind="native",
            python="3.12",
            java_ok=True,
            iproute2=True,
            coreutils=True,
            status="Verified",
        )
        counters = {k: 0 for keys in provision.GROUPS.values() for k in keys}
        jmx = dict(host_id="one", version="5.0.9")
        self.assertTrue(
            provision.evaluate(NODE, row.copy(), counters, jmx, jmx)["passed"]
        )
        self.assertFalse(
            provision.evaluate(NODE, row.copy(), counters, jmx, dict(host_id="other"))[
                "passed"
            ]
        )
        del counters["compacted_mib"]
        self.assertEqual(
            provision.evaluate(NODE, row.copy(), counters, jmx, jmx)["problems"],
            ["Compactions"],
        )

    def test_unavailable_listener(self):
        row = dict(ssh=True, kind="native", status="Verified")
        reply = provision.evaluate(
            NODE, row, {}, dict(issue="listener-unavailable"), {}
        )
        self.assertFalse(reply["passed"])
        self.assertIn("loopback", reply["detail"])

    def test_strict_request_validation(self):
        for t, flag in [(dict(action="none"), "false"), (dict(action="add"), True)]:
            with self.assertRaises(LabError):
                research.configure(t, dict(strict_research=flag))

    def test_early_failure_is_downloadable_and_preserves_dataset(self):
        with tempfile.TemporaryDirectory() as root:
            client = create_app(Path(root)).test_client()
            store = Mock(mode="ip", runs=Path(root) / "runs")
            store.runs.mkdir(exist_ok=True)
            store.config.return_value = dict(cluster=dict(ssh_user="lab"))
            store.db.key = "cassandra"
            store.db.container = ""
            store.db.label = "Cassandra"
            store.db.binding = "cassandra"
            store.state.return_value = dict(active=["node1", "node2"])
            store.node.side_effect = lambda n: dict(NODE, name=n, ssh_key="private-id")
            test = dict(
                gb=1,
                target=0,
                action="none",
                node="",
                strict_research=True,
                thread_mode="automatic",
                calibration={},
            )

            def verify(node, container, row):
                ok = node["name"] == "node1"
                return dict(
                    name=node["name"],
                    passed=ok,
                    problems=[] if ok else ["Disk"],
                    node_token="private-id",
                )

            job = Job()
            with (
                patch.object(provision, "inspect", return_value={}),
                patch.object(provision, "verify", side_effect=verify) as check,
                patch.object(experiment, "JOB", job),
                patch.object(validation, "JOB", job),
                patch.object(experiment, "autotune") as tune,
                patch.object(experiment.fresh, "reset") as reset,
                patch.object(experiment.ycsb, "load") as load,
            ):
                with self.assertRaisesRegex(LabError, "node2.*Disk"):
                    experiment.run_one(store, test)
                self.assertEqual(check.call_count, 2)
                reset.assert_not_called()
                tune.assert_not_called()
                load.assert_not_called()
                store.db.tune.assert_not_called()
            meta = client.get("/api/runs").json[0]
            self.assertFalse(meta["complete"])
            self.assertIn(validation.REPORT, meta["files"])
            with client.get(
                "/api/runs/" + meta["id"] + "/" + validation.REPORT
            ) as response:
                self.assertEqual(response.status_code, 200)
                self.assertFalse(response.json["passed"])
                self.assertNotIn(b"private-id", response.data)

    def test_no_ssh_and_partial_sample(self):
        with tempfile.TemporaryDirectory() as root:
            out = Path(root)
            meta = dict(
                id="trial",
                test={},
                measurement=dict(host_monitoring=False),
                result={},
                nodes=[NODE],
            )
            with patch.object(provision, "inspect") as inspect:
                report = validation.check(Mock(), [NODE], meta, out)
                inspect.assert_not_called()
            self.assertFalse(report["passed"])
            report["strict"] = True
            (out / "resources.csv").write_text("node,phase,cpu_pct\nnode1,load,0\n")
            with self.assertRaisesRegex(LabError, "storage_mib"):
                validation.coverage(out, meta, report, "load")
            self.assertFalse(
                json.loads((out / validation.REPORT).read_text())["passed"]
            )
