"""Independent load and benchmark sweeps using disposable Cassandra tables."""

import csv
import math
import secrets
import statistics
import subprocess
import time
from datetime import datetime

from . import __version__, environment
from .adapters import IP_ADAPTERS
from .adapters.cassandra_ip import session
from .experiment import utc
from .job import JOB, Cancelled
from .settings import LabError, integer, write_json
from .workloads import ycsb


def validate(store, data):
    if store.db.key != "cassandra" or data.get("confirm_calibration") is not True:
        raise LabError("Confirm a Cassandra thread calibration first.")
    if data.get("action", "none") != "none":
        raise LabError("Choose a fixed topology for calibration.")
    t = store.test(data)
    options = data.get("calibration")
    if not isinstance(options, dict):
        raise LabError("Review calibration settings.")
    raw = options.get("threads")
    if not isinstance(raw, list) or not 2 <= len(raw) <= 12:
        raise LabError("Enter 2 to 12 thread counts.")
    counts = sorted(integer(n, 1, 512, "Thread count") for n in raw)
    if len(set(counts)) != len(counts):
        raise LabError("Each thread count must be different.")
    return {**t, "target": 0}, dict(
        threads=counts,
        records=integer(options.get("records"), 1000, 10000000, "Sample records"),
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
    deadline = time.monotonic() + (1800 if load else options["seconds"] + 120)
    try:
        while True:
            JOB.checkpoint()
            try:
                output, _ = p.communicate(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                if time.monotonic() > deadline:
                    return dict(ok=False, reason="Trial timed out")
        log.write(output)
        log.flush()
        return result(output, p.returncode, load, options)
    finally:
        ycsb.kill(p)
        p.stdout.close()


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


def run(store, t, opts):
    JOB.kind = "calibration"
    JOB.phase = "prepare"
    db = IP_ADAPTERS["cassandra"]
    nodes = [dict(store.node(name)) for name in store.state()["active"]]
    for n in nodes:
        n.setdefault("port", 9042)
    keyspace = "dbmetron_tune_" + secrets.token_hex(10)
    test = {**t, "target": 0, "keyspace": keyspace}
    run_id = f"{datetime.now():%Y%m%d-%H%M%S-%f}_cassandra_calibration"
    out = store.runs / run_id
    out.mkdir()
    JOB.run_id = run_id
    rows = []
    scores = {}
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
        result=dict(trials=rows, scores=scores),
        status="running",
        complete=False,
        cleanup="not created",
    )

    def publish():
        JOB.calibration = dict(
            active=[n["name"] for n in nodes],
            profile=store.config().get("profile"),
            options=opts,
            trials=list(rows),
            scores=scores.copy(),
            complete=meta["complete"],
            workload=t["workload"],
            distribution=t["distribution"],
            rf=t["rf"],
            cl=t["cl"],
            compression=t["compression"],
        )
        write_json(out / "run.json", meta)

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
            (out / "ycsb.log").open("w", encoding="utf-8") as log,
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
                    JOB.phase = phase
                    load = phase == "load"
                    for repeat in range(1, opts["repeats"] + 1):
                        counts = opts["threads"]
                        for n in counts if repeat % 2 else reversed(counts):
                            JOB.checkpoint()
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
                            publish()
                    scores[phase] = rank(rows, opts, phase)
                    if not scores[phase]:
                        raise LabError(
                            f"No {phase} count completed all repetitions successfully. Check ycsb.log."
                        )
                    JOB.say(f"Best {phase} · {scores[phase][0]['threads']} threads")
                    publish()
            finally:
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
