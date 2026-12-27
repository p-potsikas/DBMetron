"""Storage budgets, SSH log evidence and failure triage for Cassandra."""

import csv
import json
import math
import re
import shlex
from collections import defaultdict
from pathlib import Path

from . import diagnostics, log_probe, remote
from .job import JOB, Cancelled
from .settings import LabError, write_json

RULES = {
    "Storage full": "Check data and commit log filesystems before reloading.",
    "Storage error": "Inspect Cassandra and operating system I/O errors.",
    "Out of memory": "Check JVM heap, container limits and kernel OOM events.",
    "GC pause": "Compare GC time with heap occupancy and pause logs.",
    "Disk stall": "The disk stopped completing I/O. Check the node's kernel log (dmesg) for disk timeouts, and the disk of the host if the node is a virtual machine.",
    "Compaction": "Check pending tasks and disk latency against a lower write rate.",
    "Flush": "Inspect flush queues and write latency.",
    "Overload": "Check thread pools and test a lower load concurrency.",
    "Write timeout": "Inspect write queues, flushes and disk latency.",
    "Timeout": "Check server latency and connectivity before changing timeouts.",
    "Dropped messages": "Inspect nodetool tpstats and host pressure.",
    "Service stopped": "Check Cassandra service health before another attempt.",
}


def footprint(t, count, calibration=None, standalone=False, next_records=None):
    """Bytes per node for the next write stage and for all stages, with room for compaction."""
    records = 0 if standalone else t["gb"] * 1_000_000
    peak = records
    if calibration:
        tables = (
            1
            if calibration["mode"] == "research"
            else len(calibration["threads"]) * calibration["repeats"]
        )
        peak += tables * calibration["records"]
        records = max(records, calibration["records"])
        if calibration.get("sustainable"):
            peak += min(3, len(calibration["threads"])) * t["gb"] * 1_000_000
    if next_records is not None:
        records = peak = next_records
    return tuple(math.ceil(n * 2000 * t["rf"] / max(1, count)) for n in (records, peak))


def fit(free, required, peak):
    if free is None:
        return "Unknown"
    return "Low" if free < required else "Watch" if free < peak else "OK"


def space(meta, report, stage, calibration=None, standalone=False, next_records=None):
    """Estimate per-replica bytes. Avoid counting free space twice across data directories."""
    t = meta["test"]
    nodes = report["stages"][-1]["nodes"]
    required, upper = footprint(t, len(nodes), calibration, standalone, next_records)
    blocked = []
    for row in nodes:
        free = row.get("data_free_bytes")
        status = fit(free, required, upper)
        meta.setdefault("disk_preflight", []).append(
            dict(
                stage=stage,
                node=row["name"],
                required_bytes=required,
                free_bytes=free,
                projected_bytes=upper,
                status=status,
            )
        )
        note = (
            f"{row['name']} · {stage} · "
            + (
                "data volume unavailable"
                if free is None
                else f"{free / 1e9:.2f} GB free"
            )
            + f" · estimated need {required / 1e9:.2f} GB"
        )
        JOB.say(note)
        if status == "Watch":
            JOB.say(
                f"Full sweep could require {upper / 1e9:.2f} GB. Rechecking capacity as trial tables accumulate."
            )
        if status == "Low" or (status == "Unknown" and t.get("strict_research")):
            blocked.append(note)
    if blocked:
        raise LabError(
            "Disk space preflight stopped this experiment. " + " / ".join(blocked)
        )


def remote_log(node, container, marker=None):
    cmd = shlex.join(
        [
            "python3",
            "-I",
            "-B",
            "-c",
            Path(log_probe.__file__).read_text(),
            container or node.get("_probe_container") or "",
            json.dumps(marker),
        ]
    )
    data = json.loads(remote.sh(node, cmd, timeout=10))
    if not isinstance(data, dict):
        raise ValueError()
    if not marker:
        return {
            key: int(data[key]) for key in ("inode", "offset", "epoch") if key in data
        }
    events = {}
    for key, info in data["events"].items():
        if key in log_probe.EVENTS:
            events[key] = {"count": int(info["count"])}
            if re.fullmatch(
                r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d", str(info.get("last_node_time"))
            ):
                events[key]["last_node_time"] = info["last_node_time"]
    if data["source"] not in ("system.log", "docker", "journalctl") or data[
        "status"
    ] not in ("Read", "Tail only", "Log rotated", "No readable entries"):
        raise ValueError()
    return dict(source=data["source"], status=data["status"], events=events)


def record_budget(meta):
    checks = meta.get("disk_preflight", [])
    if not checks:
        return math.inf
    current = checks[-len(meta["nodes"]) :]
    free = min(
        (row["free_bytes"] for row in current if row["free_bytes"] is not None),
        default=None,
    )
    return (
        math.inf if free is None else free * len(current) // (2000 * meta["test"]["rf"])
    )


def cursors(nodes, container, enabled):
    marks = {}
    if enabled:
        for node in nodes:
            try:
                marks[node["name"]] = remote_log(node, container)
            except Cancelled:
                raise
            except Exception:
                pass
    return marks


def review_log(node, container, marks, enabled):
    if marks.get(node["name"]):
        try:
            return remote_log(node, container, marks[node["name"]])
        except Cancelled:
            raise
        except Exception:
            pass
    return dict(status="Unavailable" if enabled else "SSH disabled", events={})


def driver_evidence(path):
    kinds = set()
    failed = success = 0
    if path.exists():
        with path.open(errors="replace") as log:
            for line in log:
                if line.startswith("DBMETRON_DRIVER "):
                    kinds.update(re.findall(r"\b\w+(?:Exception|Error)\b", line))
                if m := re.match(r"\[INSERT\], Return=(\w+), (\d+)", line):
                    if m[1] == "OK":
                        success = int(m[2])
                    else:
                        failed += int(m[2])
    return dict(exceptions=sorted(kinds), inserted=success, insert_errors=failed)


def nearby(path, phase, end):
    """Report peaks in the last 20 seconds around the first failed interval."""
    data = defaultdict(list)
    if path.exists():
        with path.open() as f:
            for row in csv.DictReader(f):
                t = diagnostics.value(row, "elapsed_s")
                if t is None or row.get("phase") != phase:
                    continue
                duration = diagnostics.value(row, "interval_s") or 0
                if end is not None and (t < end - 20 or t - duration > end + 5):
                    continue
                data[row["node"]].append(row)
                data[row["node"]] = data[row["node"]][-8:]
    result = {}
    for name, rows in data.items():
        peaks = {}
        signals = set()
        for row in rows:
            values = {k: diagnostics.value(row, k) for k in diagnostics.FIELDS}
            dt = diagnostics.value(row, "interval_s")
            if dt:
                for dest, key, factor in [
                    ("gc_pct", "gc_ms", 0.1),
                    ("compacted_mib_s", "compacted_mib", 1),
                ]:
                    if values[key] is not None:
                        values[dest] = values[key] * factor / dt
            if diagnostics.stalled(row):
                values["disk_stall"] = 1
            for key, v in values.items():
                if v is not None:
                    peaks[key] = max(peaks.get(key, 0), round(v, 3))
            for label, (key, limit, _) in diagnostics.SIGNALS.items():
                if values.get(key) is not None and values[key] >= limit:
                    signals.add(label)
        result[name] = dict(peaks=peaks, signals=sorted(signals), samples=len(rows))
    return result


def investigate(out, meta, nodes, container, marks, phase, exc):
    path = (
        "load.log"
        if phase == "load"
        else "warmup.log"
        if phase == "warmup" and (out / "warmup.log").exists()
        else "ycsb.log"
    )
    driver = driver_evidence(out / path)
    end = getattr(exc, "first_error_s", None) or next(
        (r["elapsed_s"] for r in JOB.series if r["phase"] == phase and r.get("errors")),
        None,
    )
    readings = nearby(out / "resources.csv", phase, end)
    evidence = dict(phase=phase, first_error_s=end, driver=driver, nodes=[], advice=[])
    if phase == "load":
        evidence["goal"] = meta["measurement"]["record_count"]
    advice = set()
    unsafe = False
    for node in nodes:
        name = node["name"]
        log = review_log(node, container, marks, meta["measurement"]["host_monitoring"])
        for key in log["events"]:
            if key in RULES:
                advice.add(RULES[key])
            if key in (
                "Storage full",
                "Storage error",
                "Out of memory",
                "Service stopped",
            ):
                unsafe = True
        sample = readings.get(name, dict(samples=0, signals=[], peaks={}))
        evidence["nodes"].append(dict(name=name, log=log, **sample))
    for kind in driver["exceptions"]:
        # The driver wraps its own timeout when the only node did not answer.
        if (
            kind == "NoHostAvailableException"
            and "OperationTimedOutException" in driver["exceptions"]
        ):
            continue
        if "Timeout" in kind or "TimedOut" in kind:
            advice.add(RULES["Timeout"])
        elif "Overloaded" in kind:
            advice.add(RULES["Overload"])
        else:
            unsafe = True
            advice.add(
                "Check the driver exception, schema, cluster availability and permissions."
            )
    for row in evidence["nodes"]:
        for label in row["signals"]:
            if label in ("Heap pressure", "JVM GC"):
                advice.add(RULES["GC pause"])
            elif label == "Disk stall":
                advice.add(RULES["Disk stall"])
            elif label.startswith("Disk"):
                advice.add(
                    "Compare disk utilization and request latency with flush and compaction activity."
                )
            elif label in ("CPU pressure", "RAM pressure", "Network pressure"):
                advice.add(
                    "Compare host pressure against an idle baseline and a lower offered load."
                )
            elif "compaction" in label.lower():
                advice.add(RULES["Compaction"])
    if not advice:
        advice.add(
            "Review the node log, disk, JVM and connection health. The cause is unconfirmed."
        )
    evidence["advice"] = sorted(advice)
    evidence["retry_safe"] = (
        not unsafe
        and bool(getattr(exc, "errors", 0))
        and bool(getattr(exc, "inserted", 0))
        and phase == "load"
    )
    for row in evidence["nodes"]:
        for key, info in row["log"]["events"].items():
            JOB.problem(
                "Cassandra log",
                f"{row['name']} · {key} × {info['count']}"
                + (
                    f" · last at {info['last_node_time']} node time"
                    if info.get("last_node_time")
                    else ""
                ),
                phase,
            )
    meta["failure_diagnostics"] = evidence
    write_json(out / "failure.json", evidence)
    JOB.say(
        f"Failure diagnostics · {phase} · "
        + (", ".join(driver["exceptions"]) or "no driver exception recorded")
        + " · see Results"
    )
