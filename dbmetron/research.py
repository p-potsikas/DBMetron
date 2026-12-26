"""Execution plans, phase-normalized costs and independent repetition summaries."""

import csv
import math
import statistics
from collections import defaultdict

from .settings import LabError, integer
from .workloads.mix import OPERATIONS

MODES = ("time", "operations", "hybrid", "sweep")
DEFAULT_RATES = list(range(5000, 40001, 5000))


def configure(t, data):
    mode = data.get("execution_mode", "time")
    if mode not in MODES:
        raise LabError(
            "Choose Time-based, Operation-based, Hybrid or Throughput sweep."
        )
    repeats = integer(data.get("repetitions", 1), 1, 30, "Repetitions")
    if t["action"] != "none" and (mode != "time" or repeats != 1):
        raise LabError(
            "Choose a fixed topology for counted, hybrid, swept or repeated experiments."
        )
    t.update(execution_mode=mode, repetitions=repeats)
    if mode in ("operations", "hybrid"):
        t["operation_count"] = integer(
            data.get("operation_count"), 1, 2000000000, "Operations"
        )
        if data.get("thread_mode") == "manual" and t["operation_count"] < t["threads"]:
            raise LabError(
                "The operation limit must be at least the benchmark thread count."
            )
    if mode == "sweep":
        rates = data.get("sweep_rates", DEFAULT_RATES)
        if not isinstance(rates, list) or not 2 <= len(rates) <= 64:
            raise LabError("Enter 2 to 64 target rates in ops/s.")
        rates = [integer(n, 1, 10000000, "Target ops/s") for n in rates]
        if sorted(set(rates)) != rates:
            raise LabError("Target rates must be distinct and in ascending order.")
        t.update(sweep_rates=rates, target=rates[0])
    return dict(
        mode=mode,
        targets=t.get("sweep_rates", [t["target"]]),
        repetitions=repeats,
        runs=repeats * len(t.get("sweep_rates", [0])),
    )


def phase_costs(meta):
    """Only combine resources with matching phase and complete participant coverage."""
    t = meta.get("test", {})
    result = meta["result"]
    for phase, p in result.get("phases", {}).items():
        count = p.get("operations")
        duration = p.get("duration_s")
        if not count or not duration:
            continue
        if t.get("target"):
            p["target_pct"] = round(100 * p["ops_mean"] / t["target"], 4)
        # YCSB reports failed component calls, not distinct failed composite transactions.
        if p["errors"] and (t.get("mix") or {}).get("readmodifywrite"):
            p["error_note"] = (
                "Failed RMW component calls cannot be mapped to distinct transactions."
            )
            continue
        success = count - p["errors"]
        if success < 0:
            continue
        p.update(
            successful_operations=success,
            successful_ops_s=round(success / duration, 6),
            error_pct=round(100 * p["errors"] / count, 6),
        )
        if not success or phase == "transition":
            continue
        names = {n["name"] for n in meta.get("nodes", [])}
        if phase == "after" and t.get("node"):
            if t["action"] == "add":
                names.add(t["node"])
            else:
                names.discard(t["node"])
        group = result.get("resources", {}).get(phase, {})
        if (
            not names
            or not names.issubset(group)
            or any(k in result.get("monitor_warnings", {}) for k in names)
        ):
            continue
        rows = [group[k] for k in names]
        if any(
            abs(r.get("seconds", 0) - duration) > max(1, duration * 0.1) for r in rows
        ):
            continue
        if all(r.get("logical_cpus") and "cpu_seconds" in r for r in rows):
            p["logical_cpus"] = sum(r["logical_cpus"] for r in rows)
            p["cpu_seconds"] = round(sum(r["cpu_seconds"] for r in rows), 6)
            p["cpu_s_per_million"] = round(p["cpu_seconds"] * 1e6 / success, 6)
            p["ops_per_core"] = round(p["ops_mean"] / p["logical_cpus"], 6)
        if all(r.get("network_complete") for r in rows):
            p["bytes_per_op"] = round(
                sum(r["rx_bytes"] + r["tx_bytes"] for r in rows) / success, 6
            )


# Two-sided 95% Student t critical values, indexed by degrees of freedom 1..29.
T95 = (
    0,
    12.7062047,
    4.3026527,
    3.1824463,
    2.7764451,
    2.5705818,
    2.4469119,
    2.3646243,
    2.3060041,
    2.2621572,
    2.2281389,
    2.2009852,
    2.1788128,
    2.1603687,
    2.1447867,
    2.1314495,
    2.1199053,
    2.1098156,
    2.100922,
    2.0930241,
    2.0859634,
    2.0796138,
    2.0738731,
    2.0686576,
    2.0638986,
    2.0595386,
    2.0555294,
    2.0518305,
    2.0484071,
    2.0452296,
)

MEASURES = (
    "ops_mean",
    "successful_ops_s",
    "error_pct",
    "cpu_s_per_million",
    "bytes_per_op",
    "ops_per_core",
    "duration_s",
    "operations",
    "target_pct",
    *[op + "_p99_median_ms" for op in OPERATIONS],
)
HOST_MEASURES = (
    "cpu_pct_mean",
    "ram_pct_mean",
    "ram_used_mib_mean",
    "rx_mbps_mean",
    "tx_mbps_mean",
)


def describe(values):
    n = len(values)
    mean = statistics.mean(values)
    result = dict(n=n, mean=round(mean, 7))
    if 2 <= n <= 30:
        sd = statistics.stdev(values)
        margin = T95[n - 1] * sd / math.sqrt(n)
        result.update(
            sd=round(sd, 7), low=round(mean - margin, 7), high=round(mean + margin, 7)
        )
    return result


def studies(items):
    """One baseline estimate per completed run. Never pool status windows as replicates."""
    series = {}
    for m in items:
        batch = m.get("batch")
        if not batch:
            continue
        sid = batch["id"]
        study = series.setdefault(
            sid, dict(id=sid, total=batch["total"], completed=0, ids=[], points={})
        )
        study["ids"].append(m["id"])
        if not m.get("complete"):
            continue
        p = m["result"].get("phases", {}).get("before", {})
        if not p:
            continue
        target = m["test"]["target"]
        group = study["points"].setdefault(target, defaultdict(list))
        study["completed"] += 1
        for key in MEASURES:
            if key in p:
                group[("", key)].append(p[key])
        group[("", "elapsed_s")].append(m["elapsed_s"])
        hosts = {n["name"]: n["ip"] for n in m.get("nodes", [])}
        for name, row in m["result"].get("resources", {}).get("before", {}).items():
            if name in m["result"].get("monitor_warnings", {}):
                continue
            for key in HOST_MEASURES:
                if key in row:
                    group[(hosts.get(name, name), key)].append(row[key])
    for study in series.values():
        points = []
        for target, group in sorted(study["points"].items()):
            metrics = defaultdict(dict)
            for (host, key), values in group.items():
                metrics[host][key] = describe(values)
            points.append(dict(target=target, metrics=dict(metrics)))
        study["points"] = points
    return list(series.values())


def trends(path, phase):
    """Read old and new archives on demand. Keep timestamps relative to the selected phase."""
    if not path.is_file() or path.is_symlink():
        return {}
    groups = defaultdict(list)
    origin = None
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for r in csv.DictReader(stream):
            if phase and r.get("phase") != phase:
                continue
            try:
                at = float(r["elapsed_s"])
                start = at - float(r["interval_s"])
                values = [
                    float(r[k]) if r.get(k) else None
                    for k in ("cpu_pct", "ram_pct", "ram_used_mib")
                ]
                if not all(
                    math.isfinite(v) for v in [at, start, *values] if v is not None
                ):
                    continue
            except (ValueError, TypeError, KeyError):
                continue
            origin = min(origin, start) if origin is not None else start
            groups[r.get("ip") or r["node"]].append([at, *values])
    for ip, rows in groups.items():
        # Bound chart payloads. Raw samples are preserved in CSV and Excel.
        if len(rows) > 1200:
            rows = [rows[round(i * (len(rows) - 1) / 1199)] for i in range(1200)]
        groups[ip] = [
            [round(at - (origin if phase else 0), 4), *values] for at, *values in rows
        ]
    return dict(groups)
