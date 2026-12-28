"""Execution plans, phase-normalized costs and independent repetition summaries."""

import csv
import hashlib
import json
import math
import re
import statistics
from collections import defaultdict

from .metrics import EXTRA, HEAP, TOTALS
from .settings import LabError, integer
from .workloads.mix import OPERATIONS, PRESETS

MODES = ("time", "operations", "hybrid", "sweep", "coverage", "size_sweep")
# 0 runs without a limit, at the maximum rate the thread count reaches.
DEFAULT_RATES = [0]


def configure(t, data):
    strict = data.get("strict_research", False)
    if type(strict) is not bool:
        raise LabError("Strict Research Mode must be true or false.")
    if strict and t["action"] != "none":
        raise LabError(
            "Strict Research Mode requires a fixed topology so all nodes can be verified before reset."
        )
    recovery = data.get("load_recovery", False)
    if type(recovery) is not bool:
        raise LabError("Automatic Load recovery must be true or false.")
    if strict and recovery:
        raise LabError(
            "Strict Research Mode locks thread counts and disables automatic Load recovery."
        )
    t["load_recovery"] = recovery
    t["strict_research"] = strict
    mode = data.get("execution_mode", "time")
    if mode not in MODES:
        raise LabError("Choose a supported benchmark execution mode.")
    repeats = integer(data.get("repetitions", 1), 1, 30, "Repetitions")
    if t["action"] != "none" and (mode != "time" or repeats != 1):
        raise LabError(
            "Choose a fixed topology for counted, hybrid, swept or repeated experiments."
        )
    t.update(execution_mode=mode, repetitions=repeats)
    if mode in ("coverage", "size_sweep"):
        plan = dict(mode=mode, targets=[t["target"]], repetitions=repeats)
        if mode == "size_sweep":
            sizes = data.get("dataset_sizes", [1, 5, 10, 25, 50, 100, 250, 500, 1000])
            if not isinstance(sizes, list) or not 2 <= len(sizes) <= 32:
                raise LabError("Enter 2 to 32 dataset sizes in GB.")
            sizes = [integer(n, 1, 2000, "Dataset size (GB)") for n in sizes]
            if sorted(set(sizes)) != sizes:
                raise LabError("Dataset sizes must be distinct and ascending.")
            t.update(dataset_sizes=sizes, gb=sizes[0])
            plan["dataset_sizes"] = sizes
        prof = (
            "coverage" if mode == "coverage" else data.get("size_protocol", "coverage")
        )
        if prof not in ("coverage", "time"):
            raise LabError(
                "Choose Full Dataset Coverage or Time-based for the size sweep."
            )
        t["size_protocol"] = plan["size_protocol"] = prof
        if prof == "coverage":
            if t.get("workload") != "C":
                raise LabError("Full Dataset Coverage requires read-only Workload C.")
            order = data.get("access_order", "random")
            if order not in ("random", "sequential"):
                raise LabError("Choose random or sequential key order.")
            passes = integer(data.get("dataset_passes", 1), 1, 30, "Dataset passes")
            seed = integer(
                data.get("coverage_seed", 42), 0, 2147483647, "Coverage seed"
            )
            t.update(
                access_order=order,
                coverage_seed=seed,
                dataset_passes=passes,
                warmup=0,
                distribution="uniform",
                operation_count=passes * t["gb"] * 1000000,
            )
            plan.update(access_order=order, dataset_passes=passes, coverage_seed=seed)
        plan["runs"] = repeats * len(t.get("dataset_sizes", [t["gb"]]))
        return plan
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
        if not isinstance(rates, list) or not 1 <= len(rates) <= 64:
            raise LabError("Enter 1 to 64 target rates in ops/s. 0 means maximum.")
        rates = [integer(n, 0, 10000000, "Target ops/s") for n in rates]
        limits = [n for n in rates if n]
        if sorted(set(limits)) != limits or rates.count(0) > 1:
            raise LabError("Target rates must be distinct and in ascending order.")
        # The maximum is the highest load, so it runs last.
        rates = limits + [0] * rates.count(0)
        t.update(sweep_rates=rates, target=rates[0])
    return dict(
        mode=mode,
        targets=t.get("sweep_rates", [t["target"]]),
        repetitions=repeats,
        runs=repeats * len(t.get("sweep_rates", [0])),
    )


def phase_nodes(meta, phase):
    """Summaries of every participating node, or nothing when one of them is not reliable."""
    t = meta.get("test", {})
    result = meta["result"]
    names = {n["name"] for n in meta.get("nodes", [])}
    if phase == "after" and t.get("node"):
        if t["action"] == "add":
            names.add(t["node"])
        else:
            names.discard(t["node"])
    group = result.get("resources", {}).get(phase, {})
    warnings = result.get(
        "load_warnings" if phase == "load" else "monitor_warnings", {}
    )
    if not names or not names.issubset(group) or not names.isdisjoint(warnings):
        return None
    return [group[k] for k in names]


def same_window(rows, duration):
    """The node samples and the YCSB measurement must describe the same period."""
    return all(
        abs(r.get("seconds", 0) - duration) <= max(1, duration * 0.1) for r in rows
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
        if phase != "load" and t.get("target"):
            p["target_pct"] = round(100 * p["ops_mean"] / t["target"], 4)
        # YCSB reports failed component calls, not distinct failed composite transactions.
        if (
            phase != "load"
            and p["errors"]
            and (t.get("mix") or {}).get("readmodifywrite")
        ):
            p["error_note"] = (
                "Failed RMW component calls cannot be mapped to distinct transactions."
            )
            continue
        # Load counts stored records, and its errors are attempts that were retried.
        attempts = count + p["errors"] if phase == "load" else count
        success = attempts - p["errors"]
        if success < 0:
            continue
        p.update(
            successful_operations=success,
            successful_ops_s=round(success / duration, 6),
            error_pct=round(100 * p["errors"] / attempts, 6),
        )
        if not success or phase == "transition":
            continue
        rows = phase_nodes(meta, phase)
        if not rows:
            continue
        if t.get("gb") and all(r.get("ram_total_mib_mean") for r in rows):
            total_ram = sum(r["ram_total_mib_mean"] for r in rows)
            p["dataset_ram_ratio"] = round(t["gb"] * 1e9 / (total_ram * 2**20), 7)
            if all("storage_mib_end" in r for r in rows):
                p["storage_ram_ratio"] = round(
                    sum(r["storage_mib_end"] for r in rows) / total_ram, 7
                )
        if not same_window(rows, duration):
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
    "wall_s",
    "dataset_ram_ratio",
    "storage_ram_ratio",
    "verified_records",
    "unique_records",
    "coverage_pct",
    "errors",
    "disk_bytes_per_op",
    "disk_read_bytes_per_op",
    "disk_write_bytes_per_op",
    "steady_state_s",
    "client_saturation_pct",
    "node_imbalance_pct",
    "node_imbalance_network_pct",
    "node_imbalance_disk_pct",
    "node_imbalance_storage_pct",
    *[
        op + "_" + level + "_median_ms"
        for op in OPERATIONS
        for level in ("p95", "p99", "p999")
    ],
    *[
        op + "_" + level + "_ms"
        for op in OPERATIONS
        for level in ("p95", "p99", "p999")
    ],
)
HOST_MEASURES = (
    "cpu_pct_mean",
    "ram_pct_mean",
    "ram_used_mib_mean",
    "rx_mbps_mean",
    "tx_mbps_mean",
    "storage_mib_end",
    "storage_ram_pct_end",
    "disk_free_gb_end",
    *[name + "_mean" for name in EXTRA if name not in TOTALS],
    *[name + "_total" for name in TOTALS],
)


def t95(df):
    """Exact table up to 29 degrees of freedom, then the Cornish-Fisher expansion."""
    if df < len(T95):
        return T95[df]
    z = 1.959963985
    return (
        z
        + (z**3 + z) / (4 * df)
        + (5 * z**5 + 16 * z**3 + 3 * z) / (96 * df**2)
        + (3 * z**7 + 19 * z**5 + 17 * z**3 - 15 * z) / (384 * df**3)
    )


def describe(values):
    n = len(values)
    mean = statistics.mean(values)
    result = dict(n=n, mean=round(mean, 7))
    if n >= 2:
        sd = statistics.stdev(values)
        margin = t95(n - 1) * sd / math.sqrt(n)
        result.update(
            sd=round(sd, 7), low=round(mean - margin, 7), high=round(mean + margin, 7)
        )
    return result


def observe(group, m, phases):
    """Add one observation per metric. Hosts match by IP and skip monitoring warnings."""
    test = m["test"]
    result = m["result"]
    hosts = {n["name"]: n["ip"] for n in m.get("nodes", [])}
    for phase in phases:
        point = result["phases"].get(phase, {})
        if not point:
            continue
        # A retried Load ran with fewer threads than the rest of the series.
        planned = test.get("planned_load_threads")
        if phase == "load" and planned and planned != test["load_threads"]:
            continue
        for key in MEASURES:
            if key in point:
                group[(phase, "", key)].append(point[key])
        if phase == "before" and "elapsed_s" in m:
            group[(phase, "", "elapsed_s")].append(m["elapsed_s"])
        warnings = result.get(
            "load_warnings" if phase == "load" else "monitor_warnings", {}
        )
        for name, row in result.get("resources", {}).get(phase, {}).items():
            if name in warnings:
                continue
            for key in HOST_MEASURES:
                if key in row:
                    group[(phase, hosts.get(name, name), key)].append(row[key])


# Settings that describe how a run was launched, not what it measured.
LAUNCH = {
    "attempt",
    "batch",
    "calibration",
    "coverage_seed",
    "dataset_sizes",
    "execution_mode",
    "keyspace",
    "load_recovery",
    "load_retries",
    "planned_load_threads",
    "reload",
    "repetitions",
    "reset",
    "retry_of",
    "retry_table_id",
    "size_protocol",
    "strict_research",
    "sweep_rates",
    "thread_mode",
}


def older_key_space(m):
    """Before v0.20 the Zipfian key space of runs with inserts had a different size."""
    t = m["test"]
    if t.get("distribution") != "zipfian":
        return False
    mix = t.get("mix") or PRESETS.get(t["workload"]) or {}
    version = re.match(r"(\d+)\.(\d+)", str(m.get("dbmetron_version") or "0.0"))
    return bool(mix.get("insert")) and (
        not version or (int(version[1]), int(version[2])) < (0, 20)
    )


def conditions(m):
    """Everything that must match before two runs count as repetitions.

    An unknown setting keeps runs apart, so a new option is never pooled by accident.
    """
    t = m["test"]
    protocol = t.get("execution_mode") or "time"
    if protocol == "size_sweep":
        protocol = t.get("size_protocol")
    elif protocol == "sweep":
        protocol = "time"
    # A missing option in an older run equals an option that is off.
    test = {k: v for k, v in t.items() if k not in LAUNCH and v}
    test["load_threads"] = t.get("planned_load_threads") or t.get("load_threads")
    if protocol in ("coverage", "operations"):
        test.pop("before", None)
    if protocol == "coverage" and t.get("access_order") != "sequential":
        test["coverage_seed"] = t.get("coverage_seed")
    if t.get("action", "none") == "none":
        for k in ("action", "after", "cleanup", "node"):
            test.pop(k, None)
    return dict(
        engine=m.get("engine"),
        mode=m.get("connection_mode"),
        protocol=protocol,
        test=test,
        monitoring=m.get("measurement", {}).get("host_monitoring"),
        older_key_space=older_key_space(m),
        cluster={
            k: m.get("cluster", {}).get(k)
            for k in ("version", "num_tokens", "stream_mib")
        },
        nodes=sorted(
            [
                str(n.get(k))
                for k in ("ip", "version", "cpus", "mem_gb", "heap_gb", "data_dir")
            ]
            for n in m.get("nodes", [])
        ),
    )


def comparable(m):
    return bool(
        m.get("complete")
        and not m.get("kind")
        and m.get("test", {}).get("workload")
        and m.get("result", {}).get("phases", {}).get("before")
    )


def repetitions(items):
    """Group completed runs with the same conditions, however they were launched."""
    groups = defaultdict(list)
    for m in items:
        if comparable(m):
            text = json.dumps(conditions(m), sort_keys=True, default=str)
            groups[hashlib.sha256(text.encode()).hexdigest()[:16]].append(m)
    found = []
    for key, members in groups.items():
        if len(members) < 2:
            continue
        values = defaultdict(list)
        for m in members:
            observe(values, m, ("before", "load", "after"))
        phases = {}
        for (phase, host, name), series in values.items():
            phases.setdefault(phase, {}).setdefault(host, {})[name] = describe(series)
        found.append(
            dict(
                id=key,
                ids=[m["id"] for m in members],
                versions=sorted({m.get("dbmetron_version") or "—" for m in members}),
                phases=phases,
            )
        )
    return found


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
        test = m["test"]
        by_size = test.get("execution_mode") == "size_sweep"
        study["axis"] = "gb" if by_size else "target"
        x = test["gb"] if by_size else test["target"]
        group = study["points"].setdefault(x, defaultdict(list))
        study["completed"] += 1
        observe(group, m, ("before", "load"))
    for study in series.values():
        points = []
        for x, group in sorted(study["points"].items()):
            metrics = {"load": defaultdict(dict), "before": defaultdict(dict)}
            for (phase, host, key), values in group.items():
                metrics[phase][host][key] = describe(values)
            points.append(
                dict(
                    **{study["axis"]: x},
                    metrics=dict(metrics["before"]),
                    load=dict(metrics["load"]),
                )
            )
        study["points"] = points
    return list(series.values())


TIMELINE = (
    "cpu_pct",
    "ram_pct",
    "ram_used_mib",
    "rx_mbps",
    "tx_mbps",
    "disk_read_mb_s",
    "disk_write_mb_s",
    "disk_iops",
    "disk_await_ms",
    "disk_util_pct",
    "storage_mib",
    "storage_ram_pct",
    "pending_compactions",
    "gc_count",
    "gc_ms",
    "compactions",
    "compacted_mib",
    *HEAP,
)


def trends(path, phase, extended=False):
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
                    for k in (TIMELINE if extended else TIMELINE[:3])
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


def workload_traces(path, phase):
    if not path.is_file() or path.is_symlink():
        return {}
    series = defaultdict(list)
    elapsed = 0
    fields = [
        "ops",
        "errors",
        *[op + "_" + q + "_ms" for op in OPERATIONS for q in ("p95", "p99", "p999")],
    ]
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            if row.get("phase") != phase:
                continue
            try:
                elapsed += max(0, float(row.get("interval_s") or 0))
                x = elapsed or float(row.get("elapsed_s") or row["sec"])
                if not math.isfinite(x):
                    continue
                for k in fields:
                    if row.get(k) and math.isfinite(float(row[k])):
                        series[k].append([x, float(row[k])])
            except (TypeError, KeyError, ValueError):
                continue
    for k, rows in series.items():
        if len(rows) > 1200:
            series[k] = [rows[round(i * (len(rows) - 1) / 1199)] for i in range(1200)]
    return dict(series)
