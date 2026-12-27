"""Node setup and inventory tests using simulated SSH and local fixtures only."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dbmetron import api, environment, inventory_probe, provision, remote
from dbmetron.adapters import ADAPTERS
from dbmetron.job import Job
from dbmetron.settings import LabError, Store

IP = "192.0.2.10"
OTHER = "192.0.2.11"
CONNECTION = dict(ips=[IP], ssh_user="lab", ssh_port=2202, ssh_key="id_lab")
CHECK = (
    "kernel=Linux\ndistro=ubuntu\nos=Ubuntu 24.04\napt=yes\nsudo=yes\ncheck=complete\n"
)
READY = CHECK + "python3=/usr/bin/python3\nversion=Python 3.12\niproute2=/usr/bin/ip\n"
MISSING = CHECK + "python3=/usr/bin/python3\nversion=Python 3.12\n"


class Provisioning(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        job = patch.object(api, "JOB", Job())
        self.job = job.start()
        self.addCleanup(job.stop)
        self.client = api.create_app(self.root).test_client()
        transport = patch.object(provision, "sh", return_value=MISSING)
        self.sh = transport.start()
        self.addCleanup(transport.stop)

    def post(self, action, connection=CONNECTION, **options):
        return self.client.post(
            "/api/provision/" + action + "?mode=ip",
            json=dict(connection=connection, **options),
        )

    def review(self, connection=CONNECTION):
        plan = self.post("check", connection).get_json()
        return dict(token=plan["token"], selected=[IP], confirm=True)

    def test_check_before_registration_is_read_only(self):
        data = self.post("check").get_json()
        self.assertEqual(data["rows"][0]["missing"], ["iproute2"])
        self.assertTrue(data["token"])
        self.assertEqual(self.sh.call_count, 1)
        self.assertEqual(self.sh.call_args.args[1], provision.CHECK)
        self.assertFalse(any(self.root.rglob("config.json")))
        self.assertNotIn("id_lab", json.dumps(data))

    def test_no_readiness_claim_for_unsupported_or_unreachable_hosts(self):
        for result in (
            MISSING.replace("ubuntu", "debian"),
            CHECK.replace("sudo=yes", ""),
            LabError("Host key verification failed"),
            OSError("bad connection"),
        ):
            with self.subTest(result=result):
                self.sh.side_effect = [result]
                data = self.post("check").get_json()
                self.assertIsNone(data["token"])
                self.assertFalse(data["rows"][0]["installable"])

    def test_reject_invalid_ssh_options_and_packages(self):
        for bad in (
            dict(ssh_key="../key"),
            dict(ssh_port=0),
            dict(ssh_port=65536),
            dict(ssh_user="-option"),
            dict(ips=["not an IP"]),
            dict(password="forbidden"),
            dict(ssh_key="id_a\nkey"),
        ):
            self.assertEqual(self.post("check", {**CONNECTION, **bad}).status_code, 400)
        self.assertEqual(self.post("install", packages=["anything"]).status_code, 400)
        self.sh.assert_not_called()

    def test_confirmation_expiry_scope_and_replay(self):
        opts = self.review()
        for change in (
            dict(token="bad"),
            dict(confirm=False),
            dict(selected=[OTHER]),
            dict(selected=[IP, IP]),
            dict(selected=[]),
        ):
            self.assertEqual(
                self.post("install", **{**opts, **change}).status_code, 400
            )
        self.assertEqual(
            self.post(
                "install", {**CONNECTION, "ssh_user": "admin"}, **opts
            ).status_code,
            400,
        )
        with patch.object(provision.time, "monotonic", return_value=10**14):
            self.assertEqual(self.post("install", **opts).status_code, 400)
        self.sh.assert_called_once()

    def test_only_selected_hosts_and_reviewed_packages(self):
        config = {**CONNECTION, "ips": [IP, OTHER]}
        opts = self.review(config)
        self.sh.reset_mock()
        self.sh.side_effect = [MISSING, "", "", READY]
        with patch.object(
            provision, "verify", side_effect=lambda n, c, r: dict(r, status="Verified")
        ) as verify:
            data = self.post("install", config, **opts).get_json()
        self.assertEqual(
            [r["status"] for r in data["rows"]], ["Verified", "Missing packages"]
        )
        self.assertIsNone(data["token"])
        verify.assert_called_once()
        self.assertEqual(
            [call.args[1] for call in self.sh.call_args_list],
            [
                provision.CHECK,
                provision.UPDATE,
                provision.INSTALL + "iproute2",
                provision.CHECK,
            ],
        )
        self.assertTrue(
            all(call.args[0]["ip"] == IP for call in self.sh.call_args_list)
        )
        self.assertEqual(self.post("install", config, **opts).status_code, 400)

    def test_packages_changed_after_review(self):
        opts = self.review()
        self.sh.return_value = CHECK
        result = self.post("install", **opts).get_json()
        self.assertIn("changed", result["rows"][0]["detail"])
        self.assertEqual(self.sh.call_count, 2)

    def test_sudo_denial_is_actionable_without_raw_output(self):
        opts = self.review()
        self.sh.side_effect = [
            MISSING,
            LabError("sudo: a password is required private-host-output"),
        ]
        row = self.post("install", **opts).get_json()["rows"][0]
        self.assertEqual(row["status"], "Install failed")
        self.assertIn("sudo", row["detail"])
        self.assertNotIn("private-host-output", str(row))

    def test_managed_setup_uses_saved_hosts_and_respects_busy_job(self):
        store = Store(ADAPTERS["cassandra"], self.root)
        store.save(
            dict(
                nodes=[
                    dict(
                        name="first", ip=IP, user="lab", ssh_key="id_db", ssh_port=2222
                    )
                ]
            )
        )
        result = self.client.post("/api/provision/check", json={})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(self.sh.call_args.args[0]["ssh_port"], "2222")
        self.assertEqual(
            self.client.post(
                "/api/provision/check", json={"connection": CONNECTION}
            ).status_code,
            400,
        )
        self.job.status = "running"
        self.assertEqual(self.post("check").status_code, 400)
        self.sh.assert_called_once()

    def test_verify_uses_two_samples_and_closes(self):
        self.sh.return_value = READY
        a = dict(at=5, nic="eth0", cpu=[0] * 8, rx=0, tx=0)
        b = dict(
            at=6,
            nic="eth0",
            cpu=[2, 0, 0, 8, 0, 0, 0, 0],
            rx=125000,
            tx=250000,
            used=512,
            total=1024,
        )
        with (
            patch.object(provision.metrics, "Stream") as stream,
            patch.object(provision.time, "sleep"),
        ):
            stream.return_value.sample.side_effect = [a, b]
            row = self.post("verify").get_json()["rows"][0]
            self.assertEqual(row["status"], "Verified")
            self.assertEqual(row["sample"]["tx_mbps"], 2)
            self.assertEqual(row["sample"]["cpu_pct"], 20)
            stream.return_value.close.assert_called_once()

    def test_ssh_uses_host_keys_and_batch_mode(self):
        args = remote.ssh_args(
            dict(user="lab", ip=IP, ssh_port=2202, ssh_key="id_lab"), "true"
        )
        self.assertEqual(args[args.index("-p") + 1], "2202")
        self.assertTrue(args[args.index("-i") + 1].endswith("/.ssh/id_lab"))
        self.assertIn("StrictHostKeyChecking=yes", args)
        self.assertIn("BatchMode=yes", args)
        self.assertIn("ForwardAgent=no", args)


class Inventory(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(ADAPTERS["cassandra"], Path(tmp.name))
        self.nodes = [
            dict(ip=ip, name=ip, user="sensitive", ssh_key="id_private")
            for ip in [IP, OTHER]
        ]
        self.meta = dict(
            id="demo",
            measurement=dict(host_monitoring=True),
            cluster=dict(version="5.0"),
        )
        self.out = self.store.runs / "demo"
        self.out.mkdir()

    def test_cql_only_explicitly_skips_ssh(self):
        self.meta["measurement"]["host_monitoring"] = False
        with patch.object(environment, "collect") as collect:
            environment.capture(self.store, self.nodes, self.meta, self.out)
        collect.assert_not_called()
        doc = json.loads((self.out / "environment.json").read_text())
        self.assertEqual([n["status"] for n in doc["nodes"]], ["ssh_disabled"] * 2)

    def test_partial_inventory_is_downloadable_and_redacted(self):
        def read(n, container):
            if n["ip"] == OTHER:
                raise OSError("private diagnostic")
            return dict(
                ram_total_bytes=1024,
                runtime=dict(version="5.0.3", image="cassandra:5.0"),
            )

        with patch.object(environment, "collect", side_effect=read):
            environment.capture(self.store, self.nodes, self.meta, self.out)
        (self.out / "run.json").write_text(json.dumps(self.meta))
        client = api.create_app(self.store.root).test_client()
        self.assertIn(
            "environment.json", client.get("/api/runs").get_json()[0]["files"]
        )
        with client.get("/api/runs/demo/environment.json") as response:
            self.assertEqual(response.status_code, 200)
            text = response.get_data(as_text=True)
            data = json.loads(text)
        for secret in ("sensitive", "id_private", "private diagnostic"):
            self.assertNotIn(secret, text)
        self.assertEqual(data["nodes"][0]["database"]["version"], "5.0.3")
        self.assertEqual(data["nodes"][1]["status"], "unavailable")
        self.assertEqual(data["run_id"], "demo")

    def test_storage_and_network(self):
        disks = [
            dict(type="disk", name=n, size=128, rota=r)
            for n, r in [
                ("nvme0n1", False),
                ("sda", True),
                ("sdb", False),
                ("vda", False),
            ]
        ]
        with patch.object(
            inventory_probe, "command", return_value=json.dumps({"blockdevices": disks})
        ):
            self.assertEqual(
                [d["type"] for d in inventory_probe.storage("")["devices"]],
                ["NVMe", "HDD", "SSD", "virtual"],
            )
        with (
            patch.object(
                inventory_probe,
                "command",
                return_value="3: eth2@if1 inet 192.0.2.10/24",
            ),
            patch.object(inventory_probe, "read", side_effect=["1500", "1000"]),
        ):
            self.assertEqual(
                inventory_probe.network(IP),
                dict(interface="eth2", mtu=1500, link_mbps=1000),
            )


class DiskSpace(unittest.TestCase):
    def report(self, script):
        text = subprocess.run(
            ["sh", "-c", script + provision.DISK],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        return dict(line.split("=", 1) for line in text.splitlines())

    def test_filesystem_is_counted_once_and_missing_data_uses_the_system_disk(self):
        # Two data directories share one filesystem. A third has its own.
        fake = r"""
native=active; docker_state=none
grep() { printf '/a\n/b\n/c d\n'; }
df() {
  echo Filesystem 1024-blocks Used Available Capacity Mounted on
  case "$3" in
    "/c d") echo /dev/y 500 1 400 1% /c ;;
    *) echo /dev/x 1000 1 300 1% / ;;
  esac
}
"""
        values = self.report(fake)
        self.assertEqual(values["disk_total_kib"], "1500")
        self.assertEqual(values["disk_free_kib"], "700")
        system = self.report("native=unknown\ndocker_state=none\n")
        self.assertEqual(system["disk_path"], "/")
        self.assertGreater(int(system["disk_total_kib"]), 0)

    def test_row_contains_total_and_free_bytes(self):
        text = READY + "disk_total_kib=1000\ndisk_free_kib=250\ndisk_path=/data \n"
        with patch.object(provision, "sh", return_value=text):
            row = provision.inspect(dict(ip="192.0.2.1", name="a", user="lab"))
        self.assertEqual(
            (row["disk_total_bytes"], row["disk_free_bytes"], row["disk_path"]),
            (1024000, 256000, "/data"),
        )
