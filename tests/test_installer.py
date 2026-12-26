"""Offline installer regression tests. No package downloads or privileged operations."""

import hashlib
import http.client
import json
import os
import plistlib
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from dbmetron import __version__
from installer import core, desktop, server


class InstallerTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name) / "Test User"
        self.root.mkdir()
        self.base = self.root / "controller"
        self.current = self.base / "current"
        self.data = self.root / "existing results"
        self.data.mkdir()
        for context in (
            patch.dict(
                os.environ,
                {
                    "HOME": str(self.root),
                    "XDG_DATA_HOME": str(self.root / "xdg"),
                    "DBMETRON_DATA": str(self.data),
                    "YCSB_HOME": "",
                },
            ),
            patch.multiple(core, BASE=self.base, CURRENT=self.current),
            patch.object(desktop, "CURRENT", self.current),
        ):
            context.start()
            self.addCleanup(context.stop)

    def test_existing_source_results_and_config(self):
        source = self.root / "old"
        (source / "labdata").mkdir(parents=True)
        with (
            patch.object(core, "SOURCE", source),
            patch.object(core, "find_java", return_value=(None, "")),
            patch.dict(os.environ, {"DBMETRON_DATA": "", "LAB_DATA": ""}),
        ):
            self.assertEqual(core.detect()["data"], str(source / "labdata"))
        self.assertEqual(core.detect()["data"], str(self.data))

    def test_failed_upgrade_leaves_active_installation(self):
        old = self.base / "old"
        old.mkdir(parents=True)
        self.current.symlink_to(old)
        record = self.data / "run.json"
        record.write_text("original")
        with (
            patch.object(core, "detect", return_value={"ssh": None, "ycsb": None}),
            patch.object(core, "prepare", side_effect=RuntimeError("download failed")),
        ):
            with self.assertRaisesRegex(RuntimeError, "download failed"):
                core.install("ip", lambda *args: None)
        self.assertEqual(self.current.resolve(), old)
        self.assertEqual(record.read_text(), "original")
        self.assertEqual(list(self.base.glob(__version__ + "-*")), [])

    def test_verified_upgrade_switches_only_after_setup(self):
        def prepare(folder, cfg, log):
            self.assertFalse(self.current.exists())
            (folder / "install.json").write_text(json.dumps(cfg))

        with (
            patch.object(
                core, "detect", return_value={"ssh": "/usr/bin/ssh", "ycsb": None}
            ),
            patch.object(core, "prepare", side_effect=prepare),
            patch.object(desktop, "add_launcher"),
        ):
            core.install("managed", lambda *args: None)
        self.assertTrue(self.current.is_symlink())
        self.assertEqual(core.previous_install()["version"], __version__)
        self.assertEqual(core.previous_install()["profile"], "managed")

    def test_missing_ssh_blocks_only_profiles_that_need_it(self):
        with (
            patch.object(core, "detect", return_value={"ssh": None}),
            patch.object(core, "prepare") as prepare,
        ):
            for profile in ("managed", "monitor"):
                with self.assertRaisesRegex(RuntimeError, "OpenSSH"):
                    core.install(profile, lambda *args: None)
            prepare.assert_not_called()

    def test_bad_checksum_rejected_before_extraction(self):
        target = self.root / "jre"
        (self.root / "jre.tgz").write_bytes(b"damaged")
        with patch.object(core, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "Checksum"):
                core.unpack(
                    "https://example.invalid",
                    hashlib.sha256(b"expected").hexdigest(),
                    target,
                )
            self.assertEqual(run.call_count, 1)
        self.assertFalse(target.exists())

    def test_mac_and_ubuntu_java_archives(self):
        for mac, machine, arch, key in [
            (True, "arm64", "aarch64", "mac"),
            (True, "x86_64", "x64", "mac"),
            (False, "aarch64", "aarch64", "linux"),
            (False, "x86_64", "x64", "linux"),
        ]:
            with (
                self.subTest(key=key, arch=arch),
                patch.object(core, "MAC", mac),
                patch.object(core.platform, "machine", return_value=machine),
                patch.object(core, "unpack") as unpack,
                patch.object(core, "java_version", return_value="17.0.1"),
            ):
                java = core.install_java(self.root)
                url, digest, _ = unpack.call_args.args
                self.assertIn(f"_{arch}_{key}_", url)
                self.assertEqual(digest, core.JRE[key, arch])
                self.assertTrue(
                    java.endswith("/Contents/Home/bin/java" if mac else "/bin/java")
                )

    def test_native_launcher_layouts(self):
        with patch.object(desktop, "MAC", True):
            desktop.add_launcher()
        contents = self.root / "Applications/DBMetron.app/Contents"
        plist = plistlib.loads((contents / "Info.plist").read_bytes())
        self.assertTrue(
            os.access(contents / "MacOS" / plist["CFBundleExecutable"], os.X_OK)
        )
        self.assertEqual(plist["CFBundleVersion"], __version__)
        with patch.object(desktop, "MAC", False):
            desktop.add_launcher()
        entry = (self.root / "xdg/applications/dbmetron.desktop").read_text()
        self.assertIn(f'Exec="{self.current}/start.sh"', entry)


class LocalWizard(unittest.TestCase):
    def setUp(self):
        self.wizard = server.Wizard(0)
        self.addCleanup(self.wizard.server_close)
        self.worker = threading.Thread(target=self.wizard.serve_forever, args=(0.01,))
        self.worker.start()
        self.addCleanup(self.worker.join)
        self.addCleanup(self.wizard.shutdown)

    def post(self, path, body=None, **headers):
        values = {
            "Origin": self.wizard.origin,
            "X-Setup-Token": self.wizard.token,
            "Content-Type": "application/json",
        }
        values.update(headers)
        conn = http.client.HTTPConnection(*self.wizard.server_address, timeout=3)
        try:
            conn.request("POST", path, json.dumps({} if body is None else body), values)
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def test_reject_foreign_origin_invalid_host_token_and_type(self):
        self.assertEqual(self.wizard.server_address[0], "127.0.0.1")
        for key in ["Host", "Origin", "X-Setup-Token"]:
            self.assertEqual(self.post("/status", **{key: "untrusted"})[0], 403)
        self.assertEqual(self.post("/status", **{"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.post("/status")[1]["phase"], "idle")

    def test_reject_arbitrary_options_and_early_launch(self):
        for body in [
            {"profile": "shell"},
            {"profile": "ip", "command": "whoami"},
            [],
            {"profile": "x" * 513},
        ]:
            self.assertEqual(self.post("/install", body)[0], 400)
        self.assertEqual(self.post("/launch")[0], 400)

    def test_running_install_is_exclusive(self):
        self.wizard.state["phase"] = "running"
        for path in ("/scan", "/install", "/exit", "/launch"):
            self.assertEqual(self.post(path)[0], 400)
        self.assertEqual(self.post("/status")[0], 200)

    def test_failure_and_retry(self):
        with patch.object(
            server, "install", side_effect=RuntimeError("Network unavailable")
        ):
            self.wizard.worker("ip")
        self.assertEqual(self.post("/status")[1]["phase"], "failed")
        with patch.object(server, "install"):
            self.wizard.worker("ip")
        self.assertEqual(self.post("/status")[1]["phase"], "ready")

    def test_port_in_use_can_be_retried(self):
        self.wizard.state.update(phase="ready", profile="managed")
        with socket.create_server(("127.0.0.1", 0)) as busy:
            port = busy.getsockname()[1]
            with patch.object(server, "PORT", port):
                code, body = self.post("/launch")
                self.assertEqual(code, 400)
                self.assertIn("busy", body["error"])
        with patch.object(server, "PORT", port):
            code, body = self.post("/launch")
        self.addCleanup(self.wizard.listener.close)
        self.assertEqual(code, 200)
        self.assertEqual(body["url"], f"http://127.0.0.1:{port}/?profile=managed#setup")


if __name__ == "__main__":
    unittest.main()
