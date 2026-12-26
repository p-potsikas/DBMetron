"""Regression tests for English controls and application-generated messages."""

import tempfile
import unittest
from pathlib import Path

from dbmetron.api import create_app


class EnglishInterface(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.client = create_app(Path(directory.name)).test_client()

    def test_dashboard_navigation_and_accessibility(self):
        with self.client.get("/") as response:
            html = response.get_data(as_text=True)
        self.assertIn('<html lang="en">', html)
        self.assertIn('aria-label="Main navigation"', html)
        for label in ("Infrastructure", "Experiment", "Monitor", "Results"):
            self.assertIn(f"</span> {label}</a>", html)
        self.assertIn("Check and connect", html)
        self.assertIn("Manage with Docker", html)
        self.assertIn("Run experiment", html)

    def test_dynamic_fields_in_both_connection_modes(self):
        catalog = self.client.get("/api/engines").get_json()
        for mode in ("engines", "ip_engines"):
            fields = catalog[mode]["cassandra"]["test"]
            self.assertEqual(fields["gb"]["label"], "Dataset size (GB)")
            self.assertEqual(fields["workload"]["label"], "YCSB workload")
            self.assertEqual(fields["reload"]["label"], "Load a fresh dataset")
            self.assertEqual(fields["action"]["options"]["none"], "No change")
        managed = catalog["engines"]["cassandra"]
        self.assertEqual(managed["node"]["ip"]["label"], "IP address")
        self.assertEqual(managed["cluster"]["name"]["label"], "Cluster name")

    def test_validation_messages(self):
        cases = [
            ("connect", {"ips": "invalid"}, "Invalid node address"),
            ("connect", {"ips": ["192.0.2.1"] * 2}, "appears more than once"),
            ("cluster/start", {}, "Cluster management is disabled in IP mode"),
            ("plan", {}, "Connect to the nodes by IP in Infrastructure first"),
        ]
        for endpoint, body, expected in cases:
            with self.subTest(endpoint=endpoint, body=body):
                response = self.client.post(
                    f"/api/{endpoint}?engine=cassandra&mode=ip", json=body
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn(expected, response.get_json()["error"])
