"""CPU and network of the controller while it runs YCSB. Shows whether the client is the limit."""

import csv
import queue
import socket
import threading
import time
from collections import defaultdict, deque

from .job import JOB
from .settings import INTERVAL

try:
    import psutil
except ImportError:  # An installation that was updated without its new requirement.
    psutil = None

LIMIT = 80  # Mean usage in percent from which a side counts as near its limit.
TARGET = 95  # Share of the requested rate that counts as reached.
RECENT = 12  # Samples in the live assessment, about one minute.
RATES = ("cpu_pct", "ycsb_cpu_cores", "rx_mbps", "tx_mbps", "link_pct")
COLUMNS = (
    "run_id",
    "engine",
    "elapsed_s",
    "phase",
    "interval_s",
    "interface",
    "logical_cpus",
    "cpu_pct",
    "ycsb_cpu_cores",
    "rx_mbps",
    "tx_mbps",
    "link_mbps",
    "link_pct",
    "rx_bytes",
    "tx_bytes",
)


def local_address(ip):
    """Source address of the route to a node. Connecting a UDP socket sends no packets."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((ip, 9042))
        return s.getsockname()[0]


def routes(ips):
    """Interfaces that carry the node traffic, and whether a node runs on this machine."""
    names = {
        a.address: name
        for name, addresses in psutil.net_if_addrs().items()
        for a in addresses
        if a.family == socket.AF_INET
    }
    found, shared = set(), False
    for ip in ips:
        try:
            source = local_address(ip)
        except OSError:
            continue
        # Traffic to an own address stays on the loopback interface.
        if source == ip or ip.startswith("127."):
            shared = True
            source = "127.0.0.1"
        if source in names:
            found.add(names[source])
    return sorted(found), shared


def process(pid):
    """CPU seconds of the YCSB process, identified so that a reused pid never matches."""
    if not pid:
        return None
    try:
        p = psutil.Process(pid)
        used = p.cpu_times()
        return (pid, p.create_time()), used.user + used.system
    except (psutil.Error, OSError):
        return None


def read(nics, pid):
    cpu = psutil.cpu_times()
    # Linux counts guest time in user time as well.
    total = sum(cpu) - getattr(cpu, "guest", 0) - getattr(cpu, "guest_nice", 0)
    idle = sum(getattr(cpu, k, 0) for k in ("idle", "iowait", "steal"))
    traffic = psutil.net_io_counters(pernic=True)
    speeds = psutil.net_if_stats()
    return dict(
        at=time.monotonic(),
        total=total,
        busy=total - idle,
        cpus=psutil.cpu_count(),
        ycsb=process(pid),
        nics={
            nic: (
                traffic[nic].bytes_recv,
                traffic[nic].bytes_sent,
                speeds[nic].speed if nic in speeds else 0,
            )
            for nic in nics
            if nic in traffic
        },
    )


def delta(a, b):
    dt = b["at"] - a["at"]
    if dt <= 0:
        raise ValueError("Invalid sample interval")
    row = dict(interval_s=round(dt, 6), logical_cpus=b["cpus"])
    total, busy = b["total"] - a["total"], b["busy"] - a["busy"]
    if total > 0 and 0 <= busy <= total:
        row["cpu_pct"] = round(100 * busy / total, 3)
    if a["ycsb"] and b["ycsb"] and a["ycsb"][0] == b["ycsb"][0]:
        row["ycsb_cpu_cores"] = round(max(0, b["ycsb"][1] - a["ycsb"][1]) / dt, 4)
    if b["nics"] and a["nics"].keys() == b["nics"].keys():
        moved = {
            nic: (now[0] - a["nics"][nic][0], now[1] - a["nics"][nic][1], now[2])
            for nic, now in b["nics"].items()
        }
        if all(min(rx, tx) >= 0 for rx, tx, _ in moved.values()):
            row["interface"] = " ".join(sorted(moved))
            for i, key in enumerate(("rx", "tx")):
                count = sum(m[i] for m in moved.values())
                row[key + "_bytes"] = count
                row[key + "_mbps"] = round(count * 8 / dt / 1e6, 6)
            # Virtual and wireless interfaces often report no speed.
            if all(speed > 0 for _, _, speed in moved.values()):
                row["link_mbps"] = sum(speed for _, _, speed in moved.values())
                row["link_pct"] = round(
                    max(
                        max(rx, tx) * 8 / dt / 1e4 / speed
                        for rx, tx, speed in moved.values()
                    ),
                    3,
                )
    return row


def mean(rows, key):
    pairs = [(r[key], r["interval_s"]) for r in rows if r.get(key) is not None]
    if pairs:
        return round(sum(v * t for v, t in pairs) / sum(t for _, t in pairs), 5)
    return None


def summarize(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row["phase"]].append(row)
    result = {}
    for phase, group in groups.items():
        stats = dict(
            samples=len(group),
            seconds=round(sum(r["interval_s"] for r in group), 3),
            logical_cpus=group[-1]["logical_cpus"],
        )
        for key in ("interface", "link_mbps"):
            if key in group[-1]:
                stats[key] = group[-1][key]
        for key in RATES:
            values = [r[key] for r in group if key in r]
            if values:
                stats[key + "_mean"] = mean(group, key)
                stats[key + "_peak"] = max(values)
        for key in ("rx_bytes", "tx_bytes"):
            values = [r[key] for r in group if key in r]
            if values:
                stats[key] = sum(values)
        result[phase] = stats
    return result


def assess(client, nodes, shared=False, target_pct=None):
    """Compare mean usage on both sides. Evidence for a limit, not proof of a cause."""
    cpu = client.get("cpu_pct_mean")
    if cpu is None:
        return None
    link = client.get("link_pct_mean")
    own = [f"CPU {cpu:.0f}%"] if cpu >= LIMIT else []
    if link is not None and link >= LIMIT:
        own.append(f"network {link:.0f}% of link speed")
    busy = []
    for name, row in sorted(nodes.items()):
        high = [
            f"{title} {row[key]:.0f}%"
            for key, title in (("cpu_pct_mean", "CPU"), ("disk_util_pct_mean", "disk"))
            if row.get(key) is not None and row[key] >= LIMIT
        ]
        if high:
            busy.append(f"{name} ({', '.join(high)})")
    stalls = [
        f"{name} ({row['disk_stall_s']:.0f} s)"
        for name, row in sorted(nodes.items())
        if row.get("disk_stall_s")
    ]
    measured = any(row.get("cpu_pct_mean") is not None for row in nodes.values())
    if shared:
        code = "shared"
        text = (
            "YCSB and a Cassandra node share this machine, so their limits cannot be separated. "
            "Run YCSB on its own machine for final measurements."
        )
    elif own and busy:
        code = "both"
        text = (
            f"Both sides were near their limit. YCSB machine: {', '.join(own)}. Nodes: {', '.join(busy)}. "
            "Add client capacity before attributing the limit to Cassandra."
        )
    elif own:
        code = "client"
        text = (
            f"The YCSB machine was near its limit ({', '.join(own)}). "
            "Throughput may describe the client, not Cassandra. Use a larger or a second client machine."
        )
    elif busy:
        code = "nodes"
        text = f"The YCSB machine had headroom. Cassandra nodes near their limit: {', '.join(busy)}."
    elif target_pct is not None and target_pct >= TARGET:
        code = "target"
        text = "The YCSB machine had headroom and throughput reached the target rate. The target set the limit."
    elif measured:
        code = "open"
        text = (
            "Neither the YCSB machine nor the CPU and disks of the nodes were near their limit. "
            "Try more threads, or check latency, GC and compactions."
        )
    else:
        code = "headroom"
        text = (
            "The YCSB machine had headroom, so it was probably not the limit. "
            "Enable SSH monitoring to see the load of the nodes."
        )
    if stalls:
        # Means over the phase hide a short stop, so it comes before any other finding.
        rest = "" if code in ("open", "headroom") else " " + text
        code = "stall"
        text = (
            f"The disk of a node was busy but completed almost no I/O: {', '.join(stalls)}. "
            "This phase describes the stalled disk, not Cassandra. Check the kernel log of the node "
            "(dmesg) for disk timeouts, fix the disk and repeat the run."
        ) + rest
    if not shared and link is None:
        text += " The link speed of the YCSB machine is unknown, so its network limit was not checked."
    return dict(code=code, text=text)


def assess_run(result, shared):
    """Add an assessment to every measured phase of a finished run."""
    for phase, stats in result.get("client", {}).items():
        work = result.get("phases", {}).get(phase)
        if not work:
            continue
        found = assess(
            stats,
            result.get("resources", {}).get(phase, {}),
            shared,
            work.get("target_pct"),
        )
        if found:
            stats["assessment"] = found


def live(job):
    """Snapshot for the dashboard, called under the job lock."""
    data = job.client
    if not data:
        return None
    rows = list(data["rows"])
    last = rows[-1] if rows else None
    recent = [r for r in rows if r["phase"] == last["phase"]][-RECENT:] if rows else []
    found = None
    if recent and last["phase"] in ("load", "before", "transition", "after"):
        since = recent[0]["elapsed_s"] - recent[0]["interval_s"]
        nodes = {}
        for name, trend in job.trends.items():
            near = [
                r
                for r in trend
                if r.get("phase") == last["phase"] and r["elapsed_s"] > since
            ]
            nodes[name] = {
                key + "_mean": mean(near, key) for key in ("cpu_pct", "disk_util_pct")
            }
        goal = (job.timer.test or {}).get("target") if job.timer else None
        work = [
            r["ops"]
            for r in job.series
            if r["phase"] == last["phase"] and r.get("elapsed_s", 0) > since
        ]
        reached = (
            100 * sum(work) / len(work) / goal
            if goal and work and last["phase"] != "load"
            else None
        )
        found = assess(
            {key + "_mean": mean(recent, key) for key in RATES},
            nodes,
            data["shared"],
            reached,
        )
    return dict(
        latest=last,
        trend=[{k: r.get(k) for k in RATES} for r in rows],
        error=data["error"],
        assessment=found,
    )


class ClientMonitor:
    """Sample this machine at the interval of the nodes and on phase changes.

    A failure here is reported and never stops the experiment.
    """

    def __init__(self, nodes, path, origin, run_id, engine, phase):
        self.path = path
        self.origin = origin
        self.run_id = run_id
        self.engine = engine
        self.rows = []
        self.warning = None
        self.changes = queue.Queue()
        self.thread = None
        self.nics = []
        self.shared = False
        with JOB.lock:
            self.view = JOB.client = dict(
                rows=deque(maxlen=60), shared=False, error=None
            )
        if psutil is None:
            self.fail(
                "The psutil package is missing. Run the installer again or install requirements.txt."
            )
            return
        try:
            self.nics, self.shared = routes([n["ip"] for n in nodes])
            self.view["shared"] = self.shared
            first = read(self.nics, JOB.ycsb_pid)
        except Exception as exc:
            self.fail(str(exc) or type(exc).__name__)
            return
        self.thread = threading.Thread(
            target=self.work, args=(first, phase), daemon=True
        )
        self.thread.start()

    def fail(self, text):
        self.warning = text
        with JOB.lock:
            self.view["error"] = text
        JOB.problem("YCSB machine", text)
        JOB.say(f"YCSB machine • CPU and network are not recorded ({text})")

    def work(self, prev, phase):
        try:
            new = not self.path.exists() or not self.path.stat().st_size
            with self.path.open("a", newline="", encoding="utf-8") as stream:
                writer = csv.DictWriter(stream, fieldnames=COLUMNS)
                if new:
                    writer.writeheader()
                while phase is not None:
                    try:
                        following = self.changes.get(timeout=INTERVAL)
                    except queue.Empty:
                        following = phase
                    now = read(self.nics, JOB.ycsb_pid)
                    # Ignore nearly simultaneous samples at a phase boundary.
                    if now["at"] - prev["at"] >= 0.05:
                        row = dict(
                            elapsed_s=round(now["at"] - self.origin, 4),
                            phase=phase,
                            **delta(prev, now),
                        )
                        writer.writerow(
                            dict(run_id=self.run_id, engine=self.engine, **row)
                        )
                        stream.flush()
                        self.rows.append(row)
                        with JOB.lock:
                            self.view["rows"].append(row)
                    prev, phase = now, following
        except Exception as exc:
            self.fail(str(exc) or type(exc).__name__)

    def switch(self, phase):
        self.changes.put(phase)

    def close(self):
        self.switch(None)
        if self.thread:
            self.thread.join()
        return summarize(self.rows)

    def finish(self, result):
        """Save the summary next to the node summaries of the same run."""
        result.setdefault("client", {}).update(self.close())
        if self.warning:
            result["client_warning"] = self.warning
