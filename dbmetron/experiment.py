"""One reproducible measurement pipeline shared by all registered databases."""

import csv
import secrets
import time
from datetime import datetime, timezone

from . import __version__, cold, environment, research
from .adapters import fresh
from .job import JOB, Cancelled
from .metrics import Monitor
from .remote import net_bytes
from .settings import INTERVAL, LabError, read_json, write_json
from .timing import RunTimer
from .workloads import ycsb


def utc():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def dataset(db, test):
    return {k: test[k] for k in db.dataset_fields}


def plan(store, test):
    st = store.state()
    return dict(
        load=test["reload"] or st["dataset"] != dataset(store.db, test),
        estimate=store.db.estimate(test, len(st["active"])),
    )


def transition(store, nodes, peer, cluster, test, result):
    joining = test["action"] == "add"
    db = store.db
    JOB.say(("Adding " if joining else "Removing ") + peer["name"])
    start_net = net_bytes(peer)
    start = time.monotonic()
    if joining:
        db.launch(peer, nodes[0], cluster)
        store.update(active=store.state()["active"] + [peer["name"]])
        db.ready(peer, 172800)
    else:
        db.leave(peer)
        store.update(active=[n for n in store.state()["active"] if n != peer["name"]])
    duration = time.monotonic() - start
    end_net = net_bytes(peer)
    direction = 0 if joining else 1
    moved = end_net[direction] - start_net[direction]
    result.update(
        transition_seconds=round(duration, 3),
        network_direction="rx" if joining else "tx",
    )
    if moved >= 0:
        result.update(
            network_gb=round(moved / 1e9, 5),
            network_mb_s=round(moved / 1e6 / duration, 3),
        )
    JOB.say(f"Topology change completed in {duration:.1f} s")


def measure(store, nodes, peer, t, meta, out):
    db = store.db
    result = meta["result"]
    participants = nodes + ([peer] if t["action"] == "add" else [])
    origin = time.monotonic()
    meta["measurement_start_utc"] = utc()
    JOB.phase = "before" if t.get("cold_start") else "startup"
    if not meta["measurement"]["host_monitoring"]:
        participants = []
        JOB.say("SSH monitoring is off. Only YCSB metrics will be recorded.")
    monitor = Monitor(
        participants,
        db.container,
        out / "resources.csv",
        origin,
        meta["id"],
        db.key,
        **({"initial_phase": "before"} if t.get("cold_start") else {}),
    )
    traffic = None
    counted = t.get("execution_mode") in ("operations", "hybrid")
    totals = None

    def phase(name):
        JOB.phase = name
        monitor.switch(name)
        meta["events"].append(
            {"phase": name, "elapsed_s": round(time.monotonic() - origin, 4)}
        )

    try:
        if counted:
            if t["warmup"]:
                phase("warmup")
                JOB.say("Warming the dataset in a separate YCSB process")
                traffic = ycsb.Traffic(
                    db,
                    nodes,
                    {**t, "execution_mode": "time", "cold_start": True},
                    out / "warmup.log",
                    origin,
                )
                traffic.wait(t["warmup"], progress=("Warmup", 75, 80))
                traffic.close()
                traffic = None
            phase("before")
            JOB.say(
                f"Baseline • {t['operation_count']:,} operations"
                + (f" or {t['before']} s" if t["execution_mode"] == "hybrid" else "")
            )
            try:
                totals = ycsb.counted(db, nodes, t, out / "ycsb.log", origin)
            except TimeoutError:
                raise LabError(
                    "YCSB did not finish within two minutes of the time limit. Check ycsb.log."
                ) from None
            JOB.say(
                f"Stopped at the {totals['stop_reason']} limit • {totals['operations']:,} operations"
            )
        else:
            if t.get("cold_start"):
                phase("before")
            JOB.step(f"Starting benchmark · {t['threads']} threads", 75, 75)
            traffic = ycsb.Traffic(db, nodes, t, out / "ycsb.log", origin)
            if not t.get("cold_start"):
                traffic.wait(INTERVAL)
            split = 92 if peer else 99
            if t["warmup"]:
                phase("warmup")
                JOB.say(f"Warmup • {t['warmup']} s")
                traffic.wait(t["warmup"], progress=("Warmup", 75, 80))
            if not t.get("cold_start"):
                phase("before")
            JOB.say(f"Baseline measurement • {t['before']} s")
            traffic.wait(
                t["before"],
                progress=("Baseline measurement", 80 if t["warmup"] else 75, split),
            )
            if peer:
                JOB.step("Topology change", split, split)
                phase("transition")
                transition(store, nodes, peer, meta["cluster"], t, result)
                traffic.alive()
                if t["after"]:
                    phase("after")
                    JOB.say(f"Post-change measurement • {t['after']} s")
                    # The first report may contain the tail of the transition.
                    traffic.wait(1)
                    traffic.wait(
                        t["after"], progress=("Post-change measurement", 93, 99)
                    )
            traffic.alive()
    finally:
        JOB.phase = "finish"
        meta["events"].append(
            {"phase": "finish", "elapsed_s": round(time.monotonic() - origin, 4)}
        )
        result["resources"] = monitor.close()
        if traffic:
            traffic.close()
        result["phases"] = ycsb.summarize(JOB.series)
        if totals:
            result["phases"]["before"].update(totals)
        elif not counted and "before" in result["phases"]:
            result["phases"]["before"]["stop_reason"] = "time"
        result["monitor_warnings"] = monitor.warnings
        for n in participants:
            name = n["name"]
            if (
                name not in result["resources"].get("before", {})
                and name not in monitor.warnings
            ):
                monitor.warnings[name] = (
                    "No host sample was recorded during the baseline measurement."
                )
                JOB.say(f"{name} • {monitor.warnings[name]}")
        research.phase_costs(meta)
        with (out / "series.csv").open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=ycsb.COLUMNS)
            writer.writeheader()
            writer.writerows(
                dict(run_id=meta["id"], engine=db.key, **row) for row in JOB.series
            )
        write_json(out / "run.json", meta)
    if not result["phases"].get("before"):
        raise LabError("No baseline measurement was recorded.")


def scope(store):
    return sorted(
        n.get("host_id") or n["ip"]
        for n in (store.node(name) for name in store.state()["active"])
    )


def saved_threads(store):
    data = read_json(store.home / "thread-settings.json", {})
    return data if data and data.get("scope") == scope(store) else None


def save_threads(store, t, opts, chosen):
    JOB.checkpoint()
    selection = JOB.calibration["selection"]
    if not any(item["source"] == "measured" for item in selection.values()):
        JOB.say("No measured count to save. Previous recommendations are unchanged.")
        return
    settings = dict(
        **chosen,
        scope=scope(store),
        calibration=opts,
        selection=selection,
        run_id=JOB.run_id,
        workload=t["workload"],
        distribution=t["distribution"],
        mix=t.get("mix"),
        maxscanlength=t.get("maxscanlength"),
        saved=utc(),
    )
    write_json(store.home / "thread-settings.json", settings)


def calibrate_only(store, t, opts):
    from . import calibration

    chosen = calibration.run(store, t, opts)
    save_threads(store, t, opts, chosen)


def reset_benchmark(store, t, nodes, meta):
    if store.mode == "managed":
        store.db.check_space(nodes, t)
    JOB.phase = "reset"
    JOB.step("Clearing previous benchmark data", 0, 0)
    meta["removed_keyspaces"] = fresh.reset(store, nodes, t["reset"])
    if store.mode == "managed" and meta["removed_keyspaces"]:
        store.db.clear_snapshots(nodes)
    JOB.checkpoint()


def autotune(store, t, nodes, meta, out):
    from . import calibration

    reset_benchmark(store, t, nodes, meta)
    chosen = calibration.run(
        store, {**t, "action": "none", "node": None}, t["calibration"], parent=meta
    )
    t.update(chosen)
    save_threads(store, t, t["calibration"], chosen)
    JOB.say(f"Using • load {t['load_threads']} · benchmark {t['threads']} threads")
    write_json(out / "run.json", meta)
    JOB.checkpoint()
    store.db.preflight(nodes, t, store.db.status(nodes[0]))


def run(store, t, passwords=None):
    """Keep the original reset consent and only reuse datasets owned by this series."""
    targets = t.get("sweep_rates", [t["target"]])
    repeats = t.get("repetitions", 1)
    total = len(targets) * repeats
    if total == 1:
        return run_one(store, t, passwords)
    sid = secrets.token_hex(8)
    start = time.monotonic()
    password_map = passwords or {}
    previous = None
    try:
        for index, target in enumerate(
            rate for rate in targets for _ in range(repeats)
        ):
            JOB.checkpoint()
            child = dict(t, target=target)
            if previous is not None:
                child.pop("calibration", None)
                child.update(
                    threads=previous["threads"],
                    load_threads=previous["load_threads"],
                    thread_mode="shared" if "calibration" in t else "manual",
                )
                if store.mode == "ip":
                    child["reset"] = dict(
                        nodes=t["reset"]["nodes"], keyspaces=[previous["keyspace"]]
                    )
                    child["keyspace"] = "dbmetron_" + secrets.token_hex(8)
                if child["reset"] != fresh.review(store):
                    raise LabError(
                        "Dataset ownership changed. Review the series before continuing."
                    )
            batch = dict(
                id=sid,
                index=index + 1,
                total=total,
                repetition=index % repeats + 1,
                target=target,
            )
            child["batch"] = batch
            with JOB.lock:
                JOB.batch = {**batch, "started": start}
                JOB.series, JOB.latest, JOB.hosts, JOB.errors, JOB.trends = (
                    [],
                    {},
                    {},
                    {},
                    {},
                )
                JOB.calibration = JOB.calibration_deadline = JOB.timer = (
                    JOB.progress
                ) = None
                JOB.output = []
            JOB.say(
                f"Run {index + 1}/{total} · {target or 'unlimited'} ops/s · repetition {batch['repetition']}/{repeats}"
            )
            run_one(store, child, password_map.copy())
            previous = child
    finally:
        password_map.clear()
        if JOB.batch:
            JOB.batch["elapsed_s"] = round(time.monotonic() - start, 3)


def run_one(store, t, passwords=None):
    JOB.timer = RunTimer(t)
    cfg = store.config()
    db = store.db
    nodes = [store.node(name) for name in store.state()["active"]]
    peer = store.node(t["node"]) if t["node"] else None
    run_id = f"{datetime.now():%Y%m%d-%H%M%S-%f}_{db.key}_{t['gb']}GB_{len(nodes)}n_{t['action']}"
    out = store.runs / run_id
    out.mkdir()
    JOB.run_id = run_id
    JOB.step("Preparing experiment", 0, 0)
    monitoring = store.mode == "managed" or bool(cfg["cluster"].get("ssh_user"))
    meta = dict(
        connection_mode=store.mode,
        schema_version=1,
        dbmetron_version=__version__,
        id=run_id,
        engine=db.key,
        database=db.label,
        started=utc(),
        test=t,
        cluster=environment.public_fields(cfg["cluster"]),
        nodes=[environment.public_fields(n) for n in nodes],
        peer=environment.public_fields(peer) if peer else None,
        result={},
        events=[],
        complete=False,
        status="running",
        measurement={
            "binding": db.binding,
            "interval_s": INTERVAL,
            "latency": "intended" if t["target"] else "observed",
            "window_assignment": "phase_at_report",
            "percentile_summary": "median_and_max_of_interval_p99",
            "host_monitoring": monitoring,
            "network_scope": "host_interface" if monitoring else None,
            "cpu_ram_scope": ("host_and_optional_cgroup_v2" if db.container else "host")
            if monitoring
            else None,
            "record_bytes": 1000,
            "record_count": t["gb"] * 1_000_000,
        },
    )
    if "batch" in t:
        meta["batch"] = t["batch"]
    write_json(out / "run.json", meta)
    try:
        JOB.phase = "prepare"
        environment.capture(
            store, nodes + ([peer] if t["action"] == "add" else []), meta, out
        )
        JOB.checkpoint()
        ycsb.preflight(db)
        if store.mode == "managed":
            meta["images"] = {n["name"]: db.image(n) for n in nodes}
        meta["status_before"] = db.status(nodes[0])
        db.preflight(nodes, t, meta["status_before"])
        if t.get("cold_start"):
            JOB.say("Checking SSH, restart permissions and Cassandra identities")
            targets = cold.check(store, nodes, passwords)
        if t["action"] == "add":
            db.stage(peer, cfg["cluster"])
        for n in nodes:
            db.tune(n, cfg["cluster"])
        if "calibration" in t:
            autotune(store, t, nodes, meta, out)
        elif t.get("thread_mode") in ("manual", "shared"):
            reset_benchmark(store, t, nodes, meta)
            JOB.say(
                f"{t['thread_mode'].title()} settings · load {t['load_threads']} · benchmark {t['threads']} threads"
            )
            write_json(out / "run.json", meta)
        if "operation_count" in t and t["threads"] > t["operation_count"]:
            t["threads"] = t["operation_count"]
            JOB.say("Using one worker per requested operation for this short run.")
        if plan(store, t)["load"]:
            JOB.phase = "load"
            store.update(dataset=None)
            JOB.step(
                f"Loading dataset · {t['load_threads']} threads",
                50 if "calibration" in t else 0,
                75,
                t["gb"] * 1_000_000,
                "records",
            )
            db.prepare(nodes, t)
            if "reset" in t and store.mode == "ip":
                fresh.remember(store, nodes, t["keyspace"])
            JOB.checkpoint()
            ycsb.load(db, nodes, t, out / "load.log")
            db.loaded(nodes)
            store.update(dataset=dataset(db, t))
        else:
            JOB.say(f"Reusing the existing dataset • {t['gb']} GB")
            db.settle(nodes)
        if t.get("cold_start"):
            meta["cold_restarts"] = []
            cold.restart(store, targets, passwords, meta["cold_restarts"])
            passwords.clear()
            db.preflight(nodes, t, db.status(nodes[0]))
            for n in nodes:
                db.tune(n, cfg["cluster"])
        measure(store, nodes, peer, t, meta, out)
        JOB.phase = "settle"
        JOB.step("Final checks", 99, 99)
        if peer:
            if t["action"] == "add":
                db.tune(peer, cfg["cluster"])
                meta["images"][peer["name"]] = db.image(peer)
            else:
                db.stop(peer)
            db.settle([store.node(a) for a in store.state()["active"]])
            meta["result"].update(db.cleanup(nodes, t))
        meta["status_after"] = db.status(nodes[0])
        JOB.checkpoint()
        meta.update(status="done", complete=True)
        JOB.say(f"Results • {out}")
    except Cancelled:
        meta.update(status="cancelled")
        raise
    except Exception as exc:
        meta.update(status="error", error=str(exc))
        raise
    finally:
        if passwords:
            passwords.clear()
        JOB.timer.stop()
        meta.update(
            ended=utc(),
            elapsed_s=JOB.timer.elapsed(),
            active_after=store.state()["active"],
        )
        write_json(out / "run.json", meta)
        JOB.phase = "finish"
