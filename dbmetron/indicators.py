"""Research indicators of one run, and comparisons of protocols and cluster sizes across runs."""

import csv
import json
import math
from collections import defaultdict
from functools import lru_cache
from statistics import median

from . import research
from .workloads.mix import OPERATIONS

VERSION = 1
WINDOW = 5  # Reporting intervals in the moving median that hides single outliers.
BAND = 10  # Percent around the final level that counts as steady.
MIN_INTERVALS = 12  # About one minute. A shorter phase cannot show a steady level.
PHASES = ("load", "before", "after")
# The work of a node, for the imbalance between nodes. CPU is relative to its own cores.
LOADS = {
    "node_imbalance_pct": lambda r: r.get("cpu_pct_mean"),
    "node_imbalance_network_pct": lambda r: (
        r["rx_bytes"] + r["tx_bytes"] if r.get("network_complete") else None
    ),
    "node_imbalance_disk_pct": lambda r: disk_bytes(r, "read", "write"),
    "node_imbalance_storage_pct": lambda r: r.get("storage_mib_end"),
}


def disk_bytes(row, *directions):
    """Total bytes of the phase, only when every sample of the node has a reading."""
    total = 0
    for name in directions:
        key = f"disk_{name}_mb_s"
        if not row.get("samples") or row.get(key + "_samples") != row["samples"]:
            return None
        total += row[key + "_mean"] * 1e6 * row["seconds"]
    return total


def imbalance(values):
    """How far the busiest node is above the mean of all nodes, in percent."""
    if len(values) < 2 or any(v is None for v in values) or sum(values) <= 0:
        return None
    return round(100 * (max(values) * len(values) / sum(values) - 1), 4)


def steady(series, phase):
    """Time from the first operation until throughput stays near its final level.

    The final level is the median of the second half of the phase. A run that enters the band
    only in that half has no level to compare with, so it is reported as not steady.
    """
    names = ("load",) if phase == "load" else ("startup", "warmup", "before")
    rows = [r for r in series if r["phase"] in names and r.get("interval_s")]
    count = sum(r["phase"] == phase for r in rows)
    if count < MIN_INTERVALS:
        return dict(
            steady_note=f"Time to steady state needs at least {MIN_INTERVALS} reporting intervals."
        )
    lead = len(rows) - count
    ops = [r["ops"] for r in rows]
    half = lead + count // 2
    level = median(ops[half:])
    first = len(rows)
    for i in range(len(rows) - WINDOW, -1, -1):
        if abs(median(ops[i : i + WINDOW]) - level) > level * BAND / 100:
            break
        first = i
    # The median hides a short ramp at the start of the window, so begin at the level itself.
    while first < len(rows) and abs(ops[first] - level) > level * BAND / 100:
        first += 1
    if not level or first > half:
        return dict(
            steady_note=f"Throughput did not stay within {BAND}% of its final level. "
            "Use a longer measurement or check compactions, GC and other activity."
        )
    reached = sum(r["interval_s"] for r in rows[:first])
    before = sum(r["interval_s"] for r in rows[:lead])
    found = dict(steady_state_s=round(reached, 3))
    if reached > before:
        found["steady_note"] = (
            f"The first {reached - before:.0f} s of the measurement came before the steady state. "
            + (
                "Compare such Load rates with care."
                if phase == "load"
                else f"A warmup of at least {reached:.0f} s would leave them out."
            )
        )
    return found


def add(meta, series):
    """Extend the phase summaries of a run. An unknown value stays absent."""
    result = meta["result"]
    phases = result.get("phases", {})
    for phase, p in phases.items():
        client = result.get("client", {}).get(phase, {})
        # On a shared machine these values include Cassandra.
        if client.get("assessment", {}).get("code") != "shared":
            used = [client.get(k) for k in ("cpu_pct_mean", "link_pct_mean")]
            if used[0] is not None:
                p["client_saturation_pct"] = max(v for v in used if v is not None)
        if phase in ("load", "before"):
            for key in ("steady_state_s", "steady_note"):
                p.pop(key, None)
            p.update(steady(series, phase))
        success = p.get("successful_operations")
        rows = research.phase_nodes(meta, phase)
        if phase not in PHASES or not success or not rows:
            continue
        if not research.same_window(rows, p["duration_s"]):
            continue
        read, write = (
            [disk_bytes(r, name) for r in rows] for name in ("read", "write")
        )
        if None not in read + write:
            p["disk_read_bytes_per_op"] = round(sum(read) / success, 6)
            p["disk_write_bytes_per_op"] = round(sum(write) / success, 6)
            p["disk_bytes_per_op"] = round(sum(read + write) / success, 6)
        for key, load in LOADS.items():
            value = imbalance([load(r) for r in rows])
            if value is not None:
                p[key] = value
    result["indicators"] = VERSION


@lru_cache(maxsize=512)
def saved_series(path, changed):
    """Throughput by interval. The time stamp keeps the cache correct after a change."""
    rows = []
    with open(path, encoding="utf-8-sig", newline="") as stream:
        for r in csv.DictReader(stream):
            try:
                row = dict(
                    phase=r["phase"],
                    ops=float(r["ops"]),
                    interval_s=float(r["interval_s"]),
                )
            except (KeyError, TypeError, ValueError):
                continue
            if math.isfinite(row["ops"]) and math.isfinite(row["interval_s"]):
                rows.append(row)
    return tuple(rows)


def complete(meta, folder):
    """Give runs from earlier versions the same indicators. The archive is not changed."""
    result = meta.get("result") or {}
    if (
        not meta.get("complete")
        or not result.get("phases")
        or result.get("indicators") == VERSION
    ):
        return meta
    path = folder / "series.csv"
    try:
        rows = (
            ()
            if path.is_symlink()
            else saved_series(str(path), path.stat().st_mtime_ns)
        )
        add(meta, rows)
    except (OSError, KeyError, TypeError, ValueError):
        pass  # An unusual archive stays readable without the new values.
    return meta


def variants(items, scenario):
    """Repetitions per exact setup, collected by the conditions that a comparison holds fixed."""
    found = defaultdict(lambda: defaultdict(list))
    for m in items:
        if not research.comparable(m) or m["test"].get("action", "none") != "none":
            continue
        same = research.conditions(m)
        exact = json.dumps(same, sort_keys=True, default=str)
        test = same["test"]
        test.pop("note", None)  # Shown next to each row instead.
        if "calibration" in m["test"] or m["test"].get("thread_mode") in (
            "automatic",
            "shared",
        ):
            # Calibration picks the threads for each setup, so they are part of its result.
            test.update(threads="calibrated", load_threads="calibrated")
        if scenario(m, same):
            key = json.dumps(same, sort_keys=True, default=str)
            found[key][exact].append(m)
    return found.values()


def row(members, phase="before"):
    values = defaultdict(list)
    for m in members:
        p = m["result"]["phases"].get(phase, {})
        for key in ("ops_mean", *(op + "_p99_median_ms" for op in OPERATIONS)):
            if p.get(key) is not None:
                values[key].append(p[key])
    return {key: research.describe(series) for key, series in values.items()}


def setup(members):
    m = members[0]
    t = m["test"]
    return dict(
        ids=[m["id"] for m in members],
        nodes=len(m.get("nodes", [])),
        note=t.get("note") or "",
        **{
            k: t.get(k)
            for k in (
                "workload",
                "mix",
                "distribution",
                "gb",
                "rf",
                "cl",
                "target",
                "threads",
                "load_threads",
                "warmup",
            )
        },
    )


# What defines a protocol. Everything else must match before two protocols are compared.
PROTOCOL = (
    "access_order",
    "before",
    "coverage_seed",
    "dataset_passes",
    "operation_count",
    "warmup",
)
ORDER = ("time", "operations", "hybrid", "coverage")


def protocols(items):
    """Deviation of throughput and p99 from the Time-based protocol under equal conditions."""

    def scenario(m, same):
        same.pop("protocol")
        for key in PROTOCOL:
            same["test"].pop(key, None)
        return True

    found = []
    for groups in variants(items, scenario):
        rows = []
        for members in groups.values():
            t = members[0]["test"]
            protocol = research.conditions(members[0])["protocol"]
            timed = protocol in ("time", "hybrid")
            rows.append(
                dict(
                    setup(members),
                    protocol=protocol,
                    seconds=t.get("before") if timed else None,
                    operations=t.get("operation_count"),
                    order=t.get("access_order"),
                    stats=row(members),
                )
            )
        if len({r["protocol"] for r in rows}) < 2:
            continue
        # The most repeated run of the first protocol gives the most reliable reference.
        rows.sort(
            key=lambda r: (
                ORDER.index(r["protocol"]) if r["protocol"] in ORDER else len(ORDER),
                -len(r["ids"]),
            )
        )
        base = rows[0]["stats"]
        for r in rows:
            r["deviation"] = {
                key: round(100 * (s["mean"] / base[key]["mean"] - 1), 4)
                for key, s in r["stats"].items()
                if base.get(key, {}).get("mean")
            }
        found.append(dict(rows=rows))
    return found


def scaling(items):
    """Strong scaling. The same dataset and workload without a rate limit on more nodes."""

    def scenario(m, same):
        same["nodes"] = sorted({json.dumps(n[1:5]) for n in same["nodes"]})
        return bool(m.get("nodes")) and not m["test"].get("target")

    found = []
    for groups in variants(items, scenario):
        rows = [
            dict(
                setup(members),
                phases={k: row(members, k).get("ops_mean") for k in ("before", "load")},
            )
            for members in groups.values()
        ]
        if len({r["nodes"] for r in rows}) < 2:
            continue
        rows.sort(key=lambda r: (r["nodes"], -len(r["ids"])))
        for phase in ("before", "load"):
            base = rows[0]["phases"][phase]
            for r in rows:
                rate = r["phases"][phase]
                if not rate or not base or not base["mean"]:
                    continue
                speedup = rate["mean"] / base["mean"]
                rate.update(
                    speedup=round(speedup, 6),
                    efficiency_pct=round(
                        100 * speedup * rows[0]["nodes"] / r["nodes"], 4
                    ),
                )
        found.append(dict(rows=rows))
    return found
