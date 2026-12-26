"""Loopback-only HTTP service. One experiment can run at a time."""

import re

from flask import Flask, abort, jsonify, request, send_file

from . import __version__, cluster, experiment
from .adapters import ADAPTERS, DEFAULT
from .job import JOB
from .remote import check_node
from .settings import DATA, INTERVAL, LabError, Store, integer, read_json

FILES = ("series.csv", "resources.csv", "run.json", "ycsb.log", "load.log")


def create_app(root=DATA):
    app = Flask(__name__, static_folder="web", static_url_path="/assets")
    app.json.sort_keys = False
    app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024
    stores = {key: Store(db, root) for key, db in ADAPTERS.items()}
    runs = stores[DEFAULT].runs

    def current():
        key = request.args.get("engine", DEFAULT)
        if key not in stores:
            raise LabError("Άγνωστη βάση δεδομένων")
        return stores[key]

    def body():
        data = request.get_json()
        if not isinstance(data, dict):
            raise LabError("Χρειάζεται αντικείμενο JSON")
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
            engines={
                key: dict(
                    label=s.db.label,
                    hint=s.db.hint,
                    seed=s.db.seed,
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

    @app.post("/api/config")
    def save():
        with JOB.lock:
            if JOB.busy():
                raise LabError("Περίμενε να ολοκληρωθεί η εργασία")
            return jsonify(current().save(body()))

    @app.post("/api/check")
    def check():
        s = current()
        return jsonify(check_node(s.node(body().get("name")), s.db.container))

    @app.post("/api/cluster/<action>")
    def manage(action):
        s = current()
        b = body()
        with JOB.lock:
            active = s.state()["active"]
            if action == "status":
                if not active:
                    raise LabError("Δεν υπάρχει cluster")
                return jsonify(text=s.db.status(s.node(active[0])))
            if JOB.busy():
                raise LabError("Τρέχει ήδη εργασία")
            if action == "start":
                n = len(s.config()["nodes"])
                if not n:
                    raise LabError("Πρόσθεσε και αποθήκευσε κόμβους")
                JOB.start(
                    s.db.key,
                    "Εκκίνηση",
                    cluster.start,
                    s,
                    integer(b.get("count"), 1, n, "Αρχικοί κόμβοι"),
                )
            elif action == "stop":
                if not active:
                    raise LabError("Δεν υπάρχει cluster")
                JOB.start(s.db.key, "Διακοπή", cluster.stop, s)
            elif action == "wipe":
                names = b.get("names")
                if (
                    not isinstance(names, list)
                    or not names
                    or not all(isinstance(a, str) for a in names)
                ):
                    raise LabError("Δώσε ρητά τους κόμβους για καθαρισμό")
                for name in names:
                    s.node(name)
                if set(active) & set(names) and not set(active) <= set(names):
                    raise LabError(
                        "Αφαίρεσε πρώτα τον κόμβο με πείραμα ή καθάρισε μαζί όλα τα μέλη"
                    )
                JOB.start(
                    s.db.key, "Καθαρισμός", cluster.wipe, s, list(dict.fromkeys(names))
                )
            else:
                abort(404)
        return jsonify(ok=True)

    @app.post("/api/plan")
    def plan():
        s = current()
        return jsonify(experiment.plan(s, s.test(body())))

    @app.post("/api/test")
    def test():
        s = current()
        with JOB.lock:
            b = body()
            t = s.test(b)
            if experiment.plan(s, t)["load"] and b.get("confirm_load") is not True:
                raise LabError(
                    "Επιβεβαίωσε την αντικατάσταση των δεδομένων του πειράματος."
                )
            JOB.start(s.db.key, "Πείραμα", experiment.run, s, t)
        return jsonify(ok=True)

    @app.post("/api/cancel")
    def cancel():
        if JOB.busy() and current().db.key == JOB.engine:
            JOB.cancelled.set()
        return jsonify(ok=True)

    @app.get("/api/job")
    def job():
        s = current()
        with JOB.lock:
            visible = JOB.engine in ("", s.db.key)
            return jsonify(
                title=JOB.title,
                status=JOB.status,
                phase=JOB.phase,
                engine=JOB.engine,
                log=JOB.log[-400:] if visible else [],
                series=JOB.series[-720:] if visible else [],
                latest=JOB.latest.copy() if visible else {},
                run_id=JOB.run_id,
                state=s.state(),
            )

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
            items.append(meta)
        return jsonify(items)

    @app.get("/api/runs/<rid>/<name>")
    def download(rid, name):
        if not re.fullmatch(r"[\w-]+", rid) or name not in FILES:
            abort(404)
        path = runs / rid / name
        if not path.is_file() or path.resolve().parent.parent != runs.resolve():
            abort(404)
        return send_file(path, as_attachment=True, download_name=f"{rid}_{name}")

    return app
