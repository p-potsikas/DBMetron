"""Resource-only recordings and managed expansion, independent of YCSB."""

import time
from datetime import datetime

from . import __version__, environment, storage
from .errorlog import ErrorLog
from .experiment import utc
from .job import JOB, Cancelled
from .metrics import Monitor
from .settings import INTERVAL, LabError, write_json
from .timing import RunTimer


def participants(store, profile=None, target=None):
    cfg = store.config()
    if not cfg["nodes"]:
        raise LabError("Save the nodes in Infrastructure first.")
    if store.mode == "ip":
        if profile != cfg["profile"]:
            raise LabError("Connection settings changed. Refresh the dashboard.")
        if not cfg["cluster"].get("ssh_user"):
            raise LabError("Enable SSH monitoring in Infrastructure and reconnect.")
    if target is None:
        return cfg["nodes"]
    if store.mode != "managed" or not store.db.supports_join:
        raise LabError("Joining nodes is unavailable for this database or mode.")
    state = store.state()
    active = state["active"]
    if state["stopped"] or not active:
        raise LabError("Start the managed cluster first.")
    if target in active:
        raise LabError("This node is already a cluster member.")
    return [store.node(n) for n in [*active, target]]


def run(store, nodes, duration=None):
    JOB.timer = RunTimer()
    joining = duration is None
    kind = "join" if joining else "recording"
    JOB.kind = kind
    db = store.db
    cfg = store.config()
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S-%f") + f"_{db.key}_{kind}"
    JOB.run_id = run_id
    out = store.runs / run_id
    out.mkdir()
    JOB.errorlog = ErrorLog(out, run_id)
    meta = dict(
        id=run_id,
        engine=db.key,
        database=db.label,
        connection_mode=store.mode,
        kind=kind,
        started=utc(),
        dbmetron_version=__version__,
        schema_version=1,
        nodes=[environment.public_fields(n) for n in nodes],
        cluster=environment.public_fields(cfg["cluster"]),
        complete=False,
        status="running",
        measurement=dict(
            interval_s=INTERVAL,
            host_monitoring=True,
            network_scope="host_interface",
            cpu_ram_scope="host_and_optional_cgroup_v2" if db.container else "host",
        ),
        result={},
    )
    if joining:
        meta["peer"] = environment.public_fields(nodes[-1])
    else:
        meta["duration_s"] = duration
    path = out / "run.json"
    write_json(path, meta)
    try:
        JOB.phase = "inventory"
        environment.capture(store, nodes, meta, out)
        if joining:
            JOB.phase = "prepare"
            members, peer = nodes[:-1], nodes[-1]
            db.check_join(members, peer, cfg["cluster"])
            JOB.checkpoint()
        JOB.phase = "transition" if joining else "observe"
        origin = time.monotonic()
        if not joining:
            JOB.timer.record_until = origin + duration
        meta["measurement_start_utc"] = utc()
        monitor = Monitor(
            nodes,
            db.container,
            out / "resources.csv",
            origin,
            run_id,
            db.key,
            initial_phase=JOB.phase,
        )
        try:
            if joining:
                JOB.say(
                    f"Joining {peer['name']} ({peer['ip']}) to the managed cluster."
                )
                status = db.join(members, peer, cfg["cluster"])
                store.update(active=[n["name"] for n in nodes])
                meta["status_after"] = status
                meta["result"]["transition_seconds"] = round(
                    time.monotonic() - origin, 3
                )
                JOB.say("Verified membership on the seed node.")
                db.tune(peer, cfg["cluster"])
            else:
                JOB.say(
                    f"Recording {len(nodes)} hosts without a workload for up to {duration} s."
                )
                while (remaining := duration - (time.monotonic() - origin)) > 0:
                    if JOB.cancelled.wait(min(1, remaining)):
                        meta["stopped_early"] = True
                        break
                    if len(monitor.ended) == len(nodes):
                        break
        finally:
            resources = monitor.close()
            meta["result"].update(
                resources=resources, monitor_warnings=monitor.warnings
            )
            with JOB.lock:
                meta["result"]["storage"] = storage.snapshot(JOB)
            meta["elapsed_s"] = round(time.monotonic() - origin, 3)
            for n in nodes:
                name = n["name"]
                if name not in resources.get(JOB.phase, {}):
                    monitor.warnings.setdefault(name, "No samples received.")
        if not joining and not resources:
            raise LabError(
                "No host measurements were recorded. Check SSH connectivity and the job log."
            )
        meta.update(complete=True, status="done")
        JOB.say(f"Results saved in {out}")
    except Cancelled:
        meta.update(status="cancelled")
        raise
    except Exception as exc:
        meta.update(status="error", error=str(exc))
        JOB.problem("DBMetron", exc)
        if joining:
            JOB.say(
                "Check cluster status and the target host before retrying. Remote operations may continue."
            )
        raise
    finally:
        JOB.phase = "finish"
        meta.update(
            ended=utc(),
            active_after=store.state()["active"],
            error_log=JOB.errorlog.close(),
        )
        write_json(path, meta)
