"""Elapsed time is independent of phase weights and the calibration budget."""

import unittest
from unittest.mock import patch

from dbmetron.job import Job
from dbmetron.timing import RunTimer, load_rate, sweep_seconds


class TimingTests(unittest.TestCase):
    def setUp(self):
        self.test = dict(gb=1, warmup=20, before=60, action="none", after=300)
        self.job = Job()
        self.job.status = "running"
        self.job.timer = self.clock = RunTimer(self.test)
        self.clock.started = self.clock.step_start = 100
        self.calibration = dict(
            options=dict(
                threads=[1, 2], repeats=5, records=100000, seconds=15, mode="fast"
            ),
            status="running",
            elapsed_s=10,
            stops={},
            trials=[
                dict(
                    phase="load",
                    threads=1,
                    ops=10000,
                    ok=True,
                    elapsed_s=10,
                    insertcount=100000,
                )
            ],
        )

    def read(self, now):
        with patch("dbmetron.timing.monotonic", return_value=now):
            return self.clock.snapshot(self.job)

    def test_manual_load_waits_for_reports_and_uses_average(self):
        self.job.phase = "load"
        self.assertIsNone(self.read(102)["remaining_s"])
        self.job.progress = dict(current=100000, rate=4000, percent=90)
        self.clock.reported_at = 110
        self.assertEqual(self.read(112)["remaining_s"], 88 + 5 + 20 + 60)
        self.assertIsNone(self.read(121)["remaining_s"])
        self.assertEqual(self.read(121)["elapsed_s"], 21)

    def test_sweep_budget_does_not_limit_experiment(self):
        self.job.phase = "tune_load"
        self.job.calibration = self.calibration
        self.job.calibration_deadline = 160
        self.assertEqual(self.read(120)["remaining_s"], 40 + 100 + 85)
        self.calibration.update(status="timed_out", selection={"load": {"ops": 20000}})
        self.assertEqual(self.read(161)["remaining_s"], 50 + 85)

    def test_skip_counts_and_research_fill(self):
        c = self.calibration
        speed = load_rate(c)
        self.assertEqual(sweep_seconds(c, 600, speed, 2), 9 * 10 + 10 * 15 - 2)
        c["stops"]["load"] = {"skipped": [2]}
        self.assertEqual(sweep_seconds(c, 600, speed, 0), 150)
        c["options"].update(mode="research", records=1000000)
        self.assertEqual(sweep_seconds(c, 600, speed, 0), 90 + 150)
        c["trials"].append(
            dict(phase="fill", ok=True, insertcount=900000, elapsed_s=90)
        )
        self.assertEqual(sweep_seconds(c, 600, speed, 0), 150)

    def test_timed_windows_and_unknown_stages(self):
        self.test["action"] = "add"
        self.job.progress = dict(unit="seconds", current=5)
        for phase, estimate in (
            ("warmup", 373),
            ("before", 353),
            ("after", 293),
            ("transition", None),
            ("cold", None),
            ("settle", None),
        ):
            with self.subTest(phase=phase):
                self.job.phase = phase
                self.assertEqual(self.read(107)["remaining_s"], estimate)

    def test_finished_clock_freezes_even_if_request_arrives_later(self):
        with patch("dbmetron.timing.monotonic", return_value=135.2):
            self.clock.stop()
        self.job.status = "done"
        self.assertEqual(self.read(150), dict(elapsed_s=35.2, remaining_s=0, note=""))
        self.clock.stop()
        self.job.status = "cancelled"
        self.assertIsNone(self.read(160)["remaining_s"])
        self.assertEqual(self.read(160)["elapsed_s"], 35.2)

    def test_standalone_and_recording(self):
        self.clock.test = None
        self.job.calibration = self.calibration
        self.job.calibration_deadline = 160
        self.assertEqual(self.read(107)["remaining_s"], 53)
        self.job.calibration = None
        self.clock.record_until = 220
        self.assertEqual(self.read(119)["remaining_s"], 101)

    def test_job_lifecycle(self):
        job = Job()

        def run():
            job.timer = RunTimer(self.test)
            job.step("Load", 0, 75, 1000, "records")
            job.advance(50, 5)

        job.start("cassandra", "Experiment", run)
        job.thread.join(3)
        self.assertEqual(job.timer.snapshot(job)["remaining_s"], 0)
        job.start("cassandra", "Other job", lambda: None)
        job.thread.join(3)
        self.assertIsNone(job.timer)
