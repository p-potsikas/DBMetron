"""Paired counter samples on each host. One reusable SSH connection per node."""

import csv
import json
import queue
import select
import shlex
import subprocess
import threading
import time
from collections import defaultdict, deque
from pathlib import Path

from . import access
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
        for key in METRICS:
            vals = [(x[key], x["interval_s"]) for x in group if key in x]
            if vals:
                stats[key + "_mean"] = round(
                    sum(v * t for v, t in vals) / sum(t for v, t in vals), 5
                )
                stats[key + "_peak"] = max(v for v, t in vals)
                stats[key + "_samples"] = len(vals)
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


class Stream:
    def __init__(self, node, container):
        cmd = shlex.join(["python3", "-u", "-c", PROBE, node["ip"], container])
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
        if p.poll() is None:
            p.terminate()
        try:
            p.wait(2)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
        for f in (p.stdout, p.stderr, p.stdin):
            try:
                f.close()
            except OSError:
                pass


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
        self.lock = threading.Lock()
        self.workers = []
        self.file = None
        if not nodes:
            return
        self.file = path.open("w", newline="", encoding="utf-8")
        self.csv = csv.DictWriter(self.file, fieldnames=COLUMNS)
        self.csv.writeheader()
        self.file.flush()
        with JOB.lock:
            JOB.hosts = {n["name"]: n["ip"] for n in nodes}
            JOB.trends = {name: deque(maxlen=60) for name in JOB.hosts}
        for node in nodes:
            changes = queue.Queue()
            th = threading.Thread(
                target=access.inherit(self.worker), args=(node, changes), daemon=True
            )
            self.workers.append((changes, th))
            th.start()

    def worker(self, node, changes):
        name = node["name"]
        stream = None
        try:
            stream = Stream(node, self.container)
            prev = stream.sample()
            phase = self.initial_phase
            while True:
                try:
                    next_phase = changes.get(timeout=INTERVAL)
                except queue.Empty:
                    next_phase = phase
                now = stream.sample()
                elapsed = time.monotonic() - self.origin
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
                            JOB.trends[name].append(
                                {
                                    k: row.get(k)
                                    for k in (
                                        "cpu_pct",
                                        "ram_pct",
                                        "rx_mbps",
                                        "tx_mbps",
                                    )
                                }
                            )
                if next_phase is None:
                    break
                prev, phase = now, next_phase
        except Exception as exc:
            with self.lock:
                self.warnings[name] = str(exc) or type(exc).__name__
                with JOB.lock:
                    JOB.errors[name] = self.warnings[name]
                    JOB.latest.pop(name, None)
                JOB.say(f"{name} • Host monitoring stopped ({exc})")
        finally:
            if stream:
                stream.close()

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
