"""Offline checks for node registration, standalone captures and managed joins."""

import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dbmetron import api, metrics, recording
from dbmetron.adapters import ADAPTERS, IP_ADAPTERS
from dbmetron.adapters.cassandra import Cassandra
from dbmetron.adapters.cassandra_ip import ExistingCassandra
from dbmetron.job import Job
from dbmetron.settings import LabError, Store

HOSTS = [{"name": "n1", "ip": "192.0.2.1"}, {"name": "n2", "ip": "192.0.2.2"}]
IPS = [n["ip"] for n in HOSTS]


class Probe:
    """Different CPU loads and interface rates on two simulated hosts."""

    def __init__(self, node, container):
        self.x = IPS.index(node["ip"]) + 1
        self.t = 0

    def sample(self):
        self.t += 1
        return dict(
            at=self.t,
            cpu=[self.x * self.t, 0, 0, (10 - self.x) * self.t, 0, 0, 0, 0],
            used=1024 * self.x,
            total=4096,
            nic="eth0",
            rx=125000 * self.x * self.t,
            tx=250000 * self.x * self.t,
        )

    def close(self):
        pass


class HostTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        inventory = patch("dbmetron.environment.collect", return_value={})
        inventory.start()
        self.addCleanup(inventory.stop)
        self.job = Job()
        for module in (api, recording, metrics):
            replace = patch.object(module, "JOB", self.job)
            replace.start()
            self.addCleanup(replace.stop)
        self.client = api.create_app(self.root).test_client()
        self.db = ADAPTERS["cassandra"]
        self.store = Store(self.db, self.root)
        self.store.save({"nodes": HOSTS})
        self.store.update(active=["n1"])

    def test_adapter_catalog_includes_mode_specific_fields(self):
        class Another(ExistingCassandra):
            key = "fixture"
            label = "Fixture database"
            protocol = "Test protocol"
            default_port = 1234
            legacy_layout = False
            test_fields = {}
            identity_fields = {"version": "Release"}

        with patch.dict(IP_ADAPTERS, fixture=Another()):
            data = (
                api.create_app(self.root).test_client().get("/api/engines").get_json()
            )
        self.assertEqual(data["databases"]["fixture"]["modes"], ["ip"])
        self.assertNotIn("fixture", data["engines"])
        self.assertEqual(
            data["ip_engines"]["fixture"]["identity_fields"], {"version": "Release"}
        )
        self.assertEqual(data["ip_engines"]["fixture"]["specific"], [])
        self.assertTrue(data["engines"]["cassandra"]["supports_join"])
        self.assertIn("cl", data["ip_engines"]["cassandra"]["specific"])

    def test_per_host_ssh_and_stale_profile(self):
        identify = [
            dict(host_id=ip, cluster_name="lab", version="5.0", datacenter="dc1")
            for ip in IPS
        ]
        with (
            patch.object(IP_ADAPTERS["cassandra"], "identify", return_value=identify),
            patch.object(metrics, "Stream", Probe),
        ):

            def connect(**data):
                return self.client.post(
                    "/api/connect?mode=ip", json=dict(ips=IPS, **data)
                )

            plain = connect().get_json()
            denied = self.client.post(
                "/api/record?mode=ip",
                json={"profile": plain["profile"], "duration": 30},
            )
            self.assertIn("SSH", denied.get_json()["error"])
            for users in ({"192.0.2.3": "lab"}, {IPS[0]: "-bad"}, ["lab"]):
                self.assertEqual(
                    connect(ssh_user="lab", ssh_users=users).status_code, 400
                )
            saved = connect(ssh_user="lab", ssh_users={IPS[1]: "guest"}).get_json()
            self.assertEqual([n["user"] for n in saved["nodes"]], ["lab", "guest"])
            denied = self.client.post(
                "/api/record?mode=ip",
                json={"profile": plain["profile"], "duration": 30},
            )
            self.assertIn("changed", denied.get_json()["error"])

    def test_recording_csv_live_data_and_independent_summaries(self):
        with patch.object(metrics, "Stream", Probe):
            self.job.cancelled.set()
            recording.run(self.store, recording.participants(self.store), 30)
        live = self.client.get("/api/job").get_json()
        self.assertEqual(live["hosts"], {"n1": IPS[0], "n2": IPS[1]})
        self.assertEqual(live["latest"]["n1"]["cpu_pct"], 10)
        self.assertEqual(live["trends"]["n2"][0]["tx_mbps"], 4)
        run = self.client.get("/api/runs").get_json()[0]
        self.assertEqual(run["kind"], "recording")
        self.assertTrue(run["stopped_early"])
        self.assertEqual(
            set(run["files"]),
            {"resources.csv", "run.json", "environment.json", "errors.log"},
        )
        stats = run["result"]["resources"]["observe"]
        self.assertEqual(stats["n1"]["rx_mbps_mean"], 1)
        self.assertEqual(stats["n2"]["ram_pct_peak"], 50)
        with (self.store.runs / run["id"] / "resources.csv").open() as f:
            self.assertEqual({row["ip"] for row in csv.DictReader(f)}, set(IPS))

    def test_disconnected_node_does_not_hide_healthy_peer(self):
        class Partial(Probe):
            def sample(self):
                if self.x == 2:
                    raise OSError("SSH disconnected")
                return super().sample()

        with patch.object(metrics, "Stream", Partial):
            self.job.cancelled.set()
            recording.run(self.store, recording.participants(self.store), 30)
        live = self.client.get("/api/job").get_json()
        self.assertEqual(list(live["latest"]), ["n1"])
        self.assertEqual(live["errors"], {"n2": "SSH disconnected"})
        run = self.client.get("/api/runs").get_json()[0]
        self.assertEqual(run["result"]["monitor_warnings"], live["errors"])

    def test_recording_guardrails(self):
        for duration in (0, -1, 9, 86401, True):
            self.assertEqual(
                self.client.post(
                    "/api/record", json={"duration": duration}
                ).status_code,
                400,
            )
        self.job.status = "running"
        self.assertEqual(
            self.client.post("/api/record", json={"duration": 60}).status_code, 400
        )

    def test_join_requires_confirmation_and_unused_saved_host(self):
        body = dict(name="n2", ip=IPS[1], confirm_join=True)
        for override in (
            dict(confirm_join=False),
            dict(name="n1"),
            dict(name="n3"),
            dict(ip=IPS[0]),
        ):
            self.assertEqual(
                self.client.post(
                    "/api/cluster/join", json={**body, **override}
                ).status_code,
                400,
            )
        self.assertEqual(
            self.client.post("/api/cluster/join?mode=ip", json=body).status_code, 400
        )
        self.store.update(stopped=True)
        self.assertEqual(
            self.client.post("/api/cluster/join", json=body).status_code, 400
        )

    def test_no_membership_change_after_failed_join(self):
        with (
            patch.object(metrics, "Stream", Probe),
            patch.object(self.db, "check_join"),
            patch.object(self.db, "join", side_effect=LabError("not ready")),
        ):
            with self.assertRaisesRegex(LabError, "not ready"):
                recording.run(
                    self.store, recording.participants(self.store, target="n2")
                )
        self.assertEqual(self.store.state()["active"], ["n1"])
        self.assertFalse(self.client.get("/api/runs").get_json()[0]["complete"])

    def test_join_records_both_hosts_and_verifies_membership(self):
        with (
            patch.object(metrics, "Stream", Probe),
            patch.object(self.db, "check_join"),
            patch.object(self.db, "tune"),
            patch.object(self.db, "ready"),
            patch.object(
                self.db, "status", return_value="UN 192.0.2.1  1 GB\nUN 192.0.2.2  1 GB"
            ),
            patch("dbmetron.adapters.cassandra.sh") as sh,
        ):
            response = self.client.post(
                "/api/cluster/join", json=dict(name="n2", ip=IPS[1], confirm_join=True)
            )
            self.assertEqual(response.status_code, 200)
            self.job.thread.join(3)
            self.assertEqual(self.job.status, "done", self.job.log)
            commands = [c.args[1] for c in sh.call_args_list]
            self.assertTrue(any("docker run" in cmd for cmd in commands))
            self.assertFalse(
                any("docker rm" in cmd or "drain" in cmd for cmd in commands)
            )
        self.assertEqual(self.store.state()["active"], ["n1", "n2"])
        result = self.client.get("/api/runs").get_json()[0]["result"]
        self.assertEqual(set(result["resources"]["transition"]), {"n1", "n2"})

    def test_managed_join_refuses_existing_container(self):
        db = Cassandra()
        with (
            patch.object(db, "status", return_value="UN 192.0.2.1  1 GB"),
            patch(
                "dbmetron.adapters.cassandra.nodetool",
                return_value="Cluster Information:\n    Name: rebalance\n",
            ),
            patch("dbmetron.adapters.cassandra.sh", return_value="cassbench\n"),
            patch.object(db, "stage") as stage,
        ):
            with self.assertRaisesRegex(LabError, "already has"):
                db.check_join(HOSTS[:1], HOSTS[-1], {"name": "rebalance"})
            stage.assert_not_called()
