"""Per-trial monitoring evidence. No credentials, remote shell output or repair actions."""

import csv
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from . import __version__, access, provision
from .job import JOB
from .settings import LabError, write_json

REPORT = "monitoring_validation.json"
PUBLIC = (
    "name",
    "ip",
    "database",
    "kind",
    "os",
    "python",
    "version",
    "java",
    "jmx_host_id",
    "data_free_bytes",
    "status",
    "checks",
    "sample",
    "missing",
    "detail",
    "problems",
    "passed",
)


def record(out, meta, report, stage, rows):
    passed = bool(rows) and all(row["passed"] for row in rows)
    report["stages"].append(
        dict(
            stage=stage,
            checked_at=datetime.now(timezone.utc).isoformat(),
            passed=passed,
            nodes=rows,
        )
    )
    report["passed"] = report["passed"] and passed
    failures = [
        row["name"] + " (" + ", ".join(row["problems"]) + ")"
        for row in rows
        if not row["passed"]
    ]
    report["failures"].extend(f"{stage} · {f}" for f in failures)
    write_json(out / REPORT, report)
    meta["result"]["monitoring_validation"] = {
        key: report[key] for key in ("strict", "passed", "failures")
    }
    write_json(out / "run.json", meta)
    if not passed:
        message = f"Monitoring check failed at {stage}: " + (
            ", ".join(failures) or "No active nodes"
        )
        JOB.say(message)
        if report["strict"]:
            raise LabError(
                "Strict Research Mode · "
                + message
                + ". See monitoring_validation.json."
            )


def check(store, nodes, meta, out, stage="preflight", report=None):
    if report is None:
        report = dict(
            run_id=meta["id"],
            dbmetron_version=__version__,
            strict=meta["test"].get("strict_research", False),
            passed=True,
            failures=[],
            stages=[],
            endpoint="127.0.0.1:7199",
        )
    keyspace = (
        "system"
        if stage
        in (
            "preflight",
            "after cleaning",
            "after calibration",
            "calibration capacity",
        )
        else meta["test"].get("keyspace") or "ycsb"
    )

    def probe(n):
        node = dict(n, _benchmark_keyspace=keyspace)
        try:
            if not meta["measurement"]["host_monitoring"]:
                row = provision.evaluate(
                    node,
                    dict(
                        name=n["name"],
                        ip=n["ip"],
                        ssh=False,
                        status="SSH disabled",
                        detail="Configure SSH monitoring for every node.",
                    ),
                    {},
                    {},
                    {},
                )
            else:
                row = provision.verify(
                    node, store.db.container, provision.inspect(node)
                )
            if (
                row.get("kind") == "docker"
                and not store.db.container
                and row.get("sample")
            ):
                n["_probe_container"] = row["container_id"]
            return dict(
                {k: row[k] for k in PUBLIC if k in row},
                table="system.local"
                if keyspace == "system"
                else keyspace + ".usertable",
                expected_host_id=node.get("host_id"),
            )
        except Exception:
            return dict(
                name=n["name"],
                ip=n["ip"],
                passed=False,
                problems=["Probe unavailable"],
                status="Check failed",
            )

    JOB.say("Checking monitoring · " + stage)
    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(access.inherit(probe), nodes))
    seen = set()
    for row in rows:
        identity = row.get("jmx_host_id")
        if identity and identity in seen:
            row.update(passed=False)
            row["problems"].append("Duplicate Cassandra identity")
            row["checks"]["Cassandra"] = False
        seen.add(identity)
    record(out, meta, report, stage, rows)
    return report


def coverage(out, meta, report, phase):
    """Check actual samples too. Idle disks may legitimately lack a latency value."""
    required = set().union(*provision.GROUPS.values())
    counts = {n["name"]: 0 for n in meta["nodes"]}
    problems = {name: set() for name in counts}
    with (out / "resources.csv").open(newline="", encoding="utf-8") as file:
        for sample in csv.DictReader(file):
            name = sample["node"]
            if sample["phase"] == phase and name in counts:
                counts[name] += 1
                problems[name].update(k for k in required if not sample.get(k))
    rows = []
    warnings = meta["result"].get(
        "load_warnings" if phase == "load" else "monitor_warnings", {}
    )
    for name, count in counts.items():
        if not count:
            problems[name].add("No samples")
        if name in warnings:
            problems[name].add("Probe interrupted")
        rows.append(
            dict(
                name=name,
                samples=count,
                problems=sorted(problems[name]),
                passed=not problems[name],
            )
        )
    record(
        out, meta, report, "Load samples" if phase == "load" else "Run samples", rows
    )
