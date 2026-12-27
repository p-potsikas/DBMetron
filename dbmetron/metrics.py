"""Paired counter samples on each host. One reusable SSH connection per node."""

import base64
import csv
import json
import queue
import select
import shlex
import subprocess
import threading
import time
import zipfile
from collections import defaultdict, deque
from pathlib import Path

from . import access, storage
from .diagnostics import stalled
from .job import JOB
from .remote import ssh_args
from .settings import INTERVAL

PROBE = Path(__file__).with_name("probe.py").read_text(encoding="utf-8")
METRICS = (
    "cpu_pct",
    "iowait_pct",
    "steal_pct",
    "ram_used_mib",
    "ram_pct",
    "rx_mbps",
    "tx_mbps",
    "container_cpu_cores",
    "container_ram_mib",
)
HEAP = (
    "heap_used_mib",
    "heap_committed_mib",
    "heap_max_mib",
    "heap_initial_mib",
    "heap_pct",
)
JMX = (
    "gc_count",
    "gc_ms",
    "pending_compactions",
    "compactions",
    "compacted_mib",
    "storage_mib",
    "storage_ram_pct",
    *HEAP,
)
LIVE_POINTS = 120
EXTRA = (
    "disk_read_mb_s",
    "disk_write_mb_s",
    "disk_iops",
    "disk_await_ms",
    "disk_util_pct",
    "ram_total_mib",
    "storage_mib",
    "storage_ram_pct",
    "pending_compactions",
    "gc_count",
    "gc_ms",
    "compactions",
    "compacted_mib",
    *HEAP,
)
# Gauges of the data filesystem. A mean has no meaning here, the last value does.
SPACE = ("disk_free_gb", "disk_total_gb")
TOTALS = ("gc_count", "gc_ms", "compactions", "compacted_mib")
COLUMNS = (
    "run_id",
    "engine",
    "elapsed_s",
    "phase",
    "node",
    "ip",
    "interface",
    "interval_s",
    *METRICS,
    *EXTRA,
    *SPACE,
    "devices",
    "rx_bytes",
    "tx_bytes",
    "logical_cpus",
    "cpu_seconds",
)


def delta(a, b):
    dt = b["at"] - a["at"]
    if dt <= 0 or a["nic"] != b["nic"]:
        raise ValueError("Invalid sample interval")
    ticks = [y - x for x, y in zip(a["cpu"], b["cpu"])]
    total = sum(ticks)
    row = {
        "interval_s": round(dt, 6),
        "interface": b["nic"],
        "ram_used_mib": round(b["used"] / 1024, 3),
        "ram_pct": round(b["used"] / b["total"] * 100, 3),
    }
    if total > 0 and min(ticks) >= 0:
        row["cpu_pct"] = round(
            100 * (total - ticks[3] - ticks[4] - ticks[7]) / total, 3
        )
        if b.get("logical_cpus") and b.get("ticks_per_s"):
            row["logical_cpus"] = b["logical_cpus"]
            row["cpu_seconds"] = round(
                (total - ticks[3] - ticks[4] - ticks[7]) / b["ticks_per_s"], 6
            )
        row["steal_pct"] = round(100 * ticks[7] / total, 3)
        row["iowait_pct"] = round(100 * ticks[4] / total, 3)
    for key in ("rx", "tx"):
        count = b[key] - a[key]
        if count >= 0:
            row[key + "_bytes"] = count
            row[key + "_mbps"] = round(count * 8 / dt / 1e6, 6)
    if b.get("total"):
        row["ram_total_mib"] = round(b["total"] / 1024, 3)
    if a.get("disks") and a["disks"].keys() == b.get("disks", {}).keys():
        diffs = [
            [y - x for x, y in zip(prev, b["disks"][dev])]
            for dev, prev in a["disks"].items()
        ]
        if all(min(d) >= 0 for d in diffs):
            reads, rs, rt, writes, ws, wt, _ = map(sum, zip(*diffs))
            row.update(
                devices=" ".join(sorted(a["disks"])),
                disk_read_mb_s=round(rs * 512 / dt / 1e6, 6),
                disk_write_mb_s=round(ws * 512 / dt / 1e6, 6),
                disk_iops=round((reads + writes) / dt, 5),
                disk_util_pct=min(100, round(max(d[-1] for d in diffs) / (10 * dt), 5)),
            )
            if reads + writes:
                row["disk_await_ms"] = round((rt + wt) / (reads + writes), 6)
    prev, now = a.get("jmx", {}), b.get("jmx", {})
    for k in ("gc_count", "gc_ms", "compactions", "compacted_bytes"):
        if k in now and k in prev and now[k] >= prev[k]:
            if k == "compacted_bytes":
                row["compacted_mib"] = round((now[k] - prev[k]) / 2**20, 6)
            else:
                row[k] = now[k] - prev[k]
    for field in ("heap_used", "heap_committed", "heap_max", "heap_initial"):
        if field in now and now[field] >= 0:
            row[field + "_mib"] = round(now[field] / 2**20, 6)
    if now.get("heap_max", 0) > 0 and now.get("heap_used", -1) >= 0:
        row["heap_pct"] = round(now["heap_used"] * 100 / now["heap_max"], 6)
    if "storage_bytes" in now:
        row["storage_mib"] = round(now["storage_bytes"] / 2**20, 6)
        row["storage_ram_pct"] = round(
            100 * now["storage_bytes"] / (b["total"] * 1024), 6
        )
    if b.get("space"):
        for key, field in zip(SPACE, ("free", "total")):
            row[key] = round(b["space"][field] / 1e9, 6)
    if "pending_compactions" in now:
        row["pending_compactions"] = now["pending_compactions"]
    if b.get("cg"):
        row["container_ram_mib"] = round(b["memory"] / 2**20, 3)
        if b["cg"] == a.get("cg") and b["usage"] >= a["usage"]:
            row["container_cpu_cores"] = round((b["usage"] - a["usage"]) / dt / 1e6, 5)
    return row


def summarize(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[(row["phase"], row["node"])].append(row)
    result = {}
    for (phase, node), group in groups.items():
        stats = dict(
            samples=len(group),
            seconds=round(sum(x["interval_s"] for x in group), 3),
            interface=group[-1]["interface"],
        )
        if group[-1].get("devices"):
            stats["devices"] = group[-1]["devices"]
        for key in TOTALS:
            if all(key in r for r in group):
                stats[key + "_total"] = round(sum(r[key] for r in group), 6)
        for key in ("storage_mib", "storage_ram_pct", *SPACE):
            if key in group[-1]:
                stats[key + "_end"] = group[-1][key]
        for key in METRICS + EXTRA:
            vals = [(x[key], x["interval_s"]) for x in group if key in x]
            if vals:
                stats[key + "_mean"] = round(
                    sum(v * t for v, t in vals) / sum(t for v, t in vals), 5
                )
                stats[key + "_peak"] = max(v for v, t in vals)
                stats[key + "_samples"] = len(vals)
        stall = sum(r["interval_s"] for r in group if stalled(r))
        if stall:
            stats["disk_stall_s"] = round(stall, 1)
        for key in ("rx_bytes", "tx_bytes"):
            vals = [r[key] for r in group if key in r]
            if vals:
                stats[key] = sum(vals)
        if all(
            r.get("logical_cpus")
            and r["logical_cpus"] == group[0].get("logical_cpus")
            and "cpu_seconds" in r
            for r in group
        ):
            stats["logical_cpus"] = group[0]["logical_cpus"]
            stats["cpu_seconds"] = round(sum(r["cpu_seconds"] for r in group), 6)
        stats["network_complete"] = all(
            "rx_bytes" in r and "tx_bytes" in r for r in group
        )
        result.setdefault(phase, {})[node] = stats
    return result


# Seconds before the first attempt to restore a lost SSH probe. Doubles up to a minute.
RECONNECT = 5


class Stream:
    def __init__(self, node, container):
        args = [
            "python3",
            "-u",
            "-c",
            PROBE,
            node["ip"],
            node.get("_probe_container") or container,
        ]
        if node.get("_benchmark_keyspace"):
            with zipfile.ZipFile(
                Path(__file__).parent / "workloads" / "dbmetron.jar"
            ) as z:
                code = base64.b64encode(z.read("dbmetron/NodeStats.class")).decode()
            args.extend([node["_benchmark_keyspace"], code])
        cmd = shlex.join(args)
        self.channel = access.channel(node, cmd, 10)
        if self.channel is not None:
            self.reader = self.channel.makefile("rb")
            return
        self.process = subprocess.Popen(
            ssh_args(node, cmd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )

    def sample(self):
        if self.channel is not None:
            self.channel.sendall(b"sample\n")
            line = self.reader.readline(65536)
            if not line:
                raise OSError("SSH probe disconnected.")
            return json.loads(line)
        p = self.process
        p.stdin.write("sample\n")
        p.stdin.flush()
        if not select.select([p.stdout], [], [], 10)[0]:
            raise TimeoutError("SSH timeout")
        line = p.stdout.readline()
        if not line:
            raise OSError(
                p.stderr.read()[-300:] if p.poll() is not None else "SSH disconnected"
            )
        return json.loads(line)

    def close(self):
        if self.channel is not None:
            self.reader.close()
            self.channel.close()
            return
        p = self.process
        try:
            p.stdin.close()
        except OSError:
            pass
        try:
            p.wait(3)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
        for f in (p.stdout, p.stderr, p.stdin):
            try:
                f.close()
            except OSError:
                pass


def keep_jmx(job, row):
    """Called under the job lock. Retain the Load window across the Run monitor restart."""
    if row["phase"] not in ("load", "before", "transition", "after"):
        return
    start = row["elapsed_s"] - row["interval_s"]
    phase = job.jmx.setdefault(row["phase"], dict(origin=start, hosts={}))
    phase["origin"] = min(phase["origin"], start)
    points = phase["hosts"].setdefault(row["node"], deque(maxlen=LIVE_POINTS))
    points.append(row)


def live_jmx(job):
    """Return a consistent, bounded snapshot using seconds since each phase started."""
    return dict(
        fields=JMX,
        limit=LIVE_POINTS,
        phases={
            phase: {
                node: [
                    [
                        round(r["elapsed_s"] - data["origin"], 4),
                        *(r.get(k) for k in JMX),
                    ]
                    for r in points
                ]
                for node, points in data["hosts"].items()
            }
            for phase, data in job.jmx.items()
        },
    )


class Interrupted(Exception):
    """A connected probe stopped answering. Carries the phase to resume in."""

    def __init__(self, phase):
        self.phase = phase


class Monitor:
    """Each worker samples at fixed intervals and on queued phase changes."""

    def __init__(
        self, nodes, container, path, origin, run_id, engine, initial_phase="startup"
    ):
        self.initial_phase = initial_phase
        self.run_id = run_id
        self.engine = engine
        self.origin = origin
        self.container = container
        self.rows = []
        self.warnings = {}
        self.ended = set()  # Hosts that never answered. Lost connections are retried.
        self.lock = threading.Lock()
        self.workers = []
        self.file = None
        if not nodes:
            return
        append = path.exists() and path.stat().st_size > 0
        self.file = path.open("a" if append else "w", newline="", encoding="utf-8")
        self.csv = csv.DictWriter(self.file, fieldnames=COLUMNS)
        if not append:
            self.csv.writeheader()
        self.file.flush()
        with JOB.lock:
            JOB.hosts = {n["name"]: n["ip"] for n in nodes}
            JOB.trends = {name: deque(maxlen=60) for name in JOB.hosts}
        ready = []
        for node in nodes:
            changes = queue.Queue()
            ready.append(threading.Event())
            th = threading.Thread(
                target=access.inherit(self.worker),
                args=(node, changes, ready[-1]),
                daemon=True,
            )
            self.workers.append((changes, th))
            th.start()

        deadline = time.monotonic() + 12
        for event in ready:
            event.wait(max(0, deadline - time.monotonic()))

    def worker(self, node, changes, ready):
        name = node["name"]
        stream = None
        phase = self.initial_phase
        connected = False
        lost = None
        delay = RECONNECT
        try:
            while phase is not None:
                try:
                    stream = Stream(node, self.container)
                    prev = stream.sample()
                    self.keep_space(name, prev)
                    if lost is not None:
                        self.restored(name, time.monotonic() - lost)
                        lost = None
                        delay = RECONNECT
                    connected = True
                    ready.set()
                    phase = self.collect(node, stream, prev, phase, changes)
                except Interrupted as exc:
                    phase = exc.phase
                    error = exc.__cause__
                except Exception as exc:
                    error = exc
                if phase is None:
                    break
                if stream:
                    stream.close()
                    stream = None
                if lost is None:
                    lost = time.monotonic()
                    self.report_loss(name, error, retry=connected)
                # A host that never answered needs attention, not repeated logins.
                if not connected:
                    self.ended.add(name)
                    break
                phase = self.pause(changes, phase, delay)
                delay = min(60, delay * 2)
        finally:
            ready.set()
            if stream:
                stream.close()

    def keep_space(self, name, sample):
        with JOB.lock:
            if self.run_id == JOB.run_id:
                storage.keep(JOB, name, sample)

    def report_loss(self, name, error, retry):
        text = str(error) or type(error).__name__
        with self.lock:
            self.warnings[name] = text
            with JOB.lock:
                JOB.errors[name] = text
                JOB.latest.pop(name, None)
        JOB.problem("Host monitoring", f"{name} · {text}")
        JOB.say(
            f"{name} • Host monitoring "
            + (f"interrupted ({text}). Reconnecting." if retry else f"stopped ({text})")
        )

    def restored(self, name, seconds):
        """Keep the warning. The missing samples still limit what this run can prove."""
        with self.lock:
            self.warnings[name] += f" · No samples for {seconds:.0f} s"
            with JOB.lock:
                JOB.errors.pop(name, None)
        JOB.problem("Host monitoring", f"{name} · Reconnected after {seconds:.0f} s")
        JOB.say(f"{name} • Host monitoring resumed after {seconds:.0f} s")

    def pause(self, changes, phase, seconds):
        """Wait before reconnecting, and follow phase changes meanwhile."""
        deadline = time.monotonic() + seconds
        while phase is not None and (left := deadline - time.monotonic()) > 0:
            try:
                phase = changes.get(timeout=left)
            except queue.Empty:
                break
        return phase

    def collect(self, node, stream, prev, phase, changes):
        name = node["name"]
        next_phase = phase
        try:
            while True:
                try:
                    next_phase = changes.get(timeout=INTERVAL)
                except queue.Empty:
                    next_phase = phase
                now = stream.sample()
                elapsed = time.monotonic() - self.origin
                self.keep_space(name, now)
                # Ignore nearly simultaneous samples at a phase boundary.
                if now["at"] - prev["at"] >= 0.05:
                    row = dict(
                        elapsed_s=round(elapsed, 4),
                        phase=phase,
                        node=name,
                        ip=node["ip"],
                        **delta(prev, now),
                    )
                    with self.lock:
                        self.csv.writerow(
                            dict(run_id=self.run_id, engine=self.engine, **row)
                        )
                        self.file.flush()
                        self.rows.append(row)
                        with JOB.lock:
                            JOB.latest[name] = row
                            if self.engine == "cassandra" and self.run_id == JOB.run_id:
                                keep_jmx(JOB, row)
                            JOB.trends[name].append(
                                {
                                    k: row.get(k)
                                    for k in (
                                        "phase",
                                        "elapsed_s",
                                        "interval_s",
                                        "disk_util_pct",
                                        "cpu_pct",
                                        "ram_pct",
                                        "rx_mbps",
                                        "tx_mbps",
                                    )
                                }
                            )
                if next_phase is None:
                    return None
                prev, phase = now, next_phase
        except Exception as exc:
            raise Interrupted(next_phase) from exc

    def switch(self, phase):
        for changes, _ in self.workers:
            changes.put(phase)

    def close(self):
        self.switch(None)
        for _, th in self.workers:
            th.join()
        if self.file is not None:
            self.file.close()
        return summarize(self.rows)
