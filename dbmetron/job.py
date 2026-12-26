"""Single writer for local and remote state."""

import threading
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
        self.hosts, self.errors, self.trends = {}, {}, {}
        self.kind = ""
        self.calibration = None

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

            self.hosts, self.errors, self.trends = {}, {}, {}
            self.kind = ""
            self.calibration = None

            def run():
                try:
                    fn(*args)
                    self.say("Completed.")
                    self.status = "done"
                except Cancelled:
                    self.say(
                        "Cancelled. Check cluster status. Operations already started on the nodes may still be running."
                    )
                    self.status = "cancelled"
                except Exception as e:
                    self.say(f"ERROR • {e}")
                    self.status = "error"

            self.thread = threading.Thread(target=inherit(run), daemon=True)
            self.thread.start()


JOB = Job()
