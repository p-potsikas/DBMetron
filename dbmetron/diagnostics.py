"""Align workload and node intervals. Report co-occurrence without causal claims."""

import csv
import json
import math
from collections import defaultdict
from statistics import median

from .workloads.mix import OPERATIONS

PHASES = ("load", "before", "transition", "after")
SIGNALS = {
    "JVM GC": ("gc_pct", 2, "GC time ≥ 2% of interval"),
    "Heap pressure": ("heap_pct", 85, "Heap ≥ 85% of JVM maximum"),
    "Compaction backlog": ("pending_compactions", 1, "At least one pending task"),
    "Compaction activity": ("compacted_mib_s", 0.000001, "Compacted data increased"),
    "Completed compactions": ("compactions", 1, "At least one task completed"),
    "CPU pressure": ("cpu_pct", 90, "Host CPU ≥ 90%"),
    "Network pressure": ("link_pct", 90, "RX or TX ≥ 90% of reported link speed"),
    "RAM pressure": ("ram_pct", 90, "Host RAM ≥ 90%"),
    "Disk stall": ("disk_stall", 1, "Disk ≥ 90% busy with < 10 completed I/O per s"),
    "Disk activity": ("disk_util_pct", 90, "Busiest disk ≥ 90%"),
    "Disk latency": ("disk_await_ms", 20, "Average disk await ≥ 20 ms"),
}
FIELDS = (
    "gc_ms",
    "gc_count",
    "compacted_mib",
    "compactions",
    "pending_compactions",
    "heap_pct",
    "heap_used_mib",
    "heap_max_mib",
    "cpu_pct",
    "ram_pct",
    "disk_util_pct",
    "disk_await_ms",
    "rx_mbps",
    "tx_mbps",
    "link_pct",
)
P99 = {op: op + "_p99_ms" for op in OPERATIONS}
MIN_PAIRS = 8
DISPLAY_LIMIT = 1200


def value(row, key):
    try:
        n = float(row[key])
        return n if math.isfinite(n) and n >= 0 else None
    except (ValueError, TypeError, KeyError, OverflowError):
        return None


def stalled(row):
    """A busy disk that completes almost nothing is waiting for the device, not working."""
    busy, done = value(row, "disk_util_pct"), value(row, "disk_iops")
    return busy is not None and done is not None and busy >= 90 and done < 10


def windows(rows, phase):
    result = []
    for row in rows:
        if row.get("phase") != phase:
            continue
        end = value(row, "elapsed_s")
        dt = value(row, "interval_s")
        if end is not None and dt:
            result.append((end - dt, end, row))
    return sorted(result, key=lambda r: r[0])


def align(work, host, origin):
    """Match only when a majority of BOTH intervals coincides. Never reuse a sample."""
    pos = 0
    for start, end, w in work:
        while pos < len(host) and host[pos][1] <= start:
            pos += 1
        match = {}
        for i in range(pos, len(host)):
            a, b, h = host[i]
            if a >= end:
                break
            overlap = min(end, b) - max(start, a)
            if overlap > 0.5 * max(end - start, b - a):
                pos = i + 1
                match = {key: value(h, key) for key in FIELDS}
                if value(h, "disk_iops") is not None:
                    match["disk_stall"] = int(stalled(h))
                match["overlap_pct"] = round(100 * overlap / max(end - start, b - a), 2)
                if match["gc_ms"] is not None:
                    match["gc_pct"] = match["gc_ms"] / (10 * (b - a))
                if match["compacted_mib"] is not None:
                    match["compacted_mib_s"] = match["compacted_mib"] / (b - a)
                break
        yield dict(
            t=round(end - origin, 4),
            ops=value(w, "ops"),
            boundary=bool(value(w, "boundary")),
            **{
                key: value(w, key)
                for key in P99.values()
                if w.get(key) not in (None, "")
            },
            **match,
        )


def diagnose(rows, op):
    key = P99.get(op)
    # Choose the reference across the phase independently of telemetry availability.
    valid = [
        r
        for r in rows
        if not r["boundary"]
        and r["ops"] is not None
        and (not key or r.get(key) is not None)
    ]
    typical_ops = median(r["ops"] for r in valid) if valid else None
    typical_p99 = median(r[key] for r in valid) if valid and key else None

    def slow(r):
        return bool(
            (typical_ops and r["ops"] <= 0.8 * typical_ops)
            or (typical_p99 and r[key] >= 1.5 * typical_p99)
        )

    paired = [r for r in valid if "overlap_pct" in r]
    events = sum(slow(r) for r in paired)
    status = "No clear association"
    signals = []
    if len(paired) < MIN_PAIRS:
        status = "Insufficient paired samples"
    elif events < 2 or len(paired) - events < 3:
        status = "Too few slow or reference intervals"
    for name, (field, limit, rule) in SIGNALS.items():
        seen = [r for r in paired if r.get(field) is not None]
        if not seen:
            continue
        high = [r for r in seen if slow(r)]
        normal = [r for r in seen if not slow(r)]
        hits = sum(r[field] >= limit for r in high)
        other = sum(r[field] >= limit for r in normal)
        sufficient = len(seen) >= MIN_PAIRS and len(high) >= 2 and len(normal) >= 3
        difference = hits / len(high) - other / len(normal) if sufficient else None
        candidate = bool(
            sufficient
            and hits >= 2
            and hits / len(high) >= 0.5
            and difference >= 0.3 - 1e-10
        )
        signals.append(
            dict(
                name=name,
                rule=rule,
                hits=hits,
                slow=len(high),
                other=other,
                reference=len(normal),
                difference=round(difference * 100, 1) if sufficient else None,
                candidate=candidate,
            )
        )
    signals.sort(
        key=lambda s: (
            s["candidate"],
            s["difference"] if s["difference"] is not None else -101,
        ),
        reverse=True,
    )
    if not signals and len(paired) >= MIN_PAIRS:
        status = "No diagnostic counters available"
    elif any(s["candidate"] for s in signals):
        status = "Possible bottleneck"
    elif status == "No clear association" and not any(
        s["difference"] is not None for s in signals
    ):
        status = "Insufficient counter coverage"
    return dict(
        status=status,
        paired=len(paired),
        intervals=len(valid),
        slow=events,
        ops=typical_ops,
        p99=typical_p99,
        signals=signals,
    )


def links(folder):
    """Use only the sampled interface and a positive speed from this trial's inventory."""
    result = {}
    path = folder / "environment.json"
    if folder.is_symlink() or path.is_symlink() or not path.is_file():
        return result
    try:
        for host in json.loads(path.read_text(encoding="utf-8")).get("nodes", []):
            network = (host.get("hardware") or {}).get("network") or {}
            speed = value(network, "link_mbps")
            if speed and network.get("interface") and host.get("ip"):
                result[host["ip"], network["interface"]] = speed
    except (OSError, ValueError, TypeError, AttributeError):
        return {}
    return result


def analyze(series, resources, phase, origin=None, speeds=None):
    work = windows(series, phase)
    hosts = defaultdict(list)
    for row in resources:
        if row.get("phase") == phase:
            ip = row.get("ip") or row.get("node")
            speed = (speeds or {}).get((ip, row.get("interface")))
            if speed:
                rx, tx = value(row, "rx_mbps"), value(row, "tx_mbps")
                if rx is not None and tx is not None:
                    row = dict(row, link_pct=round(max(rx, tx) * 100 / speed, 4))
            hosts[ip].append(row)
    operations = [
        op
        for op, key in P99.items()
        if any(value(row, key) is not None for _, _, row in work)
    ]
    data = dict(phase=phase, operations=operations, nodes={})
    if not work or not hosts:
        return data
    grouped = {ip: windows(group, phase) for ip, group in hosts.items() if ip}
    if origin is None:
        # Match the JMX clock even when the YCSB status arrives just before a probe.
        origin = min(
            (group[0][0] for group in grouped.values() if group), default=work[0][0]
        )
    for ip, group in grouped.items():
        pairs = list(align(work, group, origin))
        reports = {op: diagnose(pairs, op) for op in operations or ["throughput"]}
        if len(pairs) > DISPLAY_LIMIT:
            pairs = [
                pairs[round(i * (len(pairs) - 1) / (DISPLAY_LIMIT - 1))]
                for i in range(DISPLAY_LIMIT)
            ]
        data["nodes"][ip] = dict(
            name=hosts[ip][0].get("node"), points=pairs, reports=reports
        )
    return data


def csv_rows(path, phase):
    if path.is_file() and not path.is_symlink():
        with path.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                if row.get("phase") == phase:
                    yield row


def saved(folder, phase):
    return analyze(
        csv_rows(folder / "series.csv", phase),
        csv_rows(folder / "resources.csv", phase),
        phase,
        speeds=links(folder),
    )
