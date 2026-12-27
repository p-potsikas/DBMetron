"""Independent load and benchmark sweeps using disposable Cassandra tables."""

import csv
import math
import re
import secrets
import statistics
import time
from datetime import datetime

from . import __version__, environment, reliability, validation
from .adapters import IP_ADAPTERS
from .adapters.cassandra_ip import session, snapshot_option
from .errorlog import ErrorLog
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
CHECKS = {"load": "stability", "benchmark": "benchmark_stability"}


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
    strict = data.get("strict_research", False)
    if type(strict) is not bool:
        raise LabError("Strict Research Mode must be true or false.")
    return {**t, "target": 0, "strict_research": strict}, settings(
        data.get("calibration"), gb=t.get("gb", 1)
    )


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
    sustainable = options.get("sustainable", False)
    if type(sustainable) is not bool:
        raise LabError("Sustainable calibration must be true or false.")
    return dict(
        sustainable=sustainable,
        stability_seconds=integer(
            options.get("stability_seconds", 60), 15, 300, "Stability duration"
        ),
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


def stability(row, intervals, options):
    """Exclude partial tails. Detect sustained decay relative to the initial write rate."""
    if not row["ok"]:
        return row
    full_dataset = options.get(
        "full_dataset", options["records"] == options.get("dataset_records")
    )
    if row["elapsed_s"] < options["stability_seconds"] and not full_dataset:
        return dict(row, ok=False, reason="Too short to verify sustained throughput")
    if intervals and (
        min(intervals) <= 0 or not all(math.isfinite(v) for v in intervals)
    ):
        return dict(row, ok=False, reason="Stalled or invalid throughput interval")
    if len(intervals) >= 3:
        if len(intervals) >= 4:
            intervals = intervals[1:]
        n = max(1, len(intervals) // 3)
        first = statistics.median(intervals[:n])
        last = statistics.median(intervals[-n:])
        row.update(early_ops=round(first, 2), late_ops=round(last, 2))
        if last < 0.8 * first:
            row.update(
                ok=False,
                reason="Late throughput below 80% of initial rate",
            )
    elif not full_dataset:
        row.update(ok=False, reason="Insufficient full intervals")
    return row


def trial(db, nodes, test, options, load, log):
    deadline = options["deadline"]
    remaining(deadline)
    trial_end = min(
        deadline, time.monotonic() + (1800 if load else options["seconds"] + 120)
    )
    p = ycsb.spawn(db, nodes, test, load, calibration=options)
    stats = []
    intervals = []
    exceptions = set()
    previous = 0
    try:
        with ycsb.lines(p, deadline=trial_end) as stream:
            for line in stream:
                log.write(line)
                if line.startswith("DBMETRON_DRIVER "):
                    exceptions.update(re.findall(r"\b\w+(?:Exception|Error)\b", line))
                log.flush()
                if options.get("stability_trial") and (
                    match := ycsb.STATUS.match(line)
                ):
                    sec = int(match[1])
                    if match[3] and sec - previous >= ycsb.INTERVAL:
                        intervals.append(ycsb.current_rate(match))
                    previous = sec
                if line.startswith("[") and "], " in line:
                    stats.append(line)
            row = result("".join(stats), p.wait(), load, options)
            if exceptions:
                row.update(ok=False, reason="Driver · " + ", ".join(sorted(exceptions)))
            return (
                stability(row, intervals, options)
                if options.get("stability_trial")
                else row
            )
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
        if any(
            r["phase"] == CHECKS[phase]
            and r["threads"] == n
            and not r["ok"]
            and r.get("reason") != "Total calibration timeout"
            for r in rows
        ):
            continue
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
        JOB.errorlog = ErrorLog(out, run_id)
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

    marks = {}
    JOB.calibration_deadline = deadline
    try:
        publish()
        JOB.say(
            f"{opts.get('mode', 'legacy').title()} calibration · {opts['records']:,} records · {opts.get('timeout_minutes', 60)} min limit · {saturation:g}% minimum gain"
        )
        context = parent if automatic else meta
        if not automatic and "gb" in t and "cluster" in store.config():
            meta["measurement"] = dict(
                host_monitoring=store.mode == "managed"
                or bool(store.config()["cluster"].get("ssh_user"))
            )
            report = validation.check(store, nodes, meta, out)
            reliability.space(meta, report, "Calibration", opts, standalone=True)
        budget = reliability.record_budget(context)
        monitored = context.get("measurement", {}).get("host_monitoring", False)
        if monitored:
            marks = reliability.cursors(nodes, store.db.container, True)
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

                # Trial tables are disposable. Do not let Cassandra keep them after the drop.
                option = (
                    " AND allow_auto_snapshot = false" if snapshot_option(conn) else ""
                )

                def create_table(table):
                    execute(
                        f"CREATE TABLE {keyspace}.{table} (y_id varchar PRIMARY KEY, {fields}) WITH compression = {compression}{option}"
                    )

                def sample(phase, n, repeat, table, **portion):
                    nonlocal budget
                    remaining(deadline)
                    is_load = phase not in ("benchmark", "benchmark_stability")
                    if is_load:
                        amount = portion.get("insertcount", opts["records"])
                        if amount > budget:
                            current = validation.check(
                                store, nodes, context, out, "calibration capacity"
                            )
                            reliability.space(
                                context,
                                current,
                                "During calibration",
                                next_records=amount,
                            )
                            budget = reliability.record_budget(context)
                            remaining(deadline)
                        budget -= amount
                    JOB.say(
                        f"{phase.title()} · {n} threads · repetition {repeat}/{opts['repeats']}"
                        if phase in ("load", "benchmark")
                        else f"Sustained {phase.split('_')[0] if phase != 'stability' else 'load'} check · {n} threads"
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
                    trial_options = {
                        **opts,
                        "table": table,
                        "deadline": deadline,
                        **portion,
                    }
                    if phase == "benchmark_stability":
                        trial_options.update(
                            seconds=max(opts["seconds"], opts["stability_seconds"]),
                            stability_trial=True,
                            full_dataset=False,
                        )
                    if phase == "stability":
                        trial_options.update(
                            records=portion["insertcount"],
                            stability_trial=True,
                            dataset_records=t["gb"] * 1000000,
                        )
                    try:
                        result_row = trial(
                            db,
                            nodes,
                            {**test, "threads": n, "load_threads": n},
                            trial_options,
                            is_load,
                            log,
                        )
                        remaining(deadline)
                    except BudgetExpired:
                        rows.append(
                            dict(**row, ok=False, reason="Total calibration timeout")
                        )
                        raise
                    rows.append(dict(**row, **result_row))
                    if not result_row["ok"]:
                        JOB.problem(
                            "Calibration",
                            f"{phase} · {n} threads · repetition {repeat} · {result_row['reason']}",
                        )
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
                    if opts.get("sustainable"):
                        candidates = scores[phase][:3]
                        for candidate in candidates:
                            n = candidate["threads"]
                            if load:
                                volume = min(
                                    t["gb"] * 1000000,
                                    max(
                                        n,
                                        math.ceil(
                                            candidate["ops"]
                                            * opts["stability_seconds"]
                                            * 1.35
                                        ),
                                    ),
                                )
                                table = f"stability_{n}"
                                create_table(table)
                                JOB.step(
                                    f"Sustained Load check · {n} threads",
                                    span,
                                    span,
                                    volume,
                                    "records",
                                )
                                ok = sample(
                                    CHECKS[phase],
                                    n,
                                    1,
                                    table,
                                    insertstart=0,
                                    insertcount=volume,
                                )
                            else:
                                table = tables[scores["load"][0]["threads"]]
                                JOB.step(
                                    f"Sustained Benchmark check · {n} threads",
                                    span * 2,
                                    span * 2,
                                    max(opts["seconds"], opts["stability_seconds"]),
                                    "seconds",
                                )
                                ok = sample(CHECKS[phase], n, 1, table)
                            scores[phase] = rank(rows, opts, phase)
                            if ok:
                                meta["result"][f"verified_{phase}_threads"] = n
                            publish()
                            if ok:
                                break
                            JOB.say(
                                f"Rejected {n} {phase} threads · {rows[-1]['reason']}"
                            )
                        else:
                            raise LabError(
                                f"No candidate passed the sustained {phase} check. Inspect calibration results and try lower counts."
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
        if opts.get("sustainable"):
            for phase, check in CHECKS.items():
                if not scores[phase] and any(
                    r["phase"] == check
                    and r.get("reason") != "Total calibration timeout"
                    for r in rows
                ):
                    meta.update(
                        status="error",
                        error=f"All completed {phase} candidates failed the stability check.",
                    )
                    raise LabError(meta["error"]) from None
                if not meta["result"].get(f"verified_{phase}_threads"):
                    note = f"Time limit reached. Sustained {phase} throughput is unverified."
                    meta.setdefault("stability_notes", []).append(note)
                    JOB.say(note)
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
        if not automatic:
            JOB.problem("DBMetron", exc)
        raise
    finally:
        JOB.calibration_deadline = None
        meta["finished"] = utc()
        if (
            marks
            and meta["status"] != "cancelled"
            and any(not row["ok"] for row in rows)
        ):
            meta["result"]["log_review"] = [
                dict(
                    name=n["name"],
                    **reliability.review_log(n, store.db.container, marks, True),
                )
                for n in nodes
            ]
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
                    "early_ops",
                    "late_ops",
                    "reason",
                ),
            )
            writer.writeheader()
            writer.writerows(rows)
        if not automatic and JOB.errorlog:
            meta["error_log"] = JOB.errorlog.close()
        publish()
    chosen = meta["result"]["selection"]
    return {
        "load_threads": chosen["load"]["threads"],
        "threads": chosen["benchmark"]["threads"],
    }
