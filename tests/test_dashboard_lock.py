"""The controller tells every dashboard what is running and refuses changes meanwhile."""

import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dbmetron import api
from dbmetron.job import Job
from dbmetron.timing import RunTimer


class DashboardLock(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.job = Job()
        patcher = patch.object(api, "JOB", self.job)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = api.create_app(Path(tmp.name)).test_client()

    def run_job(self):
        self.job.engine = "cassandra.ip"
        self.job.status = "running"
        self.job.timer = RunTimer(
            dict(
                workload="B",
                gb=10,
                target=0,
                warmup=60,
                before=300,
                after=0,
                action="none",
                threads=128,
                reset=dict(nodes=["192.0.2.1"], keyspaces=["dbmetron_x"]),
            )
        )

    def test_running_settings_are_reported_without_reset_details(self):
        self.assertIsNone(self.client.get("/api/job?mode=ip").json["test"])
        self.run_job()
        data = self.client.get("/api/job?mode=ip").json
        self.assertEqual(
            (data["test"]["workload"], data["test"]["gb"], data["test"]["threads"]),
            ("B", 10, 128),
        )
        self.assertNotIn("reset", data["test"])
        self.assertIsNone(self.client.get("/api/job?mode=managed").json["test"])

    def test_cancellation_is_visible_until_the_job_stops(self):
        self.run_job()
        self.assertFalse(self.client.get("/api/job?mode=ip").json["cancelling"])
        self.client.post("/api/cancel?mode=ip", json={})
        self.assertTrue(self.client.get("/api/job?mode=ip").json["cancelling"])
        self.job.status = "cancelled"
        self.assertFalse(self.client.get("/api/job?mode=ip").json["cancelling"])

    def test_every_experiment_setting_is_inside_the_lock(self):
        html = (Path(api.__file__).parent / "web" / "index.html").read_text()
        article = html[html.index('<article id="experiment"') :]
        article = article[: article.index("</article>")]
        start = article.index('<fieldset id="experimentLock"')
        locked = article[start : article.index("</fieldset>")]
        for tag in ("<input", "<select", "<button"):
            self.assertEqual(
                len(re.findall(tag, article)), len(re.findall(tag, locked)), tag
            )


if __name__ == "__main__":
    unittest.main()
