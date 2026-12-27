"""Single writer for local and remote state."""

import threading
import time
from datetime import datetime

from .access import inherit
from .settings import LabError


class Cancelled(Exception):
    pass


class Job:
    def __init__(self):
        self.lock = threading.RLock()
        self.cancelled = threading.Event()
        self.thread = None
        self.title, self.status, self.phase, self.engine = "", "idle", "", ""
        self.log, self.series, self.latest, self.run_id = [], [], {}, None
        self.hosts, self.errors, self.trends, self.jmx = {}, {}, {}, {}
        self.kind = ""
        self.calibration = None
        self.calibration_deadline = None
        self.progress = None
        self.output = []
        self.timer = None
        self.batch = None
        self.errorlog = None
        self.client = None  # Live CPU and network of this machine.
        self.ycsb_pid = None
        self.ycsb = {}  # Settings of each YCSB process, by stage.
        self.space = {}  # Disk space of each node since the start of the run.

    def step(self, title, start, end, total=None, unit=""):
        if self.timer:
            self.timer.step_start = time.monotonic()
        self.progress = dict(
            title=title,
            start=start,
            end=end,
            percent=start,
            current=0,
            total=total,
            unit=unit,
            rate=None,
        )
        self.stream("── " + title + " ──")

    def stream(self, line):
        self.output.append(line.rstrip()[:2048])
        del self.output[:-70]
        if self.errorlog:
            self.errorlog.line(line, self.phase)

    def problem(self, source, message, phase=None):
        """Add an entry to the error log of the current run."""
        if self.errorlog:
            self.errorlog.add(source, message, self.phase if phase is None else phase)

    def advance(self, current, rate=None):
        p = self.progress
        if not p or not p["total"]:
            return
        current = min(p["total"], max(p["current"], current))
        percent = p["start"] + (p["end"] - p["start"]) * current / p["total"]
        if self.timer:
            self.timer.reported_at = time.monotonic()
        self.progress = dict(p, current=current, percent=round(percent, 2), rate=rate)

    def busy(self):
        return self.status == "running"

    def say(self, msg):
        self.log.append(f"{datetime.now():%H:%M:%S}  {msg}")

    def checkpoint(self):
        if threading.current_thread() is self.thread and self.cancelled.is_set():
            raise Cancelled()

    def sleep(self, secs):
        if self.cancelled.wait(secs):
            self.checkpoint()

    def start(self, engine, title, fn, *args):
        with self.lock:
            if self.busy():
                raise LabError("A job is already running.")
            self.cancelled.clear()
            self.title, self.status, self.phase, self.engine = (
                title,
                "running",
                "",
                engine,
            )
            self.log, self.series, self.latest, self.run_id = [], [], {}, None

            self.hosts, self.errors, self.trends, self.jmx = {}, {}, {}, {}
            self.kind = ""
            self.calibration = None
            self.calibration_deadline = None
            self.progress = None
            self.output = []
            self.timer = None
            self.batch = None
            self.errorlog = None
            self.client = None
            self.ycsb_pid = None
            self.ycsb = {}
            self.space = {}

            def run():
                status = "error"
                try:
                    fn(*args)
                    if self.progress:
                        self.progress = dict(
                            self.progress,
                            percent=100,
                            title="Completed",
                            total=None,
                            rate=None,
                        )
                    self.say("Completed.")
                    status = "done"
                except Cancelled:
                    self.say(
                        "Cancelled. Check cluster status. Operations already started on the nodes may still be running."
                    )
                    status = "cancelled"
                except Exception as e:
                    self.say(f"ERROR • {e}")
                finally:
                    with self.lock:
                        if self.timer:
                            self.timer.stop()
                        self.status = status

            self.thread = threading.Thread(target=inherit(run), daemon=True)
            self.thread.start()


JOB = Job()
