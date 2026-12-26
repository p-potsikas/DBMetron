"""SSH authentication, setup consent and database detection without external hosts."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import paramiko

from dbmetron import access, api, provision, remote
from dbmetron.settings import LabError

IP = "192.0.2.10"
NODE = dict(ip=IP, name="first", user="lab")
LOGIN = dict(ip=IP, user="lab", password="test-only-secret")
MISSING = "kernel=Linux\ndistro=ubuntu\napt=yes\nsudo=yes\ncheck=complete\n"


class AccessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.client = api.create_app(self.root).test_client()
        self.transport = Mock()
        self.transport.get_remote_server_key.return_value.fingerprint = "SHA256:fixture"
        for target, value in (
            ("dbmetron.access.socket.create_connection", Mock()),
            ("dbmetron.access.paramiko.Transport", Mock(return_value=self.transport)),
            ("dbmetron.access.Path.home", Mock(return_value=self.root)),
            ("dbmetron.access.Sessions._schedule", Mock()),
        ):
            mock = patch(target, value)
            mock.start()
            self.addCleanup(mock.stop)

    def login(self, **changes):
        response = self.client.post("/api/ssh/login", json={**LOGIN, **changes})
        self.assertNotIn(LOGIN["password"], response.get_data(as_text=True))
        return response

    def test_confirm_host_before_remote_authentication(self):
        prompt = self.login()
        self.assertEqual(prompt.get_json(), dict(fingerprint="SHA256:fixture"))
        self.transport.auth_password.assert_not_called()
        self.transport.close.assert_called_once()
        self.assertEqual(self.login(fingerprint="other").status_code, 400)
        self.transport.auth_password.assert_not_called()
        response = self.login(fingerprint="SHA256:fixture")
        self.assertTrue(response.cache_control.no_store)
        self.transport.auth_password.assert_called_once_with(
            "lab", LOGIN["password"], fallback=False
        )
        self.assertIsNone(self.transport.auth_handler.password)
        self.assertFalse(any(self.root.rglob("*.json")))

    def test_known_host_change_cannot_be_approved(self):
        with (
            patch.object(
                paramiko.HostKeys, "lookup", return_value={"ssh-ed25519": Mock()}
            ),
            patch.object(paramiko.HostKeys, "check", return_value=False),
        ):
            self.assertEqual(self.login(fingerprint="SHA256:fixture").status_code, 400)
        self.transport.auth_password.assert_not_called()

    def test_one_login_attempt_and_no_remote_error_leak(self):
        self.transport.auth_password.side_effect = paramiko.AuthenticationException(
            LOGIN["password"]
        )
        self.assertEqual(self.login(fingerprint="SHA256:fixture").status_code, 400)
        self.transport.auth_password.assert_called_once()
        self.transport.close.assert_called_once()

    def test_invalid_options_and_origins(self):
        for bad in (
            dict(ip="localhost"),
            dict(user="-o"),
            dict(password="bad\nline"),
            dict(ssh_port=66000),
            dict(command="true"),
        ):
            self.assertEqual(self.login(**bad).status_code, 400)
        response = self.client.post(
            "/api/ssh/login", json=LOGIN, headers={"Origin": "http://other.invalid"}
        )
        self.assertEqual(response.status_code, 403)
        self.transport.start_client.assert_not_called()

    def test_session_bound_to_tab_node_and_plan(self):
        token = self.login(fingerprint="SHA256:fixture").get_json()["session"]
        headers = {"X-DBMetron-SSH": token}
        data = dict(connection=dict(ips=[IP], ssh_user="lab"))

        def read(node, cmd, **kwargs):
            self.assertIs(access.client(node), self.transport)
            for change in (
                dict(ip="192.0.2.11"),
                dict(user="other"),
                dict(ssh_port="2202"),
                dict(ssh_key="id_lab"),
            ):
                self.assertIsNone(access.client({**node, **change}))
            return MISSING

        with patch.object(provision, "sh", side_effect=read):
            plan = self.client.post(
                "/api/provision/check?mode=ip", json=data, headers=headers
            ).get_json()
        self.assertIsNone(access.client(NODE))
        data.update(token=plan["token"], selected=[IP], confirm=True)
        self.assertEqual(
            self.client.post("/api/provision/install?mode=ip", json=data).status_code,
            400,
        )
        self.client.post("/api/ssh/logout", json={}, headers=headers)
        self.transport.close.assert_called_once()
        self.assertEqual(
            self.client.post(
                "/api/provision/install?mode=ip", json=data, headers=headers
            ).status_code,
            400,
        )

    def test_idle_expiry_preserves_running_jobs(self):
        busy = Mock(return_value=True)
        sessions = access.Sessions(busy)
        with patch.object(access.time, "monotonic", return_value=1):
            key = sessions.login(None, dict(LOGIN, fingerprint="SHA256:fixture"))[
                "session"
            ]
        with patch.object(access.time, "monotonic", return_value=access.IDLE + 2):
            sessions._expire(key)
            self.transport.close.assert_not_called()
            busy.return_value = False
            sessions._expire(key)
        self.transport.close.assert_called_once()
        with self.assertRaises(LabError):
            sessions.resolve(key)

    def test_sudo_uses_stdin_only_after_prompt(self):
        for prompt in (False, True):
            channel = Mock()
            channel.recv_ready.return_value = False
            channel.recv_stderr_ready.side_effect = [True, True, False]
            channel.recv_stderr.side_effect = [
                remote.PROMPT[:5],
                remote.PROMPT[5:] if prompt else b"other",
            ]
            channel.recv_exit_status.return_value = 0
            with patch.object(access, "channel", return_value=channel) as start:
                remote.sh(NODE, provision.UPDATE, sudo_password=LOGIN["password"])
            self.assertNotIn(LOGIN["password"], start.call_args.args[1])
            if prompt:
                channel.sendall.assert_called_once_with(
                    (LOGIN["password"] + "\n").encode()
                )
            else:
                channel.sendall.assert_not_called()
            channel.close.assert_called_once()

    def test_sudo_only_for_reviewed_hosts_with_confirmation(self):
        data = dict(connection=dict(ips=[IP], ssh_user="lab"))
        with patch.object(provision, "sh", return_value=MISSING) as run:
            check = self.client.post(
                "/api/provision/check?mode=ip", json=data
            ).get_json()
            data.update(token=check["token"], selected=[IP], confirm=True)
            for fields in (
                dict(sudo_passwords={"192.0.2.12": "secret"}),
                dict(sudo_passwords={IP: "\n"}),
                dict(confirm=False, sudo_passwords={IP: "secret"}),
            ):
                result = self.client.post(
                    "/api/provision/install?mode=ip", json={**data, **fields}
                )
                self.assertEqual(result.status_code, 400)
            run.assert_called_once()
            run.side_effect = [MISSING, LabError("sudo denied secret")]
            result = self.client.post(
                "/api/provision/install?mode=ip",
                json={**data, "sudo_passwords": {IP: "secret"}},
            )
            self.assertNotIn("secret", result.get_data(as_text=True))
            self.assertEqual(result.get_json()["rows"][0]["status"], "Install failed")
            self.assertEqual(run.call_args.args[1], provision.UPDATE)
            self.assertEqual(run.call_args.kwargs["sudo_password"], "secret")

    def test_cassandra_evidence_is_independent_of_monitoring_tools(self):
        subprocess.run(["sh", "-n", "-c", provision.CHECK], check=True)
        for value, expected in (
            ("cassandra=active", "Running"),
            ("cassandra=inactive", "Installed · service inactive"),
            ("cassandra_docker=running", "Running in Docker"),
            ("cassandra_docker=unavailable", "Unknown · Docker inaccessible"),
            ("", "Not detected"),
        ):
            with patch.object(provision, "sh", return_value=MISSING + value):
                row = provision.inspect(NODE)
                self.assertEqual(row["database"], expected)
                self.assertEqual(row["missing"], ["python3", "iproute2"])
                self.assertTrue(row["installable"])
        self.assertNotIn("cassandra", provision.command("other"))
