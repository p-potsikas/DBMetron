"""YCSB 0.17 status lines, lifecycle and the shared workload definition."""

import os
import queue
import re
import shutil
import signal
import statistics
import subprocess
import tempfile
import threading
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from pathlib import Path

from ..job import JOB
from ..settings import INTERVAL, YCSB, LabError
from .mix import OPERATIONS, PRESETS

BRIDGE = Path(__file__).with_name("dbmetron.jar")
# Seconds between attempts at the same insert. YCSB varies each wait by 20%.
RETRY_WAIT = 3
STATUS = re.compile(
    r"^\S+ \S+ (\d+) sec: (\d+) operations;(?: ([\d.,]+) current ops/sec)?"
)
UNIQUE = re.compile(r"^\[ACCESS\], Unique, (\d+)")
HIST = re.compile(r"\[([\w-]+): Count=(\d+), ([^\]]+)\]")
QUANTILES = {
    "Avg": "avg",
    "90": "p90",
    "95": "p95",
    "99": "p99",
    "99.9": "p999",
    "99.99": "p9999",
}
COLUMNS = (
    [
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
        "dataset_pass",
    ]
    + [op + "_samples" for op in OPERATIONS]
    + [f"{kind}_{q}_ms" for kind in OPERATIONS for q in QUANTILES.values()]
)


def current_rate(match):
    """YCSB omits the rate until the first operation completes."""
    return float((match[3] or "0").replace(",", ""))


def idle_window(row, seconds, count, goal):
    """A full window without progress is a stall. After the last operation it is shutdown."""
    return row["sec"] - seconds >= INTERVAL - 1 and count < goal


def parse_status(line, intended, *, allow_zero=False):
    match = STATUS.match(line)
    if not match or (not allow_zero and not int(match[1])):
        return None
    row = dict(sec=int(match[1]), ops=current_rate(match), errors=0)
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
        row[kind + "_samples"] = int(count)
        for field in values.split(", "):
            key, _, value = field.partition("=")
            if key in QUANTILES:
                row[f"{kind}_{QUANTILES[key]}_ms"] = round(float(value) / 1000, 6)
    return row


def summarize(rows):
    result = {}
    for phase in ("load", "before", "transition", "after"):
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
            for level in ("p95", "p99", "p999"):
                prefix = f"{kind}_{level}"
                v = [r[prefix + "_ms"] for r in group if prefix + "_ms" in r]
                if v:
                    summary[prefix + "_median_ms"] = round(statistics.median(v), 6)
                    summary[prefix + "_worst_ms"] = max(v)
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
        # Sizes the Zipfian key space for inserts. Never a limit on the run.
        shared["dbmetron.keyspaceoperations"] = t["gb"] * 1_000_000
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
    if not BRIDGE.is_file() or not zipfile.is_zipfile(BRIDGE):
        raise LabError(
            "The DBMetron measurement extension is missing. Run the installer again."
        )
    wanted = db.binding.replace(".", "/") + ".class"
    for jar in (home(db) / "lib").glob("*.jar"):
        with zipfile.ZipFile(jar) as archive:
            if wanted in archive.namelist():
                return
    raise LabError(f"YCSB binding {db.binding} was not found. Check YCSB_HOME.")


def classpath(db):
    return str(BRIDGE) + os.pathsep + str(home(db) / "lib" / "*")


def recover_p95(db, folder, rows, intended):
    """Match YCSB HDR samples by operation, count and p99, including partial windows."""
    files = [
        str(p)
        for p in Path(folder).glob("*.hdr")
        if p.name.startswith("Intended-") == intended
    ]
    if not files:
        return
    try:
        lines = subprocess.run(
            ["java", "-cp", classpath(db), "dbmetron.Intervals", *files],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        ).stdout.splitlines()
        values = defaultdict(deque)
        for line in lines:
            filename, n, p99, p95 = line.split()
            kind = (
                filename.removesuffix(".hdr")
                .removeprefix("Intended-")
                .lower()
                .replace("read-modify-write", "readmodifywrite")
            )
            values[kind, int(n), int(p99)].append(int(p95) / 1000)
        for row in rows:
            for op in OPERATIONS:
                if op + "_p99_ms" not in row:
                    continue
                match = values.get(
                    (op, row.get(op + "_samples"), round(row[op + "_p99_ms"] * 1000))
                )
                if match:
                    row[op + "_p95_ms"] = match.popleft()
    except (OSError, ValueError, subprocess.SubprocessError):
        JOB.say("Some interval p95 values are unavailable. Review the YCSB log.")


def describe(db, args, properties, threads, t, load, calibration):
    """Keep the settings that this process really gets, for the Monitor and run.json."""
    stage = (
        "calibration"
        if calibration
        else "load"
        if load
        else "warmup"
        if JOB.phase == "warmup"
        else "run"
    )
    with JOB.lock:
        JOB.ycsb = {
            **{k: v for k, v in JOB.ycsb.items() if k != stage},
            stage: dict(
                threads=threads,
                target=0 if load else t["target"],
                binding=db.binding,
                workload=next(
                    a.partition("=")[2] for a in args if a.startswith("workload=")
                ),
                java_heap=next(a[4:] for a in args if a.startswith("-Xmx")),
                properties={
                    k: v
                    for k, v in properties.items()
                    # A temporary folder of this controller, not a workload setting.
                    if k != "hdrhistogram.output.path"
                },
            ),
        }


def tracks_access(t):
    """A scan reads records that only the database knows, so its coverage stays unknown."""
    mix = t.get("mix") or PRESETS[t["workload"]]
    return not mix["scan"]


def access(unique, t):
    """Distinct loaded records that were requested, as a share of the loaded dataset."""
    records = t["gb"] * 1_000_000
    return dict(unique_records=unique, coverage_pct=round(100 * unique / records, 6))


def spawn(db, nodes, t, load=False, *, calibration=None):
    threads = t["load_threads"] if load else t["threads"]
    coverage = t.get("size_protocol") == "coverage" and not calibration
    args = [
        shutil.which("java"),
        "-Duser.language=en",
        "-Duser.country=US",
        "-Xmx4g",
        "-cp",
        classpath(db),
        "site.ycsb.Client",
        "-load" if load else "-t",
        "-db",
        db.binding,
        "-p",
        "workload="
        + (
            "site.ycsb.workloads.CoreWorkload"
            if load and calibration
            else "dbmetron.Load"
            if load
            else "dbmetron.Coverage"
            if coverage
            else "dbmetron.Mixed"
        ),
        "-threads",
        str(threads),
        "-s",
    ]
    if t["target"] and not load:
        args.extend(["-target", str(t["target"])])
    properties = props(db, nodes, t, load)
    if coverage:
        properties["insertorder"] = "ordered"
        if not load:
            properties.update(
                {
                    "coverage.seed": t["coverage_seed"] + t.get("_pass", 0),
                    "coverage.order": t["access_order"],
                    "operationcount": properties["recordcount"],
                }
            )
    if not load and not calibration and not coverage and tracks_access(t):
        properties["dbmetron.access"] = "true"
    if load and not calibration:
        # A trial must not hide an overload. Only the real Load waits for the nodes.
        properties.update(
            {
                "core_workload_insertion_retry_limit": t.get("load_retries", 0),
                "core_workload_insertion_retry_interval": RETRY_WAIT,
            }
        )
    if not calibration:
        properties["hdrhistogram.percentiles"] = "95,99,99.9"
        if t.get("_hdr"):
            properties.update(
                {
                    "hdrhistogram.fileoutput": "true",
                    "hdrhistogram.output.path": t["_hdr"] + os.sep,
                }
            )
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
            properties["dbmetron.keyspaceoperations"] = calibration["records"]
    for key, value in properties.items():
        args.extend(["-p", f"{key}={value}"])
    describe(db, args, properties, threads, t, load, calibration)
    process = subprocess.Popen(
        args,
        # Only a timed run asks for the distinct records of each phase.
        stdin=subprocess.PIPE if t.get("_marks") else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        bufsize=1,
        start_new_session=True,
    )
    JOB.ycsb_pid = process.pid
    return process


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
            JOB.advance(
                int(match[2]) + JOB.progress.get("offset", 0),
                current_rate(match),
            )
            p = JOB.progress
            if p.get("time_limit"):
                seconds = min(p["time_limit"], int(match[1]))
                timed = p["start"] + (p["end"] - p["start"]) * seconds / p["time_limit"]
                JOB.progress = dict(
                    p, seconds=seconds, percent=max(p["percent"], round(timed, 2))
                )
        elif unit == "seconds":
            JOB.advance(int(match[1]), current_rate(match))


def load(db, nodes, t, path):
    JOB.say(f"Loading {t['gb']} GB with {t['load_threads']} threads")
    with tempfile.TemporaryDirectory() as folder:
        start = len(JOB.series)
        summary = load_records(db, nodes, dict(t, _hdr=folder), path)
        recover_p95(db, folder, JOB.series[start:], False)
        return summary


class LoadFailure(LabError):
    """YCSB exited with a recorded Load failure, before any Run."""

    def __init__(self, message, inserted, errors, first_error_s=None):
        super().__init__(message)
        self.first_error_s = first_error_s
        self.inserted = inserted
        self.errors = errors


def load_records(db, nodes, t, path):
    p = spawn(db, nodes, t, True)
    stats = {}
    count = seconds = 0
    start = time.monotonic()
    tail = []
    errors = 0
    inserted = 0
    first_error_s = None
    last = 0
    with lines(p) as stream:
        with path.open("w", encoding="utf-8") as log:
            for line in stream:
                log.write(line)
                log.flush()
                tail = (tail + [line.strip()])[-16:]
                if first_error_s is None and (
                    line.startswith(("DBMETRON_DRIVER ", "Error inserting,"))
                    or re.search(r"\[INSERT-FAILED: Count=[1-9]", line)
                ):
                    first_error_s = round(
                        time.monotonic() - t.get("_load_origin", start), 4
                    )
                if m := re.search(
                    r"\[INSERT-FAILED: Count=(\d+)|^\[INSERT-FAILED\], Operations, (\d+)",
                    line,
                ):
                    errors = max(errors, int(m[1] or m[2]))
                if m := re.match(r"^\[INSERT\], Return=OK, (\d+)", line):
                    inserted = int(m[1])
                if m := re.match(r"^\[INSERT\], Return=(?!OK,)[^,]+, (\d+)", line):
                    errors = max(errors, int(m[1]))
                collect(stats, line)
                match = STATUS.match(line)
                row = parse_status(line, False, allow_zero=True) if match else None
                if row and (
                    int(match[2]) > count
                    or idle_window(row, seconds, count, t["gb"] * 1_000_000)
                ):
                    row.update(
                        phase="load",
                        boundary=0,
                        elapsed_s=round(
                            time.monotonic() - t.get("_load_origin", start), 4
                        ),
                        interval_s=row["sec"] - seconds,
                        operations=int(match[2]) - count,
                    )
                    JOB.series.append(row)
                    count, seconds = int(match[2]), row["sec"]
                if match and time.monotonic() - last > 30:
                    last = time.monotonic()
                    JOB.say(
                        f"{int(match[2]) / (t['gb'] * 1e6):.1%} · {match[3] or 0} records/s"
                    )
        # A retried insert reports its failed attempts, but the record is stored.
        if p.wait() or inserted != t["gb"] * 1_000_000:
            raise LoadFailure(
                f"Load failed ({inserted} successful inserts, {errors} errors). Check load.log.\n"
                + "\n".join(tail)[-640:],
                inserted,
                errors,
                first_error_s,
            )
    JOB.advance(inserted)
    elapsed = time.monotonic() - start
    total = float(stats.get("OVERALL", {}).get("RunTime(ms)", elapsed * 1000)) / 1000
    if count:
        JOB.series[-1]["interval_s"] = round(
            total - seconds + JOB.series[-1]["interval_s"], 6
        )
    JOB.say(f"Data load completed in {(time.monotonic() - start) / 60:.1f} minutes.")
    if errors:
        JOB.say(
            f"{errors:,} insert attempts failed and were retried. No record is missing."
        )

    return dict(
        duration_s=total,
        ops_mean=round(inserted / total, 6),
        operations=inserted,
        errors=errors,
        coverage_pct=100,
        verified_records=inserted,
        stop_reason="dataset",
        **percentiles(stats, False),
    )


def collect(stats, line):
    if line.startswith("[") and "], " in line:
        name, _, rest = line[1:].partition("], ")
        key, _, val = rest.partition(", ")
        stats.setdefault(name, {})[key] = val.strip()


def percentiles(stats, intended):
    result = {}
    for op in OPERATIONS:
        key = ("Intended-" if intended else "") + op.upper().replace(
            "READMODIFYWRITE", "READ-MODIFY-WRITE"
        )
        for field, value in stats.get(key, {}).items():
            match = re.fullmatch(
                r"(95|99|99[.]9)(?:th)?PercentileLatency[(]us[)]", field
            )
            if match:
                result[op + "_p" + match[1].replace(".", "") + "_ms"] = (
                    float(value) / 1000
                )
    return result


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
        self.db = db
        self.temp = tempfile.TemporaryDirectory()
        self.start_index = len(JOB.series)
        self.marks = deque()  # Phases that wait for their number of distinct records.
        self.unique = {}
        self.tracked = tracks_access(t)
        self.process = spawn(db, nodes, dict(t, _hdr=self.temp.name, _marks=True))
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
                    if found := UNIQUE.match(line):
                        with self.condition:
                            if self.marks:
                                self.unique[self.marks.popleft()] = int(found[1])
                                self.condition.notify_all()
                        continue
                    row = parse_status(line, self.intended)
                    if row is None:
                        continue
                    with self.condition:
                        phase = JOB.phase
                        if phase == "finish":
                            continue
                        prev = (
                            JOB.series[-1] if len(JOB.series) > self.start_index else {}
                        )
                        count = int(STATUS.match(line)[2])
                        if phase == "startup" and not count:
                            continue  # The client is still connecting.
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
            baseline = (
                JOB.series[-1]["sec"] if len(JOB.series) > self.start_index else 0
            )
            if progress:
                if self.first_window:
                    baseline = 0
                    self.first_window = False
                self.phase_start = baseline
                JOB.step(*progress, seconds, "seconds")
            limit = time.monotonic() + seconds + 120
            while (
                len(JOB.series) <= self.start_index
                or JOB.series[-1]["sec"] - baseline < seconds
            ):
                self.alive()
                if time.monotonic() > limit:
                    raise LabError("Timed out waiting for YCSB measurements.")
                self.condition.wait(0.4)
            self.alive()

    def mark(self, phase):
        """Ask for the distinct records of the phase that ends now. Never fails a run."""
        if not self.tracked:
            return
        with self.condition:
            self.marks.append(phase)
            try:
                self.process.stdin.write("\n")
                self.process.stdin.flush()
            except (OSError, ValueError):
                self.marks.pop()

    def close(self):
        with self.condition:
            self.condition.wait_for(
                lambda: not self.marks or self.process.poll() is not None, 3
            )
            # A late answer could otherwise be the report at exit, which covers less.
            self.marks.clear()
        kill(self.process)
        self.reader.join()
        self.process.stdout.close()
        try:
            self.process.stdin.close()
        except OSError:
            pass
        recover_p95(
            self.db, self.temp.name, JOB.series[self.start_index :], self.intended
        )
        self.temp.cleanup()


def counted(db, nodes, t, path, origin):
    """Let YCSB divide the exact operation budget across workers and drain its final report."""
    passes = t.get("dataset_passes", 1)
    results = []
    for index in range(passes):
        JOB.checkpoint()
        with tempfile.TemporaryDirectory() as folder:
            start = len(JOB.series)
            part = read_pass(db, nodes, dict(t, _pass=index, _hdr=folder), path, origin)
            recover_p95(db, folder, JOB.series[start:], t["target"] > 0)
            results.append(part)
    if passes == 1:
        return results[0]
    duration = sum(p["duration_s"] for p in results)
    return dict(
        duration_s=duration,
        operations=t["operation_count"],
        ops_mean=round(t["operation_count"] / duration, 6),
        stop_reason="coverage",
        verified_records=t["operation_count"],
        coverage_pct=100,
        passes=results,
    )


def read_pass(db, nodes, t, path, origin):
    coverage = t.get("size_protocol") == "coverage"
    limit = t["gb"] * 1000000 if coverage else t["operation_count"]
    index = t["_pass"]
    hybrid = t["execution_mode"] == "hybrid"
    JOB.step(
        f"Full dataset coverage · pass {index + 1}/{t['dataset_passes']}"
        if coverage
        else ("Hybrid measurement" if hybrid else "Operation-based measurement"),
        80 if t["warmup"] else 75,
        99,
        t["operation_count"],
        "operations",
    )
    if coverage:
        JOB.progress.update(offset=index * limit)
        JOB.advance(index * limit)
    if hybrid:
        JOB.progress.update(time_limit=t["before"], seconds=0)
    stats = {}
    count = 0
    last = 0
    started = time.monotonic()
    with path.open("a" if index else "w", encoding="utf-8") as log:
        proc = spawn(db, nodes, t)
        with lines(proc, timeout=t["before"] + 120 if hybrid else None) as stream:
            for line in stream:
                log.write(line)
                log.flush()
                collect(stats, line)
                row = parse_status(line, t["target"] > 0, allow_zero=True)
                if row is None:
                    continue
                current = int(STATUS.match(line)[2])
                if current <= count and not idle_window(row, last, count, limit):
                    continue
                row.update(
                    phase="before",
                    boundary=0,
                    elapsed_s=round(time.monotonic() - origin, 4),
                    operations=current - count,
                    interval_s=row["sec"] - last,
                )
                if coverage:
                    row["dataset_pass"] = index + 1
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
    details = percentiles(stats, t["target"] > 0)
    if coverage:
        proof = stats.get("COVERAGE", {})
        if (
            proof.get("Issued") != str(limit)
            or proof.get("Verified") != str(limit)
            or stats.get("READ", {}).get("Return=OK") != str(limit)
        ):
            raise LabError(
                f"Dataset coverage incomplete. Verified {proof.get('Verified', 'unknown')} of {limit} records. Check ycsb.log."
            )
        details.update(verified_records=limit, coverage_pct=100)
        reason = "coverage"
    elif (unique := stats.get("ACCESS", {}).get("Unique", "")).isdigit():
        details.update(access(int(unique), t))
    return dict(
        **details,
        duration_s=seconds,
        operations=count,
        ops_mean=round(rate, 6),
        stop_reason=reason,
    )
