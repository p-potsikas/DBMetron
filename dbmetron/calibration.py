"""Independent load and benchmark sweeps using disposable Cassandra tables."""

import csv
import math
import re
import secrets
import statistics
import time
from datetime import datetime

from . import __version__, environment
from .adapters import IP_ADAPTERS
from .adapters.cassandra_ip import session
from .experiment import utc
from .job import JOB, Cancelled
from .settings import LabError, integer, write_json
from .timing import RunTimer
from .workloads import ycsb

DEFAULTS = dict(
    threads=[2**n for n in range(13)],
    mode="standard",
    seconds=30,
    repeats=5,
    timeout_minutes=60,
    saturation_pct=3,
)
MODES = {"fast": 15, "standard": 30, "research": 60}
PATIENCE = 3


class BudgetExpired(LabError):
    """Stop the complete sweep, even if an earlier count was eligible."""


def remaining(deadline):
    JOB.checkpoint()
    left = deadline - time.monotonic()
    if left <= 0:
        raise BudgetExpired("Total calibration timeout reached.")
    return left


def validate(store, data):
    if store.db.key != "cassandra" or data.get("confirm_calibration") is not True:
        raise LabError("Confirm a Cassandra thread calibration first.")
    if data.get("action", "none") != "none":
        raise LabError("Choose a fixed topology for calibration.")
    t = store.test(data)
    return {**t, "target": 0}, settings(data.get("calibration"), gb=t.get("gb", 1))


def settings(options, automatic=False, *, gb=1):
    if not isinstance(options, dict):
        raise LabError("Review calibration settings.")
    mode = options.get("mode", "legacy" if "records" in options else "standard")
    if "mode" in options and (not isinstance(mode, str) or mode not in MODES):
        raise LabError("Choose Fast, Standard or Research calibration.")
    raw = options.get("threads", DEFAULTS["threads"])
    if not isinstance(raw, list) or not 2 <= len(raw) <= 13:
        raise LabError("Enter 2 to 13 thread counts.")
    counts = sorted(integer(n, 1, 4096, "Thread count") for n in raw)
    if len(set(counts)) != len(counts):
        raise LabError("Each thread count must be different.")
    repeats = integer(options.get("repeats", 5), 1, 5, "Repetitions")
    if automatic and repeats != 5:
        raise LabError("Experiments require five samples per count.")
    if mode == "legacy":
        records = integer(options["records"], 1000, 10_000_000, "Sample records")
    else:
        records = {"fast": 100000, "standard": gb * 100000, "research": gb * 1000000}[
            mode
        ]
    if records < counts[-1]:
        raise LabError("Choose at least one load record per thread.")
    pct = str(options.get("saturation_pct", 3))
    if not re.fullmatch(r"[0-9]{1,3}(?:\.[0-9])?", pct) or not 0.1 <= float(pct) <= 100:
        raise LabError(
            "Enter a saturation percentage between 0.1 and 100 with at most one decimal place."
        )
    lo, hi = (60, 120) if mode == "research" else (5, 600)
    seconds = integer(
        options.get("seconds", MODES.get(mode, 30)), lo, hi, "Benchmark duration"
    )
    return dict(
        mode=mode,
        threads=counts,
        records=records,
        seconds=seconds,
        repeats=repeats,
        timeout_minutes=integer(
            options.get("timeout_minutes", 60),
            1,
            10080,
            "Total calibration timeout (minutes)",
        ),
        saturation_pct=float(pct),
    )


def result(output, code, load, options):
    stats = {}
    for line in output.splitlines():
        if line.startswith("[") and "], " in line:
            parts = line[1:].split("], ", 1)
            key, sep, value = parts[1].partition(", ")
            if sep:
                stats.setdefault(parts[0], {})[key] = value.strip()
    try:
        overall = stats["OVERALL"]
        speed = float(overall["Throughput(ops/sec)"])
        elapsed = float(overall["RunTime(ms)"]) / 1000
        count = 0
        latencies = []
        for op in (
            ("INSERT",)
            if load
            else ("READ", "UPDATE", "INSERT", "SCAN", "READ-MODIFY-WRITE")
        ):
            if op not in stats:
                continue
            group = stats[op]
            n = int(group["Operations"])
            if op == "READ-MODIFY-WRITE":
                # CoreWorkload reports two component calls and one composite latency
                # for each transaction. Only the component calls have return codes.
                if any(int(stats[k]["Operations"]) < n for k in ("READ", "UPDATE")):
                    raise ValueError()
                count -= n
            else:
                if n != int(group.get("Return=OK", "0")):
                    raise ValueError()
                count += n
            if n:
                latencies.append(float(group["99thPercentileLatency(us)"]) / 1000)
        if (
            code
            or not count
            or not math.isfinite(speed)
            or speed <= 0
            or not math.isfinite(elapsed)
            or any(not math.isfinite(p) or p < 0 for p in latencies)
            or any(
                ("FAILED" in k and int(g.get("Operations", "0")))
                or any(
                    f.startswith("Return=") and f != "Return=OK" and int(v)
                    for f, v in g.items()
                )
                for k, g in stats.items()
            )
            or (load and count != options.get("insertcount", options["records"]))
            or (not load and elapsed < options["seconds"] * 0.95)
            or abs(speed * elapsed - count) > max(1, count * 0.001)
        ):
            raise ValueError()
        return dict(
            ok=True,
            ops=round(speed, 3),
            p99_ms=max(latencies),
            operations=count,
            elapsed_s=elapsed,
        )
    except (ValueError, KeyError, OverflowError):
        return dict(ok=False, reason="YCSB errors or incomplete trial")


def trial(db, nodes, test, options, load, log):
    deadline = options["deadline"]
    remaining(deadline)
    trial_end = min(
        deadline, time.monotonic() + (1800 if load else options["seconds"] + 120)
    )
    p = ycsb.spawn(db, nodes, test, load, calibration=options)
    stats = []
    try:
        with ycsb.lines(p, deadline=trial_end) as stream:
            for line in stream:
                log.write(line)
                log.flush()
                if line.startswith("[") and "], " in line:
                    stats.append(line)
            return result("".join(stats), p.wait(), load, options)
    except TimeoutError:
        remaining(deadline)
        return dict(ok=False, reason="Trial timed out")


def stop_reason(scores, counts, saturation_pct=3):
    """Compare successive medians against the last meaningful improvement."""
    by_count = {x["threads"]: x["ops"] for x in scores}
    reference = 0
    stale = 0
    for n in counts:
        if n not in by_count:
            return f"Stopped at {n} threads after an unsuccessful trial."
        if by_count[n] * 100 >= reference * (100 + saturation_pct):
            reference = by_count[n]
            stale = 0
        else:
            stale += 1
        if stale >= PATIENCE:
            return f"Saturation at {n} threads · {PATIENCE} steps without a {saturation_pct:g}% gain."
    return ""


def rank(rows, options, phase, *, partial=False):
    scores = []
    for n in options["threads"]:
        group = [r for r in rows if r["phase"] == phase and r["threads"] == n]
        if partial:
            # An interrupted sample has no measurement. A real failure still disqualifies its count.
            group = [r for r in group if r.get("reason") != "Total calibration timeout"]
        if (
            group
            and (partial or len(group) == options["repeats"])
            and all(r["ok"] for r in group)
        ):
            scores.append(
                dict(
                    threads=n,
                    samples=len(group),
                    ops=statistics.median(r["ops"] for r in group),
                    p99_ms=max(r["p99_ms"] for r in group),
                )
            )
    return sorted(scores, key=lambda r: (-r["ops"], r["threads"]))


def selection(scores, test):
    selected = {}
    for phase, key in (("load", "load_threads"), ("benchmark", "threads")):
        ranked = scores.get(phase, [])
        if ranked:
            selected[phase] = dict(**ranked[0], source="measured")
        else:
            selected[phase] = dict(threads=test[key], source="configured", samples=0)
    return selected


def run(store, t, opts, parent=None):
    if "records" not in opts:
        opts = settings(opts, automatic=parent is not None, gb=t.get("gb", 1))
    started = time.monotonic()
    deadline = started + 60 * opts.get("timeout_minutes", 60)
    saturation = opts.get("saturation_pct", 3)
    research = opts.get("mode") == "research"
    automatic = parent is not None
    if not automatic:
        JOB.kind = "calibration"
        JOB.timer = RunTimer()
    JOB.phase = "prepare"
    db = IP_ADAPTERS["cassandra"]
    nodes = [dict(store.node(name)) for name in store.state()["active"]]
    for n in nodes:
        n.setdefault("port", 9042)
    keyspace = "dbmetron_tune_" + secrets.token_hex(10)
    test = {**t, "target": 0, "keyspace": keyspace}
    run_id = f"{datetime.now():%Y%m%d-%H%M%S-%f}_cassandra_calibration"
    if automatic:
        run_id = parent["id"]
    out = store.runs / run_id
    if not automatic:
        out.mkdir()
    JOB.run_id = run_id
    rows = []
    scores = {}
    stops = {}
    meta = dict(
        id=run_id,
        engine=db.key,
        kind="calibration",
        dbmetron_version=__version__,
        database=db.label,
        started=utc(),
        connection_mode=store.mode,
        nodes=[environment.public_fields(n) for n in nodes],
        test=test,
        options=opts,
        result=dict(trials=rows, scores=scores, stops=stops),
        policy=dict(minimum_gain=saturation / 100, patience=PATIENCE),
        status="running",
        complete=False,
        cleanup="not created",
    )

    if automatic:
        parent["calibration"] = meta
    log_name = "calibration.log" if automatic else "ycsb.log"

    def publish():
        meta["elapsed_s"] = round(time.monotonic() - started, 3)
        JOB.calibration = dict(
            status=meta["status"],
            elapsed_s=meta["elapsed_s"],
            active=[n["name"] for n in nodes],
            profile=store.config().get("profile"),
            options=opts,
            automatic=automatic,
            stops=stops.copy(),
            trials=list(rows),
            scores=scores.copy(),
            selection=meta["result"].get("selection"),
            complete=meta["complete"],
            gb=t.get("gb"),
            workload=t["workload"],
            distribution=t["distribution"],
            mix=t.get("mix"),
            maxscanlength=t.get("maxscanlength"),
            rf=t["rf"],
            cl=t["cl"],
            compression=t["compression"],
        )
        write_json(out / "run.json", parent if automatic else meta)

    JOB.calibration_deadline = deadline
    try:
        publish()
        JOB.say(
            f"{opts.get('mode', 'legacy').title()} calibration · {opts['records']:,} records · {opts.get('timeout_minutes', 60)} min limit · {saturation:g}% minimum gain"
        )
        ycsb.preflight(db)
        if store.mode == "ip":
            db.preflight(nodes, test, None)
        else:
            db.identify(nodes)
            store.db.preflight(nodes, t, store.db.status(nodes[0]))
        remaining(deadline)
        with (
            session(nodes[0]) as conn,
            (out / log_name).open("w", encoding="utf-8") as log,
        ):

            def execute(sql):
                try:
                    conn.execute(sql, timeout=min(120, remaining(deadline)))
                except Exception:
                    remaining(deadline)
                    raise

            # A CREATE timeout can leave the outcome unknown. Never drop a keyspace
            # unless Cassandra confirmed that this job created it.
            meta["cleanup"] = "creation unconfirmed"
            execute(
                f"CREATE KEYSPACE {keyspace} WITH replication = {{'class':'SimpleStrategy','replication_factor':{t['rf']}}}"
            )
            meta["cleanup"] = "pending"
            JOB.say("Temporary keyspace • " + keyspace)
            try:
                fields = ", ".join(f"field{i} varchar" for i in range(10))
                compression = (
                    "{'class':'LZ4Compressor'}"
                    if t["compression"]
                    else "{'enabled':'false'}"
                )

                def create_table(table):
                    execute(
                        f"CREATE TABLE {keyspace}.{table} (y_id varchar PRIMARY KEY, {fields}) WITH compression = {compression}"
                    )

                def sample(phase, n, repeat, table, **portion):
                    remaining(deadline)
                    JOB.say(
                        f"{phase.title()} · {n} threads · repetition {repeat}/{opts['repeats']}"
                        if phase != "fill"
                        else "Completing the shared Research dataset"
                    )
                    log.write(f"\n--- {phase} {n} threads, repetition {repeat} ---\n")
                    if phase in ("load", "benchmark"):
                        JOB.progress = dict(JOB.progress, trial_phase=phase, threads=n)
                    row = dict(
                        phase=phase,
                        threads=n,
                        repetition=repeat,
                        table=table,
                        **portion,
                    )
                    try:
                        result_row = trial(
                            db,
                            nodes,
                            {**test, "threads": n, "load_threads": n},
                            {**opts, "table": table, "deadline": deadline, **portion},
                            phase != "benchmark",
                            log,
                        )
                        remaining(deadline)
                    except BudgetExpired:
                        rows.append(
                            dict(**row, ok=False, reason="Total calibration timeout")
                        )
                        raise
                    rows.append(dict(**row, **result_row))
                    return result_row["ok"]

                tables = {}
                counts = opts["threads"]
                total = len(counts) * opts["repeats"]
                inserted = 0
                shared = "research_data"
                if research:
                    create_table(shared)
                for phase in ("load", "benchmark"):
                    JOB.phase = "tune_" + phase
                    load = phase == "load"
                    span = 25 if automatic else 49
                    offset = 0 if load else span
                    width = span / total
                    for i, n in enumerate(counts):
                        for repeat in range(1, opts["repeats"] + 1):
                            remaining(deadline)
                            index = i * opts["repeats"] + repeat - 1
                            start = offset + width * index
                            portion = {}
                            if load and research:
                                table = shared
                                # Cumulative integer boundaries cover the full key range
                                # even when records are not divisible by the trial count.
                                end = opts["records"] * (index + 1) // total
                                portion = dict(
                                    insertstart=inserted, insertcount=end - inserted
                                )
                            elif load:
                                table = f"trial_{repeat}_{n}"
                                create_table(table)
                            else:
                                table = tables[scores["load"][0]["threads"]]
                            JOB.step(
                                f"Calibrating {phase} · {n} threads · sample {repeat}/{opts['repeats']}",
                                start,
                                start + width,
                                portion.get("insertcount", opts["records"])
                                if load
                                else opts["seconds"],
                                "records" if load else "seconds",
                            )
                            ok = sample(phase, n, repeat, table, **portion)
                            if ok and load:
                                tables[n] = table
                                inserted += portion.get("insertcount", 0)
                            scores[phase] = rank(rows, opts, phase)
                            publish()
                            if not ok:
                                break
                        reason = stop_reason(scores[phase], counts[: i + 1], saturation)
                        if reason:
                            stops[phase] = dict(reason=reason, skipped=counts[i + 1 :])
                            JOB.say(phase.title() + " · " + reason)
                            publish()
                            break
                    if not scores[phase]:
                        raise LabError(
                            f"No {phase} count completed all repetitions successfully. Check {log_name}."
                        )
                    best = scores[phase][0]["threads"]
                    JOB.say(f"Best {phase} · {best} threads")
                    if load and research and inserted < opts["records"]:
                        rest = opts["records"] - inserted
                        JOB.step(
                            "Completing Research dataset",
                            span * inserted / opts["records"],
                            span,
                            rest,
                            "records",
                        )
                        if not sample(
                            "fill",
                            best,
                            0,
                            shared,
                            insertstart=inserted,
                            insertcount=rest,
                        ):
                            raise LabError(
                                "Could not complete the shared Research dataset."
                            )
                    publish()
                remaining(deadline)
                meta["sweeps_complete"] = True
            finally:
                meta["sweep_elapsed_s"] = round(time.monotonic() - started, 3)
                JOB.calibration_deadline = None
                position = (
                    (50 if automatic else 98)
                    if meta.get("sweeps_complete")
                    else (JOB.progress or {}).get("percent", 0)
                )
                JOB.step("Removing calibration data", position, position)
                try:
                    conn.execute(f"DROP KEYSPACE {keyspace}", timeout=120)
                    meta["cleanup"] = "removed"
                except Exception:
                    meta["cleanup"] = "check " + keyspace
                    JOB.say("Check temporary keyspace cleanup • " + keyspace)
                    raise
        JOB.checkpoint()
        meta.update(status="done", complete=True)
        meta["result"]["selection"] = selection(scores, t)
    except BudgetExpired:
        JOB.checkpoint()
        if meta["cleanup"] not in ("not created", "removed"):
            meta.update(
                status="error", error="Could not confirm calibration keyspace cleanup."
            )
            raise LabError(meta["error"]) from None
        for phase in ("load", "benchmark"):
            scores[phase] = rank(rows, opts, phase, partial=True)
        chosen = selection(scores, t)
        meta.update(status="timed_out")
        meta["result"]["selection"] = chosen
        JOB.say("Calibration time limit reached. Retaining completed measurements.")
        for phase, item in chosen.items():
            source = (
                f"{item['samples']} successful samples"
                if item["source"] == "measured"
                else "configured fallback, no eligible samples"
            )
            JOB.say(f"{phase.title()} · {item['threads']} threads · {source}")
        position = (JOB.progress or {}).get("percent", 0)
        JOB.step("Time limit reached · using available results", position, position)
    except Cancelled:
        meta.update(status="cancelled")
        raise
    except Exception as exc:
        meta.update(status="error", error=str(exc))
        raise
    finally:
        JOB.calibration_deadline = None
        meta["finished"] = utc()
        with (out / "calibration.csv").open("w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(
                file,
                fieldnames=(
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
                    "reason",
                ),
            )
            writer.writeheader()
            writer.writerows(rows)
        publish()
    chosen = meta["result"]["selection"]
    return {
        "load_threads": chosen["load"]["threads"],
        "threads": chosen["benchmark"]["threads"],
    }
