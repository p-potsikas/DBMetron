"""Independent load and benchmark sweeps using disposable Cassandra tables."""

import csv
import math
import secrets
import statistics
from datetime import datetime

from . import __version__, environment
from .adapters import IP_ADAPTERS
from .adapters.cassandra_ip import session
from .experiment import utc
from .job import JOB, Cancelled
from .settings import LabError, integer, write_json
from .workloads import ycsb

DEFAULTS = dict(
    threads=[2**n for n in range(13)], records=100000, seconds=30, repeats=5
)
GAIN = 0.03
PATIENCE = 3


def validate(store, data):
    if store.db.key != "cassandra" or data.get("confirm_calibration") is not True:
        raise LabError("Confirm a Cassandra thread calibration first.")
    if data.get("action", "none") != "none":
        raise LabError("Choose a fixed topology for calibration.")
    t = store.test(data)
    return {**t, "target": 0}, settings(data.get("calibration"))


def settings(options, automatic=False):
    if not isinstance(options, dict):
        raise LabError("Review calibration settings.")
    raw = options.get("threads")
    if not isinstance(raw, list) or not 2 <= len(raw) <= 13:
        raise LabError("Enter 2 to 13 thread counts.")
    counts = sorted(integer(n, 1, 4096, "Thread count") for n in raw)
    if len(set(counts)) != len(counts):
        raise LabError("Each thread count must be different.")
    if automatic and options.get("repeats") != 5:
        raise LabError("Experiments require five samples per count.")
    records = integer(options.get("records"), 1000, 10000000, "Sample records")
    if records < counts[-1]:
        raise LabError("Choose at least one load record per thread.")
    return dict(
        threads=counts,
        records=records,
        seconds=integer(options.get("seconds"), 5, 600, "Benchmark duration"),
        repeats=integer(options.get("repeats"), 1, 5, "Repetitions"),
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
        for op in ("INSERT",) if load else ("READ", "UPDATE"):
            if op not in stats:
                continue
            group = stats[op]
            n = int(group["Operations"])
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
            or (load and count != options["records"])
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
    p = ycsb.spawn(db, nodes, test, load, calibration=options)
    stats = []
    try:
        with ycsb.lines(p, 1800 if load else options["seconds"] + 120) as stream:
            for line in stream:
                log.write(line)
                log.flush()
                if line.startswith("[") and "], " in line:
                    stats.append(line)
            return result("".join(stats), p.wait(), load, options)
    except TimeoutError:
        return dict(ok=False, reason="Trial timed out")


def stop_reason(scores, counts):
    """Compare successive medians against the last meaningful improvement."""
    by_count = {x["threads"]: x["ops"] for x in scores}
    reference = 0
    stale = 0
    for n in counts:
        if n not in by_count:
            return f"Stopped at {n} threads after an unsuccessful trial."
        if by_count[n] >= reference * (1 + GAIN):
            reference = by_count[n]
            stale = 0
        else:
            stale += 1
        if stale >= PATIENCE:
            return f"Saturation at {n} threads · {PATIENCE} steps without a {GAIN:.0%} gain."
    return ""


def rank(rows, options, phase):
    scores = []
    for n in options["threads"]:
        group = [r for r in rows if r["phase"] == phase and r["threads"] == n]
        if len(group) == options["repeats"] and all(r["ok"] for r in group):
            scores.append(
                dict(
                    threads=n,
                    ops=statistics.median(r["ops"] for r in group),
                    p99_ms=max(r["p99_ms"] for r in group),
                )
            )
    return sorted(scores, key=lambda r: (-r["ops"], r["threads"]))


def run(store, t, opts, parent=None):
    automatic = parent is not None
    if not automatic:
        JOB.kind = "calibration"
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
        policy=dict(minimum_gain=GAIN, patience=PATIENCE),
        status="running",
        complete=False,
        cleanup="not created",
    )

    if automatic:
        parent["calibration"] = meta
    log_name = "calibration.log" if automatic else "ycsb.log"

    def publish():
        JOB.calibration = dict(
            active=[n["name"] for n in nodes],
            profile=store.config().get("profile"),
            options=opts,
            automatic=automatic,
            stops=stops.copy(),
            trials=list(rows),
            scores=scores.copy(),
            complete=meta["complete"],
            workload=t["workload"],
            distribution=t["distribution"],
            rf=t["rf"],
            cl=t["cl"],
            compression=t["compression"],
        )
        write_json(out / "run.json", parent if automatic else meta)

    publish()
    try:
        ycsb.preflight(db)
        if store.mode == "ip":
            db.preflight(nodes, test, None)
        else:
            db.identify(nodes)
            store.db.preflight(nodes, t, store.db.status(nodes[0]))
        JOB.checkpoint()
        with (
            session(nodes[0]) as conn,
            (out / log_name).open("w", encoding="utf-8") as log,
        ):
            conn.execute(
                f"CREATE KEYSPACE {keyspace} WITH replication = {{'class':'SimpleStrategy','replication_factor':{t['rf']}}}",
                timeout=120,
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
                tables = {}
                for phase in ("load", "benchmark"):
                    JOB.phase = "tune_" + phase
                    load = phase == "load"
                    span = 25 if automatic else 49
                    offset = 0 if load else span
                    counts = opts["threads"]
                    width = span / (len(counts) * opts["repeats"])
                    for i, n in enumerate(counts):
                        for repeat in range(1, opts["repeats"] + 1):
                            JOB.checkpoint()
                            start = offset + width * (i * opts["repeats"] + repeat - 1)
                            JOB.step(
                                f"Calibrating {phase} · {n} threads · sample {repeat}/{opts['repeats']}",
                                start,
                                start + width,
                                opts["records"] if load else opts["seconds"],
                                "records" if load else "seconds",
                            )
                            if load:
                                table = f"trial_{repeat}_{n}"
                                conn.execute(
                                    f"CREATE TABLE {keyspace}.{table} (y_id varchar PRIMARY KEY, {fields}) WITH compression = {compression}",
                                    timeout=120,
                                )
                            else:
                                table = tables[scores["load"][0]["threads"]]
                            JOB.say(
                                f"{phase.title()} · {n} threads · repetition {repeat}/{opts['repeats']}"
                            )
                            log.write(
                                f"\n--- {phase} {n} threads, repetition {repeat} ---\n"
                            )
                            row = trial(
                                db,
                                nodes,
                                {**test, "threads": n, "load_threads": n},
                                {**opts, "table": table},
                                load,
                                log,
                            )
                            if row["ok"] and load:
                                tables[n] = table
                            rows.append(
                                dict(
                                    phase=phase,
                                    threads=n,
                                    repetition=repeat,
                                    table=table,
                                    **row,
                                )
                            )
                            scores[phase] = rank(rows, opts, phase)
                            publish()
                            if not row["ok"]:
                                break
                        reason = stop_reason(scores[phase], counts[: i + 1])
                        if reason:
                            stops[phase] = dict(reason=reason, skipped=counts[i + 1 :])
                            JOB.say(phase.title() + " · " + reason)
                            publish()
                            break
                    if not scores[phase]:
                        raise LabError(
                            f"No {phase} count completed all repetitions successfully. Check {log_name}."
                        )
                    JOB.say(f"Best {phase} · {scores[phase][0]['threads']} threads")
                    publish()
            finally:
                JOB.step(
                    "Removing calibration data",
                    50 if automatic else 98,
                    50 if automatic else 98,
                )
                try:
                    conn.execute(f"DROP KEYSPACE {keyspace}", timeout=120)
                    meta["cleanup"] = "removed"
                except Exception:
                    meta["cleanup"] = "check " + keyspace
                    JOB.say("Check temporary keyspace cleanup • " + keyspace)
                    raise
        JOB.checkpoint()
        meta.update(status="done", complete=True)
    except Cancelled:
        meta.update(status="cancelled")
        raise
    except Exception as exc:
        meta.update(status="error", error=str(exc))
        raise
    finally:
        meta["finished"] = utc()
        with (out / "calibration.csv").open("w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(
                file,
                fieldnames=(
                    "phase",
                    "threads",
                    "repetition",
                    "table",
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
    return {
        "load_threads": scores["load"][0]["threads"],
        "threads": scores["benchmark"][0]["threads"],
    }
