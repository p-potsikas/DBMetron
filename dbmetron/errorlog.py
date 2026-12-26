"""One readable file per run with every reported error. The raw logs stay unchanged."""

import re
import threading
import time
from datetime import datetime, timezone

NAME = "errors.log"
FAILED = re.compile(r"\[(?!Intended-)([\w-]+)-FAILED: Count=([1-9]\d*)")
WINDOW = re.compile(r"^\S+ \S+ (\d+) sec: ")
# Bound the file when a driver prints the same stack trace for every request.
LIMIT = 5000


class ErrorLog:
    """Entries are written immediately, so an interrupted run keeps what it reported."""

    def __init__(self, folder, run_id):
        self.path = folder / NAME
        self.lock = threading.Lock()
        self.started = time.monotonic()
        self.entries = 0
        self.closed = False
        self.last = None
        self.repeats = 0
        self.omitted = 0
        self.path.write_text(
            f"# DBMetron error log\n# Run: {run_id}\n"
            "# Columns: UTC time, seconds since the run started, phase, source, message\n",
            encoding="utf-8",
        )

    def _write(self, text):
        with self.path.open("a", encoding="utf-8") as file:
            file.write(text + "\n")

    def _repeated(self):
        if self.repeats:
            self._write(f"    Repeated {self.repeats} more times.")
        self.repeats = 0

    def add(self, source, message, phase=""):
        """Record one event on one line, or on indented lines for longer messages."""
        with self.lock:
            if self.closed:
                return
            self.entries += 1
            # Every client thread can report the same failure.
            if (source, message, phase) == self.last:
                self.repeats += 1
                return
            self._repeated()
            self.last = source, message, phase
            if self.entries > LIMIT:
                self.omitted += 1
                return
            now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
            text = "\n    ".join(str(message).strip().splitlines()) or "Unknown error"
            self._write(
                f"{now}Z  {time.monotonic() - self.started:.1f}s  {phase or '-'}  {source}  {text}"
            )

    def line(self, line, phase=""):
        """Pick the failures out of raw YCSB output."""
        if window := WINDOW.match(line):
            failed = FAILED.findall(line)
            if failed:
                self.add(
                    "YCSB",
                    f"Interval ending at {window[1]} s · "
                    + ", ".join(f"{count} failed {op}" for op, count in failed),
                    phase,
                )
        elif line.startswith("DBMETRON_DRIVER "):
            self.add("Driver", line.removeprefix("DBMETRON_DRIVER "), phase)
        elif re.match(
            r"(Error inserting|Exception in thread|Caused by:|[\w.$]+(Exception|Error)\b)",
            line,
        ):
            self.add("YCSB", line[:1000], phase)

    def close(self):
        """Finish the file and return the summary stored in run.json."""
        with self.lock:
            if not self.closed:
                self.closed = True
                self._repeated()
                if not self.entries:
                    self._write("No errors were reported.")
                elif self.omitted:
                    self._write(
                        f"# {self.omitted} more entries were omitted. See the raw logs."
                    )
            return dict(entries=self.entries)
