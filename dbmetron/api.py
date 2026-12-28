"""Loopback-only HTTP service. One experiment can run at a time."""

import re
import shutil
import threading
import time

from flask import Flask, abort, g, jsonify, request, send_file

from . import (
    __version__,
    access,
    calibration,
    capacity,
    cleanup,
    client,
    cluster,
    cold,
    diagnostics,
    experiment,
    export,
    indicators,
    metrics,
    profiles,
    recording,
    research,
    storage,
)
from .adapters import ADAPTERS, DEFAULT, IP_ADAPTERS, fresh
from .connections import IPStore
from .job import JOB
from .provision import Provisioner
from .remote import check_node
from .settings import DATA, INTERVAL, LabError, Store, integer, read_json

FILES = (
    "series.csv",
    "calibration.csv",
    "calibration.log",
    "resources.csv",
    "client.csv",
    "run.json",
    "environment.json",
    "monitoring_validation.json",
    "ycsb.log",
    "load.log",
    "warmup.log",
    "failure.json",
    "errors.log",
)


# Settings of the running test for every open dashboard. Reset details stay on the controller.
TEST_FIELDS = (
    "workload",
    "mix",
    "maxscanlength",
    "distribution",
    "access_order",
    "gb",
    "target",
    "threads",
    "load_threads",
    "load_retries",
    "thread_mode",
    "rf",
    "cl",
    "compression",
    "warmup",
    "before",
    "after",
    "action",
    "node",
    "execution_mode",
    "repetitions",
    "operation_count",
    "sweep_rates",
    "dataset_sizes",
    "dataset_passes",
)


def create_app(root=DATA):
    app = Flask(__name__, static_folder="web", static_url_path="/assets")
    app.json.sort_keys = False
    app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024
    stores = {key: Store(db, root) for key, db in ADAPTERS.items()}
    ip_stores = {key: IPStore(db, root) for key, db in IP_ADAPTERS.items()}
    setup = Provisioner()
    sessions = access.Sessions(JOB.busy)
    mutation_lock = threading.Lock()
    runs = stores[DEFAULT].runs

    def current():
        key = request.args.get("engine", DEFAULT)
        mode = request.args.get("mode", "managed")
        if mode == "ip" and key in ip_stores:
            return ip_stores[key]
        if mode != "managed" or key not in stores:
            raise LabError("Unknown database or connection mode.")
        return stores[key]

    def body():
        data = request.get_json()
        if not isinstance(data, dict):
            raise LabError("Expected a JSON object.")
        return data

    @app.before_request
    def guard():
        if request.host.split(":")[0] not in ("127.0.0.1", "localhost"):
            abort(403)
        if request.method == "POST":
            if not request.is_json:
                abort(415)
            if request.headers.get("Origin") not in (
                None,
                request.host_url.rstrip("/"),
            ):
                abort(403)

            if request.path not in (
                "/api/cancel",
                "/api/check",
                "/api/plan",
                "/api/disk",
                "/api/runs/export",
            ):
                if not mutation_lock.acquire(False):
                    raise LabError(
                        "Another setup or controller operation is in progress."
                    )
                g.mutating = True
            g.handle = request.headers.get("X-DBMetron-SSH")
            g.access_token = access.current.set(sessions.resolve(g.handle))

    @app.teardown_request
    def release_operation(error):
        if "access_token" in g:
            access.current.reset(g.pop("access_token"))
        if g.pop("mutating", False):
            mutation_lock.release()

    @app.errorhandler(LabError)
    def lab_error(e):
        return jsonify(error=str(e)), 400

    @app.get("/")
    def index():
        return app.send_static_file("index.html")

    @app.get("/api/engines")
    def engines():
        return jsonify(
            version=__version__,
            interval=INTERVAL,
            default=DEFAULT,
            databases={
                k: dict(
                    label=adapter.label,
                    summary=adapter.summary,
                    modes=[
                        mode
                        for mode, registry in (("ip", ip_stores), ("managed", stores))
                        if k in registry
                    ],
                )
                for k, adapter in {**ADAPTERS, **IP_ADAPTERS}.items()
            },
            ip_engines={
                key: dict(
                    label=s.db.label,
                    seed=False,
                    test=s.test_fields,
                    specific=list(s.db.test_fields),
                    default_port=s.db.default_port,
                    protocol=s.db.protocol,
                    hint=s.db.hint,
                    identity_fields=s.db.identity_fields,
                    namespace_label=s.db.namespace_label,
                )
                for key, s in ip_stores.items()
            },
            running=JOB.engine if JOB.busy() else None,
            engines={
                key: dict(
                    label=s.db.label,
                    hint=s.db.hint,
                    seed=s.db.seed,
                    load_warning=s.db.load_warning,
                    supports_join=s.db.supports_join,
                    cluster=s.db.cluster_fields,
                    node=s.node_fields,
                    test=s.test_fields,
                    specific=list(s.db.test_fields),
                )
                for key, s in stores.items()
            },
        )

    @app.get("/api/config")
    def config():
        return jsonify(current().config())

    @app.post("/api/ssh/login")
    def ssh_login():
        if JOB.busy():
            raise LabError("Wait for the current job to finish.")
        response = jsonify(sessions.login(g.handle, body()))
        response.cache_control.no_store = True
        return response

    @app.post("/api/ssh/logout")
    def ssh_logout():
        if JOB.busy():
            raise LabError("Wait for the current job to finish.")
        sessions.logout(g.handle)
        return jsonify(closed=True)

    @app.post("/api/connect")
    def connect():
        s = current()
        if s.mode != "ip":
            raise LabError("Select Connect by IP.")
        with JOB.lock:
            if JOB.busy():
                raise LabError("Wait for the current job to finish.")
            return jsonify(s.save(body()))

    @app.post("/api/provision/<action>")
    def provision(action):
        if JOB.busy():
            raise LabError("Wait for the current job to finish before checking nodes.")
        return jsonify(setup.request(current(), action, body()))

    @app.post("/api/disk")
    def disk():
        response = jsonify(setup.disk(current()))
        response.cache_control.no_store = True
        return response

    @app.post("/api/node/<action>")
    def node_action(action):
        if JOB.busy():
            raise LabError("Wait for the current job to finish before managing a node.")
        response = jsonify(setup.node_action(current(), action, body()))
        response.cache_control.no_store = True
        return response

    @app.post("/api/config")
    def save():
        if current().mode == "ip":
            raise LabError("Use Check and connect in IP mode.")
        with JOB.lock:
            if JOB.busy():
                raise LabError("Wait for the current job to finish.")
            return jsonify(current().save(body()))

    @app.post("/api/check")
    def check():
        s = current()
        if s.mode == "ip":
            raise LabError("Use Check and connect in IP mode.")
        return jsonify(check_node(s.node(body().get("name")), s.db.container))

    @app.post("/api/cluster/<action>")
    def manage(action):
        s = current()
        if s.mode == "ip":
            raise LabError("Cluster management is disabled in IP mode.")
        b = body()
        with JOB.lock:
            active = s.state()["active"]
            if action == "status":
                if not active:
                    raise LabError("No active cluster.")
                return jsonify(text=s.db.status(s.node(active[0])))
            if JOB.busy():
                raise LabError("A job is already running.")
            if action == "start":
                n = len(s.config()["nodes"])
                if not n:
                    raise LabError("Add and save at least one node first.")
                JOB.start(
                    s.db.key,
                    "Start cluster",
                    cluster.start,
                    s,
                    integer(b.get("count"), 1, n, "Initial node count"),
                )
            elif action == "join":
                target = b.get("name")
                if (
                    not isinstance(target, str)
                    or not target
                    or b.get("confirm_join") is not True
                ):
                    raise LabError("Confirm the managed node join first.")
                nodes = recording.participants(s, target=target)
                if nodes[-1]["ip"] != b.get("ip"):
                    raise LabError(
                        "The target address changed. Refresh Infrastructure."
                    )
                JOB.start(s.job_key, "Join node", recording.run, s, nodes)
            elif action == "stop":
                if not active:
                    raise LabError("No active cluster.")
                JOB.start(s.db.key, "Stop cluster", cluster.stop, s)
            elif action == "wipe":
                names = b.get("names")
                if (
                    not isinstance(names, list)
                    or not names
                    or not all(isinstance(a, str) for a in names)
                ):
                    raise LabError("Explicitly select the nodes to wipe.")
                for name in names:
                    s.node(name)
                if set(active) & set(names) and not set(active) <= set(names):
                    raise LabError(
                        "Remove this node in an experiment first, or wipe all active members together."
                    )
                JOB.start(
                    s.db.key,
                    "Wipe node data",
                    cluster.wipe,
                    s,
                    list(dict.fromkeys(names)),
                )
            else:
                abort(404)
        return jsonify(ok=True)

    @app.post("/api/clean/review")
    def clean_review():
        s = current()
        nodes = cleanup.targets(s, body().get("profile"))
        if JOB.busy():
            raise LabError("Wait for the current job to finish.")
        return jsonify(cleanup.review(s, nodes))

    @app.post("/api/clean")
    def clean():
        s = current()
        data = body()
        with JOB.lock:
            nodes = cleanup.targets(s, data.get("profile"))
            if not fresh.approved(s, data.get("confirm")):
                raise LabError("Review and confirm the exact nodes and keyspaces.")
            JOB.start(
                s.job_key,
                "Clean all data",
                cleanup.run,
                s,
                nodes,
                data["confirm"],
            )
        return jsonify(ok=True)

    @app.post("/api/record")
    def record():
        s = current()
        data = body()
        with JOB.lock:
            nodes = recording.participants(s, data.get("profile"))
            duration = integer(data.get("duration"), 10, 86400, "Recording duration")
            JOB.start(s.job_key, "Host recording", recording.run, s, nodes, duration)
        return jsonify(ok=True)

    @app.post("/api/plan")
    def plan():
        s = current()
        data = body()
        if s.db.key == "cassandra":
            t = s.test({**data, "reload": True})
            execution = research.configure(t, data)
            t["gb"] = max(t.get("dataset_sizes", [t["gb"]]))
            space = None
            if data.get("discover") is True and not JOB.busy():
                options = data.get("calibration")
                space = capacity.forecast(
                    s, t, options and calibration.settings(options, gb=t["gb"])
                )
            return jsonify(
                **experiment.plan(s, t),
                space=space,
                reset=fresh.review(s)
                if data.get("discover") is True
                else fresh.owned(s),
                execution=execution,
            )
        return jsonify(experiment.plan(s, s.test(data)))

    @app.post("/api/calibrate")
    def calibrate():
        s = current()
        data = body()
        with JOB.lock:
            test, options = calibration.validate(s, data)
            JOB.start(
                s.job_key,
                "Thread calibration",
                experiment.calibrate_only,
                s,
                test,
                options,
            )
        return jsonify(ok=True)

    @app.post("/api/test")
    def test():
        s = current()
        with JOB.lock:
            b = body()
            passwords = {}
            if s.db.key == "cassandra":
                t = s.test({**b, "reload": True})
                execution = research.configure(t, b)
                if execution["runs"] > 1 and b.get("confirm_series") != execution:
                    raise LabError(
                        "Confirm the exact sweep settings and number of fresh loads for this series."
                    )
                if t["load_recovery"] and b.get("confirm_recovery") is not True:
                    raise LabError(
                        "Confirm up to two fresh Load retries and removal of their incomplete benchmark data."
                    )
                t["thread_mode"] = b.get("thread_mode", "automatic")
                if t["thread_mode"] == "automatic":
                    if b.get("confirm_calibration") is not True:
                        raise LabError("Confirm automatic thread calibration.")
                    t["calibration"] = calibration.settings(
                        b.get("calibration", calibration.DEFAULTS),
                        automatic=True,
                        gb=t["gb"],
                    )
                elif t["thread_mode"] == "manual":
                    if not {"threads", "load_threads"} <= b.keys():
                        raise LabError("Specify both manual thread counts.")
                else:
                    raise LabError("Choose automatic or manual threads.")
                if not fresh.approved(s, b.get("confirm_reset")):
                    raise LabError(
                        "Review and confirm the exact nodes and keyspaces to reset."
                    )
                t["reset"] = b["confirm_reset"]
                t["cold_start"] = b.get("cold_start") is True
                if t["cold_start"]:
                    passwords = cold.credentials(s, b, t["reset"])
                    t["warmup"] = 0
            else:
                t = s.test(b)
            if experiment.plan(s, t)["load"] and b.get("confirm_load") is not True:
                raise LabError("Confirm the data load before starting the experiment.")
            JOB.start(s.job_key, "Experiment", experiment.run, s, t, passwords)
        return jsonify(ok=True)

    @app.get("/api/profiles")
    def saved_profiles():
        return jsonify(profiles.load(current()))

    @app.post("/api/profiles/save")
    def save_profile():
        return jsonify(profiles.save(current(), body()))

    @app.post("/api/profiles/delete")
    def delete_profile():
        return jsonify(profiles.delete(current(), body().get("name")))

    @app.get("/api/runs/<rid>/settings")
    def run_settings(rid):
        path = runs / rid / "run.json"
        if not re.fullmatch(r"[\w-]+", rid) or path.parent.is_symlink():
            abort(404)
        return jsonify(profiles.from_run(current(), read_json(path, {})))

    @app.post("/api/cancel")
    def cancel():
        if JOB.busy() and current().job_key == JOB.engine:
            JOB.cancelled.set()
        return jsonify(ok=True)

    @app.get("/api/job")
    def job():
        s = current()
        with JOB.lock:
            visible = JOB.engine in ("", s.job_key)
            deadline = JOB.calibration_deadline
            test = JOB.timer.test if visible and JOB.timer else None
            return jsonify(
                title=JOB.title if visible or JOB.busy() else "",
                status=JOB.status if visible or JOB.busy() else "idle",
                phase=JOB.phase if visible else "",
                batch={
                    **JOB.batch,
                    "elapsed_s": JOB.batch.get(
                        "elapsed_s", round(time.monotonic() - JOB.batch["started"], 2)
                    ),
                }
                if visible and JOB.batch
                else None,
                engine=JOB.engine,
                cancelling=JOB.busy() and JOB.cancelled.is_set(),
                test={k: test[k] for k in TEST_FIELDS if k in test} if test else None,
                log=JOB.log[-400:] if visible else [],
                series=JOB.series[-720:] if visible else [],
                latest=JOB.latest.copy() if visible else {},
                kind=JOB.kind if visible else "",
                calibration=JOB.calibration if visible else None,
                calibration_remaining_s=max(0, round(deadline - time.monotonic()))
                if visible and deadline
                else None,
                progress=JOB.progress if visible else None,
                timing=JOB.timer.snapshot(JOB) if visible and JOB.timer else None,
                output=JOB.output.copy() if visible else [],
                thread_settings=experiment.saved_threads(s),
                jmx=metrics.live_jmx(JOB) if visible and JOB.jmx else None,
                hosts=JOB.hosts.copy() if visible else {},
                errors=JOB.errors.copy() if visible else {},
                client=client.live(JOB) if visible else None,
                ycsb=JOB.ycsb.copy() if visible else {},
                storage=storage.snapshot(JOB, test) if visible else None,
                trends={key: list(rows) for key, rows in JOB.trends.items()}
                if visible
                else {},
                run_id=JOB.run_id if visible else None,
                state=s.state(),
            )

    @app.get("/api/job/diagnostics")
    def active_diagnostics():
        phase = request.args.get("phase")
        if phase not in diagnostics.PHASES:
            raise LabError("Choose a measured workload phase.")
        with JOB.lock:
            if current().job_key != JOB.engine or JOB.run_id != request.args.get("run"):
                abort(404)
            if not JOB.run_id:
                abort(404)
            folder = runs / JOB.run_id
            data = JOB.jmx.get(phase, {})
            origin = data.get("origin")
            rows = [row for queue in data.get("hosts", {}).values() for row in queue]
            series = []
            for row in reversed(JOB.series):
                if row.get("phase") == phase:
                    series.append(row.copy())
                    if len(series) == metrics.LIVE_POINTS:
                        break
        return jsonify(
            diagnostics.analyze(series, rows, phase, origin, diagnostics.links(folder))
        )

    @app.get("/api/runs/<rid>/diagnostics")
    def archived_diagnostics(rid):
        phase = request.args.get("phase")
        folder = runs / rid
        if (
            not re.fullmatch(r"[\w-]+", rid)
            or folder.is_symlink()
            or not folder.is_dir()
        ):
            abort(404)
        if phase not in diagnostics.PHASES:
            raise LabError("Choose a measured workload phase.")
        return jsonify(diagnostics.saved(folder, phase))

    @app.get("/api/runs")
    def history():
        items = []
        for path in sorted(runs.glob("*/run.json"), reverse=True):
            if not re.fullmatch(r"[\w-]+", path.parent.name):
                continue
            meta = read_json(path, {})
            if not meta:
                continue
            meta["id"] = path.parent.name
            meta.setdefault("engine", DEFAULT)
            meta.setdefault(
                "database",
                stores[meta["engine"]].db.label
                if meta["engine"] in stores
                else meta["engine"],
            )
            meta["files"] = [k for k in FILES if (path.parent / k).is_file()]
            items.append(indicators.complete(meta, path.parent))
        for study in research.studies(items):
            next(m for m in items if m["id"] == study["ids"][0])["study"] = study
        for group in research.repetitions(items):
            next(m for m in items if m["id"] == group["ids"][0])["group"] = group
        for name, find in (
            ("protocols", indicators.protocols),
            ("scaling", indicators.scaling),
        ):
            for found in find(items):
                rid = found["rows"][0]["ids"][0]
                next(m for m in items if m["id"] == rid)[name] = found
        return jsonify(items)

    @app.get("/api/runs/<rid>/trends")
    def trends(rid):
        path = runs / rid / "resources.csv"
        if (
            not re.fullmatch(r"[\w-]+", rid)
            or path.parent.is_symlink()
            or path.is_symlink()
        ):
            abort(404)
        phase = request.args.get("phase", "")
        if request.args.get("detail") == "all":
            return jsonify(
                hosts=research.trends(path, phase, True),
                fields=research.TIMELINE,
                workload=research.workload_traces(path.with_name("series.csv"), phase),
            )
        return jsonify(research.trends(path, phase))

    @app.post("/api/runs/export")
    def excel():
        data = body()
        output = export.workbook(runs, data.get("ids"), data)
        return send_file(
            output,
            mimetype=export.MIME,
            as_attachment=True,
            download_name="DBMetron-results.xlsx",
            conditional=False,
        )

    @app.post("/api/runs/delete")
    def delete_runs():
        """Remove result folders only. Data on the database nodes stays in place."""
        data = body()
        ids = data.get("ids")
        if (
            not isinstance(ids, list)
            or not ids
            or not all(
                isinstance(rid, str) and re.fullmatch(r"[\w-]+", rid) for rid in ids
            )
            or len(set(ids)) != len(ids)
        ):
            raise LabError("Select saved runs to delete.")
        if data.get("confirm") != ids:
            raise LabError("Confirm the exact runs to delete.")
        with JOB.lock:
            if JOB.busy():
                raise LabError("Wait for the current job to finish before deleting.")
            folders = [runs / rid for rid in ids]
            if any(f.is_symlink() or not (f / "run.json").is_file() for f in folders):
                raise LabError("A selected run is unavailable. Refresh Results.")
            # Ownership of benchmark keyspaces may still be recorded only in these runs.
            if "cassandra" in ip_stores:
                fresh.preserve(ip_stores["cassandra"])
            trash = runs.parent / ".deleted"
            trash.mkdir(exist_ok=True)
            # Rename first. An interrupted removal never leaves half a run in Results.
            for folder in folders:
                folder.rename(trash / folder.name)
        shutil.rmtree(trash, ignore_errors=True)
        return jsonify(deleted=ids)

    @app.get("/api/runs/<rid>/<name>")
    def download(rid, name):
        if not re.fullmatch(r"[\w-]+", rid) or name not in FILES:
            abort(404)
        path = runs / rid / name
        if not path.is_file() or path.resolve().parent.parent != runs.resolve():
            abort(404)
        return send_file(path, as_attachment=True, download_name=f"{rid}_{name}")

    return app
