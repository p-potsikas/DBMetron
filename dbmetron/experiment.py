"""One reproducible measurement pipeline shared by all registered databases."""

import csv
import secrets
import time
from datetime import datetime, timezone

from . import (
    __version__,
    cleanup,
    cold,
    environment,
    indicators,
    reliability,
    research,
    storage,
    validation,
)
from .adapters import fresh
from .client import ClientMonitor, assess_run
from .errorlog import ErrorLog
from .job import JOB, Cancelled
from .metrics import Monitor
from .remote import net_bytes
from .settings import INTERVAL, LabError, read_json, write_json
from .timing import RunTimer
from .workloads import ycsb

SPACE_WAIT = 30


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


def instrumentation(nodes, t, db):
    if db.key != "cassandra":
        return nodes
    return [dict(n, _benchmark_keyspace=t.get("keyspace") or "ycsb") for n in nodes]


def save_series(out, meta):
    with (out / "series.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=ycsb.COLUMNS)
        writer.writeheader()
        writer.writerows(
            dict(run_id=meta["id"], engine=meta.get("engine", ""), **row)
            for row in JOB.series
        )
    with JOB.lock:
        meta["ycsb"] = {
            stage: values
            for stage, values in JOB.ycsb.items()
            if stage != "calibration"
        }
        meta["result"]["storage"] = storage.snapshot(JOB, meta.get("test"))
    write_json(out / "run.json", meta)


def instrumentation_notes(meta):
    if not meta.get("measurement", {}).get("host_monitoring"):
        return
    notes = []
    result = meta["result"]
    for phase, label in (("load", "Load"), ("before", "Run")):
        for host, row in result.get("resources", {}).get(phase, {}).items():
            missing = []
            for key, metric in (
                ("disk_iops_mean", "disk I/O"),
                ("gc_ms_total", "JVM GC"),
                ("storage_mib_end", "live SSTables"),
                ("compactions_total", "compactions"),
            ):
                if key not in row:
                    missing.append(metric)
            if missing:
                notes.append(
                    f"{label} · {host} · Unavailable measurements include {', '.join(missing)}. Check block device visibility and local JMX access."
                )
    result["instrumentation_notes"] = notes


def measure_load(db, nodes, t, meta, out):
    origin = time.monotonic()
    meta["measurement_start_utc"] = utc()
    meta["events"].append(dict(phase="load", elapsed_s=0))
    participants = nodes if meta["measurement"]["host_monitoring"] else []
    monitor = Monitor(
        instrumentation(participants, t, db),
        db.container,
        out / "resources.csv",
        origin,
        meta["id"],
        db.key,
        initial_phase="load",
    )
    client = ClientMonitor(
        nodes, out / "client.csv", origin, meta["id"], db.key, "load"
    )
    started = time.monotonic()
    load = None
    try:
        load = ycsb.load(db, nodes, dict(t, _load_origin=origin), out / "load.log")
    finally:
        wall = time.monotonic() - started
        result = meta["result"]
        result["resources"] = monitor.close()
        client.finish(result)
        result["load_warnings"] = monitor.warnings
        for n in participants:
            name = n["name"]
            if name not in result["resources"].get("load", {}):
                result["load_warnings"].setdefault(
                    name, "No samples during data loading."
                )
        result["phases"] = ycsb.summarize(JOB.series)
        if isinstance(load, dict):
            result["phases"].setdefault("load", {}).update(load, wall_s=round(wall, 4))
        instrumentation_notes(meta)
        research.phase_costs(meta)
        assess_run(result, client.shared)
        indicators.add(meta, JOB.series)
        save_series(out, meta)
    return origin


def measure(store, nodes, peer, t, meta, out, origin=None):
    db = store.db
    result = meta["result"]
    participants = nodes + ([peer] if t["action"] == "add" else [])
    if origin is None:
        origin = time.monotonic()
        meta["measurement_start_utc"] = utc()
    JOB.phase = "before" if t.get("cold_start") else "startup"
    if not meta["measurement"]["host_monitoring"]:
        participants = []
        JOB.say("SSH monitoring is off. Only YCSB and its machine will be measured.")
    monitor = Monitor(
        instrumentation(participants, t, db),
        db.container,
        out / "resources.csv",
        origin,
        meta["id"],
        db.key,
        **({"initial_phase": "before"} if t.get("cold_start") else {}),
    )
    client = ClientMonitor(
        nodes + ([peer] if t["action"] == "add" else []),
        out / "client.csv",
        origin,
        meta["id"],
        db.key,
        JOB.phase,
    )
    traffic = None
    counted = t.get("size_protocol") == "coverage" or t.get("execution_mode") in (
        "operations",
        "hybrid",
    )
    totals = None

    phase_times = {}

    def phase(name):
        if traffic:
            traffic.mark(JOB.phase)
        phase_times[name] = time.monotonic()
        JOB.phase = name
        monitor.switch(name)
        client.switch(name)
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
        finished = time.monotonic()
        if traffic:
            traffic.mark(JOB.phase)
        JOB.phase = "finish"
        meta["events"].append(
            {"phase": "finish", "elapsed_s": round(time.monotonic() - origin, 4)}
        )
        result.setdefault("resources", {}).update(monitor.close())
        client.finish(result)
        if traffic:
            traffic.close()
        prior = result.get("phases", {}).get("load")
        result["phases"] = ycsb.summarize(JOB.series)
        if prior:
            result["phases"]["load"] = prior
        if totals:
            result["phases"]["before"].update(totals)
        elif not counted and "before" in result["phases"]:
            result["phases"]["before"]["stop_reason"] = "time"
        if traffic:
            for name, unique in traffic.unique.items():
                if name in result["phases"]:
                    result["phases"][name].update(ycsb.access(unique, t))
        if "before" in result["phases"] and "before" in phase_times:
            result["phases"]["before"]["wall_s"] = round(
                phase_times.get("transition", finished) - phase_times["before"], 4
            )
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
        instrumentation_notes(meta)
        research.phase_costs(meta)
        assess_run(result, client.shared)
        indicators.add(meta, JOB.series)
        save_series(out, meta)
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


def check_free_space(store, t, nodes, meta, out, report):
    """Cassandra deletes dropped files in the background. Give the space time to return."""
    deadline = time.monotonic() + SPACE_WAIT
    while True:
        validation.check(store, nodes, meta, out, "after cleaning", report)
        recorded = len(meta.get("disk_preflight", []))
        try:
            return reliability.space(
                meta, report, "After cleaning", t.get("calibration")
            )
        except LabError:
            if time.monotonic() > deadline:
                raise
            del meta["disk_preflight"][recorded:]
            JOB.say("Waiting for Cassandra to release the disk space.")
            JOB.sleep(5)


def reset_benchmark(store, t, nodes, meta, out=None, report=None):
    JOB.phase = "reset"
    JOB.step("Clearing all data", 0, 0)
    if t.get("retry_table_id"):
        meta["removed_keyspaces"] = fresh.reset(
            store, nodes, t["reset"], retry_id=t["retry_table_id"]
        )
    else:
        meta["removed_keyspaces"] = fresh.reset(store, nodes, t["reset"])
    meta["clean_start"] = cleanup.sweep(store, nodes, t["reset"]["keyspaces"])
    if t.get("strict_research"):
        cleanup.require_clean(meta["clean_start"])
    if store.mode == "managed":
        store.db.check_space(nodes, t)
    if report is not None:
        check_free_space(store, t, nodes, meta, out, report)
    JOB.checkpoint()


def autotune(store, t, nodes, meta, out, report=None):
    from . import calibration

    reset_benchmark(store, t, nodes, meta, out, report)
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
    sizes = t.get("dataset_sizes", [t.get("gb")])
    total = len(targets) * repeats * len(sizes)
    if total == 1:
        return attempts(store, t, passwords)
    sid = secrets.token_hex(8)
    start = time.monotonic()
    password_map = passwords or {}
    previous = None
    try:
        for index, (size, target) in enumerate(
            (size, rate) for size in sizes for rate in targets for _ in range(repeats)
        ):
            JOB.checkpoint()
            child = dict(t, target=target, gb=size)
            if child.get("size_protocol") == "coverage":
                child["operation_count"] = size * 1000000 * child["dataset_passes"]
            if previous is not None:
                child.pop("calibration", None)
                child.update(
                    threads=previous["threads"],
                    # A Load retry lowers the count for that run only.
                    load_threads=previous.get(
                        "planned_load_threads", previous["load_threads"]
                    ),
                    thread_mode="shared" if "calibration" in t else "manual",
                )
                child["reset"] = dict(
                    nodes=t["reset"]["nodes"],
                    keyspaces=[previous["keyspace"] if store.mode == "ip" else "ycsb"],
                )
                if store.mode == "ip":
                    child["keyspace"] = "dbmetron_" + secrets.token_hex(8)
                if child["reset"] != fresh.owned(store):
                    raise LabError(
                        "Dataset ownership changed. Review the series before continuing."
                    )
            batch = dict(
                id=sid,
                gb=size,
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
                JOB.jmx = {}
                JOB.client = None
                JOB.ycsb = {}
                JOB.space = {}
                JOB.output = []
            JOB.say(
                f"Run {index + 1}/{total} · {size} GB · {f'{target} ops/s' if target else 'maximum rate'} · repetition {batch['repetition']}/{repeats}"
            )
            attempts(store, child, password_map.copy())
            previous = child
    finally:
        password_map.clear()
        if JOB.batch:
            JOB.batch["elapsed_s"] = round(time.monotonic() - start, 3)


def attempts(store, t, passwords=None):
    """Retry only a failed YCSB Load, with a new run directory and a verified reset."""
    if t.get("strict_research") or not t.get("load_recovery"):
        return run_one(store, t, passwords)
    try:
        for index in range(3):
            JOB.checkpoint()
            try:
                return run_one(store, t, passwords.copy() if passwords else None)
            except ycsb.LoadFailure:
                JOB.checkpoint()
                meta = read_json(store.runs / JOB.run_id / "run.json", {})
                if (
                    index >= 2
                    or t["load_threads"] <= 1
                    or not meta.get("load_table_id")
                    or not meta.get("failure_diagnostics", {}).get("retry_safe")
                    or t.get("strict_research")
                    or meta.get("status") != "error"
                ):
                    raise
                expected = dict(
                    nodes=t["reset"]["nodes"],
                    keyspaces=[t["keyspace"] if store.mode == "ip" else "ycsb"],
                )
                if fresh.owned(store) != expected:
                    raise LabError(
                        "Dataset ownership changed. Automatic recovery stopped."
                    ) from None
                t.pop("calibration", None)
                t.setdefault("planned_load_threads", t["load_threads"])
                t.update(
                    thread_mode="manual",
                    load_threads=max(1, t["load_threads"] // 2),
                    reset=expected,
                    retry_table_id=meta["load_table_id"],
                    retry_of=JOB.run_id,
                    attempt=index + 2,
                )
                if store.mode == "ip":
                    t["keyspace"] = "dbmetron_" + secrets.token_hex(8)
                with JOB.lock:
                    (
                        JOB.series,
                        JOB.latest,
                        JOB.hosts,
                        JOB.errors,
                        JOB.trends,
                        JOB.jmx,
                    ) = [], {}, {}, {}, {}, {}
                    JOB.progress = JOB.calibration = JOB.calibration_deadline = (
                        JOB.timer
                    ) = None
                    JOB.client = None
                    JOB.ycsb = {}
                    JOB.space = {}
                    JOB.output = []
                JOB.say(
                    f"Load failed. Preserved {JOB.run_id}. Starting fresh attempt {index + 2}/3 · {t['load_threads']} Load threads."
                )
    finally:
        if passwords:
            passwords.clear()


def failed_operations(out, meta, nodes, container, marks):
    """Failed requests are a result, not a reason to discard a run. Record and explain them."""
    phase = next(
        (r["phase"] for r in JOB.series if r["phase"] != "load" and r.get("errors")),
        None,
    )
    if phase is None:
        return
    before = meta["result"].get("phases", {}).get("before", {})
    if before.get("errors") and before["errors"] >= before.get("operations", 0):
        raise LabError("Every measured operation failed. See failure diagnostics.")
    failed = sum(r.get("errors", 0) for r in JOB.series if r["phase"] != "load")
    JOB.say(f"{failed:,} operations failed. The run continues and reports them.")
    try:
        reliability.investigate(out, meta, nodes, container, marks, phase, None)
    except Cancelled:
        raise
    except Exception:
        JOB.say("Failure diagnostics incomplete. The measurements are preserved.")


def retried_inserts(out, meta, nodes, container, marks):
    """The dataset is complete, but the nodes stopped answering. Keep the evidence."""
    if not meta["result"].get("phases", {}).get("load", {}).get("errors"):
        return
    try:
        reliability.investigate(out, meta, nodes, container, marks, "load", None)
    except Cancelled:
        raise
    except Exception:
        JOB.say("Load diagnostics incomplete. The measurements are preserved.")


def run_one(store, t, passwords=None):
    JOB.timer = RunTimer(t)
    cfg = store.config()
    db = store.db
    nodes = [dict(store.node(name)) for name in store.state()["active"]]
    peer = store.node(t["node"]) if t["node"] else None
    run_id = f"{datetime.now():%Y%m%d-%H%M%S-%f}_{db.key}_{t['gb']}GB_{len(nodes)}n_{t['action']}"
    out = store.runs / run_id
    out.mkdir()
    JOB.run_id = run_id
    JOB.errorlog = ErrorLog(out, run_id)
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
            "load_latency": "observed",
            "percentile_summary": "interval_median_and_max_with_final_ycsb_percentiles_when_available",
            "disk_scope": "host_whole_leaf_devices" if monitoring else None,
            "storage_scope": "live_usertable_sstables" if monitoring else None,
            "gc_scope": "cassandra_jvm" if monitoring else None,
            "compaction_scope": "cassandra_node" if monitoring else None,
            "coverage_algorithm": "ordered_ids_v1"
            if t.get("access_order") == "sequential"
            else "cycle_walk_v1"
            if t.get("dataset_passes")
            else None,
            "host_monitoring": monitoring,
            "client_scope": "controller_host_and_ycsb_process",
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
    marks = {}
    active_phase = None
    write_json(out / "run.json", meta)
    try:
        JOB.phase = "prepare"
        strict = t.get("strict_research", False)
        report = None
        if db.key == "cassandra":
            report = validation.check(store, nodes, meta, out)
            JOB.checkpoint()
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
            autotune(store, t, nodes, meta, out, report)
        elif t.get("thread_mode") in ("manual", "shared"):
            reset_benchmark(store, t, nodes, meta, out, report)
            JOB.say(
                f"{t['thread_mode'].title()} settings · load {t['load_threads']} · benchmark {t['threads']} threads"
            )
            write_json(out / "run.json", meta)
        if "operation_count" in t and t["threads"] > t["operation_count"]:
            if strict:
                raise LabError(
                    "The operation limit is below the calibrated benchmark thread count. Strict Research Mode will not reduce threads."
                )
            t["threads"] = t["operation_count"]
            JOB.say("Using one worker per requested operation for this short run.")
        if db.key == "cassandra":
            meta["measurement"]["thread_counts"] = dict(
                load=t["load_threads"], benchmark=t["threads"], locked=strict
            )
            if "calibration" in t:
                validation.check(store, nodes, meta, out, "after calibration", report)
                reliability.space(meta, report, "After calibration")
            marks = reliability.cursors(nodes, db.container, monitoring)

        origin = None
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
            if db.key == "cassandra":
                if strict:
                    validation.check(store, nodes, meta, out, "before Load", report)
                    JOB.checkpoint()
                if t.get("load_recovery") and not strict:
                    with fresh.session({"port": 9042, **nodes[0]}) as conn:
                        meta["load_table_id"] = fresh.table_id(
                            conn, t["keyspace"] if store.mode == "ip" else "ycsb"
                        )
                active_phase = "load"
                origin = measure_load(db, nodes, t, meta, out)
                active_phase = None
                retried_inserts(out, meta, nodes, db.container, marks)
                if strict:
                    validation.coverage(out, meta, report, "load")
            else:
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
        if strict:
            validation.check(store, nodes, meta, out, "before Run", report)
            JOB.checkpoint()
        if db.key == "cassandra":
            marks = reliability.cursors(nodes, db.container, monitoring)
            active_phase = "before"
        measure(store, nodes, peer, t, meta, out, origin)
        if active_phase:
            failed_operations(out, meta, nodes, db.container, marks)
        active_phase = None
        if strict:
            validation.coverage(out, meta, report, "before")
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
        JOB.problem("DBMetron", exc)
        if active_phase:
            try:
                if (
                    active_phase != "load"
                    and meta["events"]
                    and not any(
                        r.get("errors") and r["phase"] == active_phase
                        for r in JOB.series
                    )
                ):
                    active_phase = next(
                        (
                            event["phase"]
                            for event in reversed(meta["events"])
                            if event["phase"] not in ("finish", "load")
                        ),
                        active_phase,
                    )
                reliability.investigate(
                    out, meta, nodes, db.container, marks, active_phase, exc
                )
            except Cancelled:
                meta.update(status="cancelled")
                raise
            except Exception:
                JOB.say(
                    "Failure diagnostics incomplete. The original error is preserved."
                )
        raise
    finally:
        if passwords:
            passwords.clear()
        JOB.timer.stop()
        meta.update(
            ended=utc(),
            elapsed_s=JOB.timer.elapsed(),
            active_after=store.state()["active"],
            error_log=JOB.errorlog.close(),
        )
        write_json(out / "run.json", meta)
        JOB.phase = "finish"
