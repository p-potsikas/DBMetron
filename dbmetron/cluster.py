"""Engine-independent cluster operations."""

from .job import JOB
from .settings import LabError


def start(store, count):
    cfg = store.config()
    db = store.db
    names = store.state()["active"]
    if names and len(names) != count:
        raise LabError(
            "A cluster with a different node count already exists. Check its status first."
        )
    nodes = [store.node(name) for name in names] if names else cfg["nodes"][:count]
    store.update(stopped=True)
    for n in nodes:
        JOB.say(f"Starting {n['name']} ({n['ip']})")
        db.launch(n, nodes[0], cfg["cluster"])
        if n["name"] not in names:
            names.append(n["name"])
            store.update(active=names)
        db.ready(n, 1800)
        db.tune(n, cfg["cluster"])
    JOB.say(db.status(nodes[0]))
    store.update(stopped=False)


def stop(store):
    store.update(stopped=True)
    for name in store.state()["active"]:
        JOB.say(f"Stopping {name}")
        store.db.stop(store.node(name))


def wipe(store, names):
    active = store.state()["active"]
    if set(active).intersection(names):
        store.update(dataset=None, stopped=True)
    for name in names:
        JOB.say(f"Wiping data on {name}")
        store.db.wipe(store.node(name), store.config()["cluster"])
        active = [a for a in active if a != name]
        store.update(active=active)
    if not active:
        store.update(stopped=False)
