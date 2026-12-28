"""Generate a local Excel workbook from the same saved summaries used by Results."""

import csv
import math
import re
from tempfile import SpooledTemporaryFile, TemporaryDirectory

from xlsxwriter import Workbook

from . import client, diagnostics, indicators, metrics, research
from .settings import LabError, read_json
from .workloads import ycsb
from .workloads.mix import OPERATIONS, PRESETS

MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
TRIALS = (
    "phase",
    "threads",
    "repetition",
    "table",
    "insertstart",
    "insertcount",
    "ok",
    "ops",
    "p99_ms",
    "operations",
    "elapsed_s",
    "early_ops",
    "late_ops",
    "reason",
)
TEXT_COLUMNS = {
    "node",
    "ip",
    "engine",
    "interface",
    "phase",
    "table",
    "reason",
    "ok",
    "run_id",
    "devices",
}
MAX_ROWS = 1_048_576


def selected(root, ids):
    if (
        not isinstance(ids, list)
        or not ids
        or not all(isinstance(v, str) and re.fullmatch(r"[\w-]{1,255}", v) for v in ids)
    ):
        raise LabError("Select saved runs to export.")
    for i, rid in enumerate(dict.fromkeys(ids), 1):
        folder = root / rid
        path = folder / "run.json"
        if folder.is_symlink() or path.is_symlink() or not path.is_file():
            raise LabError("A selected run is unavailable. Refresh Results.")
        meta = read_json(path, {})
        if not meta or meta.get("status") == "running":
            raise LabError("Wait for the selected run to finish.")
        yield f"R{i}", rid, folder, indicators.complete(meta, folder)


def numeric(value):
    if not value:
        return None
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except ValueError:
        return value


def samples(items, name, columns):
    for ref, rid, folder, _ in items:
        path = folder / name
        if path.is_file() and not path.is_symlink():
            with path.open(encoding="utf-8-sig", newline="") as stream:
                for row in csv.DictReader(stream):
                    yield [ref, rid] + [
                        row.get(k) if k in TEXT_COLUMNS else numeric(row.get(k))
                        for k in columns
                    ]


COST_FIELDS = (
    "operations",
    "duration_s",
    "successful_operations",
    "successful_ops_s",
    "error_pct",
    "target_pct",
    "logical_cpus",
    "cpu_seconds",
    "cpu_s_per_million",
    "ops_per_core",
    "bytes_per_op",
    "wall_s",
    "coverage_pct",
    "verified_records",
    "dataset_ram_ratio",
    "storage_ram_ratio",
    "unique_records",
    "disk_bytes_per_op",
    "disk_read_bytes_per_op",
    "disk_write_bytes_per_op",
    "steady_state_s",
    "client_saturation_pct",
    *indicators.LOADS,
    "stop_reason",
    "error_note",
    "steady_note",
)


def summaries(items):
    runs, phases, hosts = [], [], []
    latency = [
        f"{op}_{q}{stat}_ms"
        for q in ("p99", "p95", "p999")
        for op in OPERATIONS
        for stat in ("_median", "_worst", "")
    ]
    resources = [
        f"{metric}_{stat}"
        for metric in metrics.METRICS + metrics.EXTRA
        for stat in ("mean", "peak")
    ] + [
        "devices",
        "storage_mib_end",
        "storage_ram_pct_end",
        "disk_free_gb_end",
        "disk_total_gb_end",
        *[key + "_total" for key in metrics.TOTALS],
    ]
    for ref, rid, _, m in items:
        t = m.get("test", {})
        result = m.get("result", {})
        mix = t.get("mix") or PRESETS.get(t.get("workload"), {})
        cal = m if m.get("kind") == "calibration" else m.get("calibration", {})
        nodes = {
            n["name"]: n.get("ip")
            for n in [*m.get("nodes", []), m.get("peer") or {}]
            if n.get("name")
        }
        runs.append(
            [
                ref,
                rid,
                m.get("started"),
                m.get("database"),
                m.get("kind", "experiment"),
                m.get("status"),
                m.get("elapsed_s"),
                t.get("note"),
                t.get("workload"),
                t.get("distribution"),
                *[mix.get(k) for k in OPERATIONS],
                t.get("maxscanlength"),
                t.get("gb"),
                t.get("rf"),
                t.get("cl"),
                t.get("compression"),
                t.get("thread_mode"),
                t.get("load_threads"),
                t.get("threads"),
                t.get("target"),
                t.get("cold_start"),
                t.get("warmup"),
                t.get("before")
                if t.get("execution_mode") != "operations"
                and not t.get("dataset_passes")
                else None,
                t.get("action"),
                t.get("after"),
                m.get("measurement", {}).get("latency"),
                m.get("measurement", {}).get("host_monitoring"),
                cal.get("options", {}).get("mode"),
                cal.get("status"),
                "; ".join(
                    f"{n} · {e}" for n, e in result.get("monitor_warnings", {}).items()
                ),
                ", ".join(n.get("ip", "") for n in m.get("nodes", [])),
                t.get("execution_mode", "time"),
                t.get("operation_count"),
                t.get("repetitions", 1),
                (m.get("batch") or {}).get("id"),
                (m.get("batch") or {}).get("repetition"),
                t.get("size_protocol"),
                t.get("access_order"),
                t.get("dataset_passes"),
                t.get("coverage_seed"),
                ", ".join(map(str, t.get("dataset_sizes", []))),
                " | ".join(result.get("instrumentation_notes", [])),
                " | ".join(
                    f"{n} · {e}" for n, e in result.get("load_warnings", {}).items()
                ),
                t.get("strict_research"),
                t.get("attempt", 1),
                t.get("retry_of"),
                cal.get("result", {}).get("verified_load_threads"),
                cal.get("result", {}).get("verified_benchmark_threads"),
                ", ".join(
                    m.get("failure_diagnostics", {})
                    .get("driver", {})
                    .get("exceptions", [])
                ),
            ]
        )
        for phase, v in result.get("phases", {}).items():
            phases.append(
                [
                    ref,
                    rid,
                    phase,
                    v.get("intervals"),
                    v.get("ops_mean"),
                    v.get("ops_min"),
                    v.get("errors"),
                    *[v.get(k) for k in latency],
                    *[v.get(k) for k in COST_FIELDS],
                ]
            )
        for phase, group in result.get("resources", {}).items():
            for node, v in group.items():
                hosts.append(
                    [
                        ref,
                        rid,
                        phase,
                        node,
                        nodes.get(node),
                        v.get("interface"),
                        v.get("samples"),
                        v.get("seconds"),
                        *[v.get(k) for k in resources],
                        v.get("rx_bytes"),
                        v.get("tx_bytes"),
                        v.get("logical_cpus"),
                        v.get("cpu_seconds"),
                    ]
                )
    yield (
        "Runs",
        [
            "Started (UTC)",
            "Database",
            "Kind",
            "Status",
            "Elapsed (s)",
            "Note",
            "Workload",
            "Distribution",
            *[k + " (%)" for k in OPERATIONS],
            "Max scan length",
            "GB",
            "RF",
            "Consistency",
            "Compression",
            "Thread mode",
            "Load threads",
            "Benchmark threads",
            "Target ops/s",
            "Cold start",
            "Warmup (s)",
            "Baseline (s)",
            "Topology",
            "After (s)",
            "Latency mode",
            "Host monitoring",
            "Calibration mode",
            "Calibration status",
            "Monitoring warnings",
            "Starting node IPs",
            "Execution mode",
            "Operation limit",
            "Repetitions per target",
            "Series",
            "Repetition",
            "Size protocol",
            "Access order",
            "Dataset passes",
            "Seed",
            "Sizes (GB)",
            "Instrumentation notes",
            "Load warnings",
            "Strict research",
            "Attempt",
            "Previous run ID",
            "Verified Load threads",
            "Verified Benchmark threads",
            "Driver exceptions",
        ],
        runs,
    )
    yield (
        "Performance",
        [
            "Phase",
            "Intervals",
            "Mean ops/s",
            "Min ops/s",
            "Errors",
            *latency,
            *COST_FIELDS,
        ],
        phases,
    )
    yield (
        "Nodes",
        [
            "Phase",
            "Node",
            "IP",
            "Interface",
            "Samples",
            "Seconds",
            *resources,
            "rx_bytes",
            "tx_bytes",
            "logical_cpus",
            "cpu_seconds",
        ],
        hosts,
    )


def comparison(book, items, view, heading):
    """Use the same phase and statistics as the browser. Always export all source rows."""
    phase = view.get("phase") or (
        "observe"
        if all(m.get("kind") == "recording" for _, _, _, m in items)
        else "before"
    )
    if phase not in (
        "load",
        "before",
        "transition",
        "after",
        "observe",
        "warmup",
        "startup",
    ):
        raise LabError("Unknown comparison phase.")
    peak = view.get("stat") == "peak"
    node = view.get("node")
    latency = "worst" if peak else "median"
    stat = "peak" if peak else "mean"
    performance = []
    hosts = {}
    for ref, _, _, m in items:
        result = m.get("result", {})
        p = result.get("phases", {}).get(phase, {})
        performance.append(
            [
                ref,
                p.get("ops_mean"),
                *[p.get(f"{op}_p99_{latency}_ms") for op in OPERATIONS],
            ]
        )
        names = {
            n["name"]: n.get("ip") or n["name"]
            for n in [*m.get("nodes", []), m.get("peer") or {}]
            if n.get("name")
        }
        for name, v in result.get("resources", {}).get(phase, {}).items():
            ip = names.get(name, name)
            if not node or ip == node:
                hosts.setdefault(ip, {})[ref] = [
                    v.get(f"{k}_{stat}")
                    for k in (
                        "cpu_pct",
                        "ram_pct",
                        "ram_used_mib",
                        "rx_mbps",
                        "tx_mbps",
                    )
                ]
    host_rows = [
        [f"{ref} · {ip}", *data.get(ref, [None] * 5)]
        for ip, data in hosts.items()
        for ref, _, _, _ in items
    ]
    if not hosts and not any(r[1] is not None for r in performance):
        return
    sheet = book.add_worksheet("Comparison")
    sheet.set_tab_color("#007461")
    sheet.hide_gridlines(2)
    sheet.set_column(0, 0, 26)
    sheet.set_column(1, 6, 22)
    sheet.freeze_panes(2, 1)
    sheet.merge_range(
        0,
        0,
        0,
        6,
        f"DBMetron   /   {phase}   /   {stat} host metrics   /   {latency} interval p99 (ms)",
        heading,
    )
    sheet.set_row(0, 28)
    colors = ["#007461", "#345DCA", "#AA620D", "#854BA8", "#BA3A4A"]
    start = 1
    charts = []
    for headers, data, series in [
        (
            [
                "Run",
                "Mean ops/s",
                "Read p99",
                "Update p99",
                "Insert p99",
                "Scan p99",
                "RMW p99",
            ],
            performance,
            [("Throughput · ops/s", [1]), ("Interval p99 · ms", [2, 3, 4, 5, 6])],
        ),
        (
            [
                "Run · node",
                "CPU (%)",
                "RAM (%)",
                "RAM (MiB)",
                "RX (Mbit/s)",
                "TX (Mbit/s)",
            ],
            host_rows,
            [
                ("CPU · %", [1]),
                ("RAM · %", [2]),
                ("RAM · MiB", [3]),
                ("Network · Mbit/s", [4, 5]),
            ],
        ),
    ]:
        if not data or not any(v is not None for row in data for v in row[1:]):
            continue
        sheet.write_row(start, 0, headers, heading)
        for i, row in enumerate(data, 1):
            sheet.write_row(start + i, 0, row)
        for title, cols in series:
            available = [c for c in cols if any(r[c] is not None for r in data)]
            if not available:
                continue
            chart = book.add_chart({"type": "column"})
            for index, col in enumerate(available):
                chart.add_series(
                    {
                        "name": headers[col],
                        "categories": [
                            "Comparison",
                            start + 1,
                            0,
                            start + len(data),
                            0,
                        ],
                        "values": [
                            "Comparison",
                            start + 1,
                            col,
                            start + len(data),
                            col,
                        ],
                        "categories_data": [r[0] for r in data],
                        "values_data": [r[col] for r in data],
                        "fill": {"color": colors[index]},
                        "border": {"none": True},
                    }
                )
            chart.set_title({"name": title, "name_font": {"size": 12}})
            chart.set_legend({"position": "bottom"})
            chart.set_y_axis({"min": 0})
            chart.set_size({"width": 506, "height": 300})
            charts.append(chart)
        start += len(data) + 2
    for i, chart in enumerate(charts):
        sheet.insert_chart(start + 16 * (i // 2), 0, chart, {"x_offset": 520 * (i % 2)})


def diagnostic_rows(items):
    for ref, rid, folder, meta in items:
        for phase, label in (
            ("load", "Load"),
            ("before", "Run"),
            ("transition", "Transition"),
            ("after", "After"),
        ):
            if phase in ("transition", "after") and phase not in meta.get(
                "result", {}
            ).get("resources", {}):
                continue
            data = diagnostics.saved(folder, phase)
            for ip, node in data["nodes"].items():
                for op, report in node["reports"].items():
                    for signal in report["signals"] or [{}]:
                        yield [
                            ref,
                            rid,
                            label,
                            ip,
                            op,
                            report["status"],
                            report["paired"],
                            report["slow"],
                            report["p99"],
                            report["ops"],
                            *(
                                signal.get(k)
                                for k in (
                                    "name",
                                    "rule",
                                    "hits",
                                    "slow",
                                    "other",
                                    "reference",
                                    "difference",
                                    "candidate",
                                )
                            ),
                        ]


def client_rows(items):
    """CPU and network of the machine that ran YCSB, with the assessment of each phase."""
    for ref, rid, _, meta in items:
        for phase, stats in meta.get("result", {}).get("client", {}).items():
            yield [
                ref,
                rid,
                phase,
                *(stats.get(k) for k in CLIENT_FIELDS),
                stats.get("assessment", {}).get("text"),
            ]


CLIENT_FIELDS = (
    "interface",
    "samples",
    "seconds",
    "logical_cpus",
    *[f"{key}_{stat}" for key in client.RATES for stat in ("mean", "peak")],
    "link_mbps",
    "rx_bytes",
    "tx_bytes",
)


def storage_rows(items):
    for ref, rid, _, m in items:
        found = m.get("result", {}).get("storage") or {}
        if not found:
            continue
        data = found.get("dataset") or {}
        nodes = {
            n["name"]: n.get("ip")
            for n in [*m.get("nodes", []), m.get("peer") or {}]
            if n.get("name")
        }
        sizes = [data.get(k) for k in ("target_gb", "loaded_gb", "inserted_gb")]
        for name, row in (found.get("nodes") or {"": {}}).items():
            yield [
                ref,
                rid,
                *sizes,
                name or None,
                nodes.get(name),
                *(
                    None if row.get(k) is None else round(row[k] / 1e9, 6)
                    for k in ("start", "free", "lowest", "total", "data")
                ),
                row.get("path"),
            ]


COMPARED = (
    "workload",
    "distribution",
    "gb",
    "rf",
    "cl",
    "nodes",
    "load_threads",
    "threads",
    "target",
    "warmup",
    "note",
)
COMPARED_HEADS = (
    "Workload",
    "Distribution",
    "Dataset (GB)",
    "RF",
    "Consistency",
    "Nodes",
    "Load threads",
    "Benchmark threads",
    "Target ops/s",
    "Warmup (s)",
    "Note",
)
ESTIMATE = ("n", "mean", "sd", "low", "high")
ESTIMATE_HEADS = ("N", "Mean", "Sample SD", "95% low", "95% high")


def compared(refs, found):
    """One block per comparison. Rows name the runs that they average."""
    for index, group in enumerate(found, 1):
        for r in group["rows"]:
            yield (
                [index, ", ".join(refs[rid] for rid in r["ids"])],
                [r.get(k) for k in COMPARED],
                r,
            )


def comparison_tabs(items):
    refs = {rid: ref for ref, rid, _, _ in items}
    runs = [dict(m, id=rid) for _, rid, _, m in items]
    rows = [
        [
            *lead,
            r["protocol"],
            r["seconds"],
            r["operations"],
            r["order"],
            *fixed,
            key,
            *(s.get(k) for k in ESTIMATE),
            r["deviation"].get(key),
        ]
        for lead, fixed, r in compared(refs, indicators.protocols(runs))
        for key, s in r["stats"].items()
    ]
    if rows:
        yield (
            "Protocol deviation",
            [
                "Comparison",
                "Runs",
                "Protocol",
                "Duration limit (s)",
                "Operation limit",
                "Access order",
                *COMPARED_HEADS,
                "Metric",
                *ESTIMATE_HEADS,
                "Deviation from first row (%)",
            ],
            rows,
        )
    rows = [
        [
            *lead,
            label,
            *fixed,
            *(s.get(k) for k in ESTIMATE),
            s.get("speedup"),
            s.get("efficiency_pct"),
        ]
        for lead, fixed, r in compared(refs, indicators.scaling(runs))
        for phase, label in (("before", "Run"), ("load", "Load"))
        if (s := r["phases"][phase])
    ]
    if rows:
        yield (
            "Scaling",
            [
                "Comparison",
                "Runs",
                "Phase",
                *COMPARED_HEADS,
                *("Ops/s " + h if h != "N" else h for h in ESTIMATE_HEADS),
                "Speedup",
                "Scaling efficiency (%)",
            ],
            rows,
        )


def write_sheets(book, items, view):
    heading = book.add_format(
        {
            "bold": True,
            "font_color": "white",
            "bg_color": "#13344D",
            "valign": "vcenter",
        }
    )
    number = book.add_format({"num_format": "#,##0.0000"})
    comparison(book, items, view, heading)
    tabs = list(summaries(items))
    for title, name, columns in (
        ("YCSB intervals", "series.csv", ycsb.COLUMNS),
        ("Host samples", "resources.csv", metrics.COLUMNS),
        ("Calibration", "calibration.csv", TRIALS),
    ):
        keys = [k for k in columns if k != "run_id"]
        tabs.append((title, keys, samples(items, name, keys)))
    stats = research.studies([dict(m, id=rid) for _, rid, _, m in items])
    if stats:
        rows = (
            [
                study["id"],
                point.get("target"),
                point.get("gb"),
                phase,
                host or "Benchmark",
                key,
                *(v.get(k) for k in ("n", "mean", "sd", "low", "high")),
            ]
            for study in stats
            for point in study["points"]
            for phase, field in (("Load", "load"), ("Run", "metrics"))
            for host, values in point[field].items()
            for key, v in values.items()
        )
        tabs.append(
            (
                "Repetitions",
                [
                    "Series",
                    "Target ops/s",
                    "Dataset (GB)",
                    "Phase",
                    "Scope",
                    "Metric",
                    "N",
                    "Mean",
                    "Sample SD",
                    "95% low",
                    "95% high",
                ],
                rows,
            )
        )
    tabs.extend(comparison_tabs(items))
    tabs.append(
        (
            "Storage",
            [
                "Dataset (GB)",
                "Loaded in this run (GB)",
                "Inserted during Run (GB)",
                "Node",
                "IP",
                "Free at start (GB)",
                "Free at end (GB)",
                "Lowest free (GB)",
                "Disk size (GB)",
                "Cassandra data on disk (GB)",
                "Filesystem",
            ],
            storage_rows(items),
        )
    )
    tabs.append(
        (
            "YCSB settings",
            ["Stage", "Setting", "Value"],
            (
                [ref, rid, stage, key, value]
                for ref, rid, _, m in items
                for stage, info in (m.get("ycsb") or {}).items()
                for key, value in (
                    *((k, v) for k, v in info.items() if k != "properties"),
                    *info["properties"].items(),
                )
            ),
        )
    )
    tabs.append(
        (
            "Bottleneck evidence",
            [
                "Phase",
                "Node IP",
                "p99 operation",
                "Finding",
                "Paired",
                "Slow",
                "Latency median (ms)",
                "Throughput median (ops/s)",
                "Signal",
                "Rule",
                "Slow hits",
                "Slow observed",
                "Reference hits",
                "Reference observed",
                "Difference (pp)",
                "Candidate",
            ],
            diagnostic_rows(items),
        )
    )
    if any(m.get("result", {}).get("client") for _, _, _, m in items):
        keys = [k for k in client.COLUMNS if k != "run_id"]
        tabs.append(
            (
                "YCSB machine",
                ["Phase", *CLIENT_FIELDS, "Assessment"],
                client_rows(items),
            )
        )
        tabs.append(("YCSB machine samples", keys, samples(items, "client.csv", keys)))
    for title, keys, rows in tabs:
        headers = (
            keys
            if title in ("Repetitions", "Protocol deviation", "Scaling")
            else ["Run", "Run ID", *keys]
        )
        index = 0

        def start(part):
            ws = book.add_worksheet(title if not part else f"{title} {part + 1}")
            ws.freeze_panes(1, 1)
            ws.set_tab_color(
                "#007461" if title in ("Runs", "Performance", "Nodes") else "#3667A4"
            )
            ws.set_row(0, 28)
            for col, key in enumerate(headers):
                width = {
                    "Run": 9,
                    "Run ID": 52,
                    "Note": 42,
                    "Started (UTC)": 32,
                    "Monitoring warnings": 45,
                }.get(key, max(18, len(key) + 5))
                ws.set_column(col, col, width)
            ws.write_row(0, 0, headers, heading)
            return ws

        sheet = start(0)
        for index, row in enumerate(rows, 1):
            pos = (index - 1) % (MAX_ROWS - 1) + 1
            if pos == 1 and index > 1:
                sheet.autofilter(0, 0, MAX_ROWS - 1, len(headers) - 1)
                sheet = start((index - 1) // (MAX_ROWS - 1))
            for col, cell in enumerate(row):
                if isinstance(cell, str):
                    sheet.write_string(pos, col, cell)
                elif cell is not None:
                    sheet.write(
                        pos,
                        col,
                        cell,
                        number
                        if isinstance(cell, float) and not cell.is_integer()
                        else None,
                    )
        if index:
            sheet.autofilter(0, 0, (index - 1) % (MAX_ROWS - 1) + 1, len(headers) - 1)

    size_charts(book, stats, heading)
    jmx_charts(book, items, view, heading)


def size_charts(book, studies, heading):
    """Use numeric GB values and preserve gaps when a host or metric is missing."""
    names = {
        "ops_mean": "Throughput (ops/s)",
        "duration_s": "Duration (s)",
        "elapsed_s": "Experiment time (s)",
        "coverage_pct": "Coverage (%)",
        "cpu_s_per_million": "CPU-s / 1M successful ops",
        "ops_per_core": "Ops/s per logical CPU",
        "bytes_per_op": "Network bytes / successful op",
        "disk_bytes_per_op": "Disk bytes / successful op",
        "steady_state_s": "Time to steady state (s)",
        "client_saturation_pct": "Client saturation (%)",
        "node_imbalance_pct": "Node imbalance, CPU (%)",
        "cpu_pct_mean": "CPU (%)",
        "ram_pct_mean": "RAM (%)",
        "ram_used_mib_mean": "RAM (MiB)",
        "rx_mbps_mean": "Network RX (Mbit/s)",
        "tx_mbps_mean": "Network TX (Mbit/s)",
        "disk_iops_mean": "Disk IOPS",
        "disk_await_ms_mean": "Disk await (ms)",
        "disk_util_pct_mean": "Disk utilization (%)",
        "disk_read_mb_s_mean": "Disk read (MB/s)",
        "disk_write_mb_s_mean": "Disk write (MB/s)",
        "storage_mib_end": "Live SSTables (MiB)",
        "storage_ram_pct_end": "SSTables / RAM (%)",
        "disk_free_gb_end": "Free disk (GB)",
        "compactions_total": "Compaction tasks",
        "compacted_mib_total": "Compacted (MiB)",
        "pending_compactions_mean": "Pending compactions",
        "gc_count_total": "JVM collections",
        "gc_ms_total": "JVM GC (ms)",
    }
    for op in OPERATIONS:
        for q, title in (("p95", "p95"), ("p99", "p99"), ("p999", "p99.9")):
            names[f"{op}_{q}_median_ms"] = f"{op.title()} median interval {title} (ms)"
    for index, study in enumerate(studies, 1):
        if study.get("axis") != "gb":
            continue
        for field, title in (("load", "Load"), ("metrics", "Run")):
            points = study["points"]
            if not any(point[field] for point in points):
                continue
            tab = f"Size {index} {title}"
            ws = book.add_worksheet(tab)
            ws.set_column(0, 0, 26)
            ws.set_column(1, 10, 21)
            ws.freeze_panes(1, 1)
            ws.write_row(0, 0, [title, study["id"]], heading)
            row = 2
            for key, caption in names.items():
                hosts = sorted(
                    {host for p in points for host, d in p[field].items() if key in d}
                )
                if not hosts:
                    continue
                axes = ["gb"]
                if key == "ops_mean" or "_p99_median_ms" in key:
                    axes.extend(
                        k
                        for k in ("dataset_ram_ratio", "storage_ram_ratio")
                        if any(k in p[field].get("", {}) for p in points)
                    )
                for axis in axes:
                    xlabel = {
                        "gb": "Dataset (GB)",
                        "dataset_ram_ratio": "Logical GB / RAM",
                        "storage_ram_ratio": "Live SSTables / RAM",
                    }[axis]
                    data = []
                    for point in points:
                        m = point[field]
                        x = (
                            point["gb"]
                            if axis == "gb"
                            else m.get("", {}).get(axis, {}).get("mean")
                        )
                        if x is None:
                            continue
                        data.append(
                            [x] + [m.get(h, {}).get(key, {}).get("mean") for h in hosts]
                        )
                    ws.write_row(row, 0, [caption, xlabel], heading)
                    row += 1
                    ws.write_row(
                        row, 0, [xlabel, *[h or "Workload" for h in hosts]], heading
                    )
                    data.sort(key=lambda r: r[0])
                    for j, values in enumerate(data, 1):
                        ws.write_row(row + j, 0, values)
                    chart = book.add_chart(
                        {"type": "scatter", "subtype": "straight_with_markers"}
                    )
                    for col, h in enumerate(hosts, 1):
                        chart.add_series(
                            {
                                "name": h or "Workload",
                                "categories": [tab, row + 1, 0, row + len(data), 0],
                                "values": [tab, row + 1, col, row + len(data), col],
                                "categories_data": [r[0] for r in data],
                                "values_data": [r[col] for r in data],
                            }
                        )
                    chart.set_title({"name": caption})
                    chart.set_x_axis({"name": xlabel, "min": 0})
                    chart.set_y_axis({"min": 0})
                    chart.set_size({"width": 550, "height": 280})
                    ws.insert_chart(row, len(hosts) + 2, chart)
                    row += max(16, len(data) + 2)


JMX_TITLES = {
    "heap_used_mib": "Heap used (MiB)",
    "heap_max_mib": "Maximum heap (MiB)",
    "heap_initial_mib": "Initial heap (MiB)",
    "heap_committed_mib": "Committed heap (MiB)",
    "heap_pct": "Heap used (%)",
    "gc_count": "JVM collections per interval",
    "gc_ms": "JVM collection time per interval (ms)",
    "pending_compactions": "Pending compactions",
    "compactions": "Completed compaction tasks per interval",
    "compacted_mib": "Compacted per interval (MiB)",
    "storage_mib": "Live SSTables (MiB)",
    "storage_ram_pct": "Live SSTables / RAM (%)",
}


def jmx_charts(book, items, view, heading):
    """Align the same IP in different trials on independent numeric time axes."""
    indices = [1 + research.TIMELINE.index(k) for k in metrics.JMX]
    colors = ["#007461", "#345DCA", "#AA620D", "#854BA8", "#BA3A4A"]
    selected_ip = view.get("node")
    for phase, label in (
        ("load", "Load"),
        ("before", "Run"),
        ("transition", "Transition"),
        ("after", "After"),
    ):
        source = None
        part = pos = 0
        groups = {}
        for ref, _, folder, meta in items:
            if phase in ("transition", "after") and phase not in meta.get(
                "result", {}
            ).get("resources", {}):
                continue
            data = research.trends(folder / "resources.csv", phase, True)
            for ip, rows in data.items():
                if selected_ip and selected_ip != ip:
                    continue
                points = [[r[0], *(r[i] for i in indices)] for r in rows]
                if not any(v is not None for r in points for v in r[1:]):
                    continue
                # One continuous source range per run and node, even across sheet splits.
                if source is None or pos + len(points) > MAX_ROWS:
                    part += 1
                    source = book.add_worksheet(
                        f"JMX {label} data" + (f" {part}" if part > 1 else "")
                    )
                    source.freeze_panes(1, 2)
                    source.set_column(0, 0, 9)
                    source.set_column(1, 2, 20)
                    source.set_column(3, 2 + len(metrics.JMX), 44)
                    source.set_row(0, 35)
                    source.write_row(
                        0,
                        0,
                        [
                            "Run",
                            "Node IP",
                            "Phase seconds",
                            *(JMX_TITLES[k] for k in metrics.JMX),
                        ],
                        heading,
                    )
                    pos = 1
                first = pos
                for point in points:
                    source.write_row(pos, 0, [ref, ip, *point])
                    pos += 1
                groups.setdefault(ip, []).append((ref, source.name, first, points))
        if not groups:
            continue
        plots = book.add_worksheet("JMX " + label)
        plots.set_tab_color("#007461")
        plots.hide_gridlines(2)
        plots.set_column(0, 13, 11)
        plots.freeze_panes(2, 0)
        plots.merge_range(
            0, 0, 0, 13, f"Cassandra JMX  /  {label}  /  Time from phase start", heading
        )
        plots.set_row(0, 28)
        plots.merge_range(
            1,
            0,
            1,
            13,
            "Each series represents a run from Runs. Up to 1,200 readings per series. See Host samples for full data. Gaps indicate missing values.",
        )
        top = 3
        for ip, entries in groups.items():
            plots.merge_range(top, 0, top, 13, f"{ip}   /   {label}", heading)
            plots.set_row(top, 23)
            top += 1
            count = 0
            for offset, key in enumerate(metrics.JMX, 1):
                available = [
                    e for e in entries if any(p[offset] is not None for p in e[3])
                ]
                # Excel allows at most 255 series per chart.
                for start in range(0, len(available), 255):
                    chart = book.add_chart(
                        {"type": "scatter", "subtype": "straight_with_markers"}
                    )
                    for ref, tab, first, points in available[start : start + 255]:
                        last = first + len(points) - 1
                        color = colors[(int(ref[1:]) - 1) % len(colors)]
                        chart.add_series(
                            {
                                "name": ref,
                                "categories": [tab, first, 2, last, 2],
                                "values": [tab, first, 2 + offset, last, 2 + offset],
                                "categories_data": [p[0] for p in points],
                                "values_data": [p[offset] for p in points],
                                "line": {"color": color, "width": 1.5},
                                "marker": {
                                    "type": "circle",
                                    "size": 3,
                                    "fill": {"color": color},
                                    "border": {"color": color},
                                },
                            }
                        )
                    chart.show_blanks_as("gap")
                    chart.set_title(
                        {"name": f"{ip} · {JMX_TITLES[key]}", "name_font": {"size": 11}}
                    )
                    chart.set_x_axis({"name": "Seconds from phase start", "min": 0})
                    chart.set_y_axis({"min": 0})
                    chart.set_legend({"position": "bottom"})
                    chart.set_size({"width": 545, "height": 292})
                    plots.insert_chart(
                        top + 16 * (count // 2),
                        0,
                        chart,
                        {"x_offset": 560 * (count % 2)},
                    )
                    count += 1
            top += 16 * ((count + 1) // 2) + 1


def workbook(root, ids, view=None):
    items = list(selected(root, ids))
    output = SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b")
    try:
        with TemporaryDirectory() as temp:
            with Workbook(
                output,
                {
                    "constant_memory": True,
                    "tmpdir": temp,
                    "strings_to_formulas": False,
                    "strings_to_urls": False,
                },
            ) as book:
                write_sheets(book, items, view or {})
        output.seek(0)
        return output
    except BaseException:
        output.close()
        raise
