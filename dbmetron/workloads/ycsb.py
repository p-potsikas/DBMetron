"""YCSB 0.17 status lines, lifecycle and the shared workload definition."""

import os
import queue
import re
import shutil
import signal
import statistics
import subprocess
import threading
import time
from contextlib import contextmanager

from ..job import JOB
from ..settings import INTERVAL, YCSB, LabError
from .mix import OPERATIONS, PRESETS

STATUS = re.compile(r"^\S+ \S+ (\d+) sec: (\d+) operations; ([\d.,]+) current ops/sec")
HIST = re.compile(r"\[([\w-]+): Count=(\d+), ([^\]]+)\]")
QUANTILES = {"Avg": "avg", "90": "p90", "99": "p99", "99.9": "p999", "99.99": "p9999"}
COLUMNS = [
    "run_id",
    "engine",
    "sec",
    "elapsed_s",
    "phase",
    "boundary",
    "ops",
    "errors",
    "operations",
    "interval_s",
] + [f"{kind}_{q}_ms" for kind in OPERATIONS for q in QUANTILES.values()]


def parse_status(line, intended, *, allow_zero=False):
    match = STATUS.match(line)
    if not match or (not allow_zero and not int(match[1])):
        return None
    row = dict(sec=int(match[1]), ops=float(match[3].replace(",", "")), errors=0)
    for name, count, values in HIST.findall(line):
        if name.endswith("-FAILED") and not name.startswith("Intended-"):
            row["errors"] += int(count)
        if name.startswith("Intended-") != intended or int(count) == 0:
            continue
        kind = (
            name.removeprefix("Intended-")
            .lower()
            .replace("read-modify-write", "readmodifywrite")
        )
        if kind not in OPERATIONS:
            continue
        for field in values.split(", "):
            key, _, value = field.partition("=")
            if key in QUANTILES:
                row[f"{kind}_{QUANTILES[key]}_ms"] = round(float(value) / 1000, 6)
    return row


def summarize(rows):
    result = {}
    for phase in ("before", "transition", "after"):
        group = [r for r in rows if r["phase"] == phase]
        if not group:
            continue
        summary = dict(
            intervals=len(group),
            boundary_intervals=sum(r["boundary"] for r in group),
            ops_mean=round(statistics.mean(r["ops"] for r in group), 2),
            ops_min=min(r["ops"] for r in group),
            errors=sum(r["errors"] for r in group),
        )
        if all("operations" in r and "interval_s" in r for r in group):
            summary["operations"] = sum(r["operations"] for r in group)
            summary["duration_s"] = round(sum(r["interval_s"] for r in group), 6)
        for kind in OPERATIONS:
            v = [r[f"{kind}_p99_ms"] for r in group if f"{kind}_p99_ms" in r]
            if v:
                summary[f"{kind}_p99_median_ms"] = round(statistics.median(v), 4)
                summary[f"{kind}_p99_worst_ms"] = max(v)
        result[phase] = summary
    return result


def props(db, nodes, t, load=False):
    shared = {
        "recordcount": t["gb"] * 1_000_000,
        # CoreWorkload initializes the key generator even for the load command.
        "operationcount": 0 if load else 2_000_000_000,
        "fieldcount": 10,
        "fieldlength": 100,
        "status.interval": INTERVAL,
        "measurementtype": "hdrhistogram",
        "measurement.interval": "both" if t["target"] and not load else "op",
        "readallfields": "true",
        "requestdistribution": t["distribution"],
    }
    if not load:
        mix = t.get("mix") or PRESETS[t["workload"]]
        for op in OPERATIONS:
            shared[op + "proportion"] = round(mix[op] / 100, 4)
        if mix["scan"]:
            shared.update(
                maxscanlength=t.get("maxscanlength", 100),
                scanlengthdistribution="uniform",
            )
    extra = db.properties(nodes, t)
    if set(shared) & set(extra):
        raise LabError("The binding overrides a shared YCSB setting.")
    return {**shared, **extra}


def home(db):
    """Allow independent dependency trees per binding, with the original layout as fallback."""
    scoped = YCSB / db.key
    return scoped if (scoped / "lib").is_dir() else YCSB


def preflight(db):
    import zipfile

    if not shutil.which("java") or not (home(db) / "workloads" / "workloadb").is_file():
        raise LabError("Java or YCSB is missing. Run ./install.sh")
    wanted = db.binding.replace(".", "/") + ".class"
    for jar in (home(db) / "lib").glob("*.jar"):
        with zipfile.ZipFile(jar) as archive:
            if wanted in archive.namelist():
                return
    raise LabError(f"YCSB binding {db.binding} was not found. Check YCSB_HOME.")


def spawn(db, nodes, t, load=False, *, calibration=None):
    threads = t["load_threads"] if load else t["threads"]
    args = [
        shutil.which("java"),
        "-Duser.language=en",
        "-Duser.country=US",
        "-Xmx4g",
        "-cp",
        str(home(db) / "lib" / "*"),
        "site.ycsb.Client",
        "-load" if load else "-t",
        "-db",
        db.binding,
        "-p",
        "workload=site.ycsb.workloads.CoreWorkload",
        "-threads",
        str(threads),
        "-s",
    ]
    if t["target"] and not load:
        args.extend(["-target", str(t["target"])])
    properties = props(db, nodes, t, load)
    if (
        not load
        and not calibration
        and t.get("execution_mode") in ("operations", "hybrid")
    ):
        properties["operationcount"] = t["operation_count"]
        if t["execution_mode"] == "hybrid":
            properties["maxexecutiontime"] = t["before"]
    if calibration:
        properties.update(
            recordcount=calibration["records"], table=calibration["table"]
        )
        if load and "insertcount" in calibration:
            properties.update(
                insertstart=calibration["insertstart"],
                insertcount=calibration["insertcount"],
            )
        if not load:
            properties["maxexecutiontime"] = calibration["seconds"]
    for key, value in properties.items():
        args.extend(["-p", f"{key}={value}"])
    return subprocess.Popen(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        bufsize=1,
        start_new_session=True,
    )


def kill(p):
    if p.poll() is None:
        try:
            os.killpg(p.pid, signal.SIGTERM)
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        p.wait()


@contextmanager
def lines(p, timeout=None, *, deadline=None):
    """Stream process output without blocking cancellation on a silent JVM."""
    messages = queue.SimpleQueue()

    def read():
        try:
            for line in p.stdout:
                messages.put(line)
        finally:
            messages.put(None)

    th = threading.Thread(target=read, daemon=True)
    th.start()
    if timeout is not None:
        deadline = time.monotonic() + timeout

    def receive():
        while True:
            JOB.checkpoint()
            remaining = 0.4 if deadline is None else deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            try:
                line = messages.get(timeout=min(remaining, 0.4))
            except queue.Empty:
                continue
            if line is None:
                while p.poll() is None:
                    JOB.checkpoint()
                    if deadline is not None and time.monotonic() >= deadline:
                        raise TimeoutError
                    time.sleep(0.05)
                return
            report(line)
            yield line

    try:
        yield receive()
    finally:
        kill(p)
        th.join()
        p.stdout.close()


def report(line):
    JOB.stream(line)
    match = STATUS.match(line)
    if match and JOB.progress:
        unit = JOB.progress["unit"]
        if unit in ("records", "operations"):
            JOB.advance(int(match[2]), float(match[3].replace(",", "")))
            p = JOB.progress
            if p.get("time_limit"):
                seconds = min(p["time_limit"], int(match[1]))
                timed = p["start"] + (p["end"] - p["start"]) * seconds / p["time_limit"]
                JOB.progress = dict(
                    p, seconds=seconds, percent=max(p["percent"], round(timed, 2))
                )
        elif unit == "seconds":
            JOB.advance(int(match[1]), float(match[3].replace(",", "")))


def load(db, nodes, t, path):
    JOB.say(f"Loading {t['gb']} GB with {t['load_threads']} threads")
    p = spawn(db, nodes, t, True)
    start = time.monotonic()
    tail = []
    errors = 0
    inserted = 0
    last = 0
    with lines(p) as stream:
        with path.open("w", encoding="utf-8") as log:
            for line in stream:
                log.write(line)
                log.flush()
                tail = (tail + [line.strip()])[-16:]
                if m := re.search(
                    r"\[INSERT-FAILED: Count=(\d+)|^\[INSERT-FAILED\], Operations, (\d+)",
                    line,
                ):
                    errors = max(errors, int(m[1] or m[2]))
                if m := re.match(r"^\[INSERT\], Return=OK, (\d+)", line):
                    inserted = int(m[1])
                match = STATUS.match(line)
                if match and time.monotonic() - last > 30:
                    last = time.monotonic()
                    JOB.say(
                        f"{int(match[2]) / (t['gb'] * 1e6):.1%} · {match[3]} records/s"
                    )
        if p.wait() or errors or inserted != t["gb"] * 1_000_000:
            raise LabError(
                f"Load failed ({inserted} successful inserts, {errors} errors). Check load.log.\n"
                + "\n".join(tail)[-640:]
            )
    JOB.advance(inserted)
    JOB.say(f"Data load completed in {(time.monotonic() - start) / 60:.1f} minutes.")


class Traffic:
    """Independent log reader keeps recording while a topology change blocks."""

    def __init__(self, db, nodes, t, path, origin):
        self.condition = threading.Condition()
        self.origin = origin
        self.intended = t["target"] > 0
        self.path = path
        self.tail = []
        self.first_window = t.get("cold_start", False)
        self.phase_start = 0
        self.operations = 0
        self.failure = None
        self.process = spawn(db, nodes, t)
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self):
        try:
            with self.path.open("w", encoding="utf-8") as log:
                for line in self.process.stdout:
                    log.write(line)
                    log.flush()
                    JOB.stream(line)
                    self.tail = (self.tail + [line.strip()])[-12:]
                    row = parse_status(line, self.intended)
                    if row is None:
                        continue
                    with self.condition:
                        phase = JOB.phase
                        if phase == "finish":
                            continue
                        prev = JOB.series[-1] if JOB.series else {}
                        count = int(STATUS.match(line)[2])
                        row.update(
                            operations=count - self.operations,
                            interval_s=row["sec"] - prev.get("sec", 0),
                        )
                        self.operations = count
                        row.update(
                            elapsed_s=round(time.monotonic() - self.origin, 4),
                            phase=phase,
                            boundary=int(
                                phase == "after"
                                and prev.get("phase") != "after"
                                or phase == "transition"
                                and prev.get("phase") != "transition"
                            ),
                        )
                        if JOB.progress and JOB.progress["unit"] == "seconds":
                            JOB.advance(row["sec"] - self.phase_start, row["ops"])
                        JOB.series.append(row)
                        self.condition.notify_all()
        except Exception as exc:
            self.failure = exc

    def alive(self):
        JOB.checkpoint()
        if self.failure:
            raise LabError(f"Could not read YCSB output • {self.failure}")
        if self.process.poll() is not None:
            raise LabError(
                "YCSB stopped. Check ycsb.log.\n" + "\n".join(self.tail)[-800:]
            )

    def wait(self, seconds, progress=None):
        # Wait for full status windows. The first is a separate startup sample.
        with self.condition:
            baseline = JOB.series[-1]["sec"] if JOB.series else 0
            if progress:
                if self.first_window:
                    baseline = 0
                    self.first_window = False
                self.phase_start = baseline
                JOB.step(*progress, seconds, "seconds")
            limit = time.monotonic() + seconds + 120
            while not JOB.series or JOB.series[-1]["sec"] - baseline < seconds:
                self.alive()
                if time.monotonic() > limit:
                    raise LabError("Timed out waiting for YCSB measurements.")
                self.condition.wait(0.4)
            self.alive()

    def close(self):
        kill(self.process)
        self.reader.join()
        self.process.stdout.close()


def counted(db, nodes, t, path, origin):
    """Let YCSB divide the exact operation budget across workers and drain its final report."""
    limit = t["operation_count"]
    hybrid = t["execution_mode"] == "hybrid"
    JOB.step(
        "Hybrid measurement" if hybrid else "Operation-based measurement",
        80 if t["warmup"] else 75,
        99,
        limit,
        "operations",
    )
    if hybrid:
        JOB.progress.update(time_limit=t["before"], seconds=0)
    stats = {}
    count = 0
    last = 0
    started = time.monotonic()
    with path.open("w", encoding="utf-8") as log:
        proc = spawn(db, nodes, t)
        with lines(proc, timeout=t["before"] + 120 if hybrid else None) as stream:
            for line in stream:
                log.write(line)
                log.flush()
                if line.startswith("[") and "], " in line:
                    name, _, rest = line[1:].partition("], ")
                    key, _, val = rest.partition(", ")
                    stats.setdefault(name, {})[key] = val.strip()
                row = parse_status(line, t["target"] > 0, allow_zero=True)
                if row is None:
                    continue
                current = int(STATUS.match(line)[2])
                if current <= count:
                    continue
                row.update(
                    phase="before",
                    boundary=0,
                    elapsed_s=round(time.monotonic() - origin, 4),
                    operations=current - count,
                    interval_s=row["sec"] - last,
                )
                JOB.series.append(row)
                count, last = current, row["sec"]
        if proc.wait() != 0:
            raise LabError("YCSB exited unsuccessfully. Check ycsb.log.")
    JOB.checkpoint()
    try:
        overall = stats["OVERALL"]
        seconds = float(overall["RunTime(ms)"]) / 1000
        rate = float(overall["Throughput(ops/sec)"])
        reported = round(rate * seconds)
    except (KeyError, ValueError, OverflowError):
        raise LabError("YCSB did not return a valid final operation count.") from None
    if reported != count or not 0 < count <= limit or seconds <= 0:
        raise LabError(
            "YCSB operation totals disagree. Check ycsb.log before comparing this run."
        )
    reason = "operations" if count == limit else "time"
    if reason == "time" and (
        not hybrid or time.monotonic() - started < t["before"] - 0.1
    ):
        raise LabError("YCSB ended before the requested operation or time limit.")
    # Reconcile the final partial window with the millisecond-resolution total.
    final = JOB.series[-1]
    final["interval_s"] = round(seconds - (last - final["interval_s"]), 6)
    return dict(
        duration_s=seconds,
        operations=count,
        ops_mean=round(rate, 6),
        stop_reason=reason,
    )
