"""Verify on every node that nothing remains from earlier benchmarks."""

import time

from . import provision
from .adapters import cassandra_admin, fresh
from .adapters.cassandra_ip import session
from .job import JOB
from .settings import LabError

SCHEMA_WAIT = 60


def targets(store, profile=None):
    if store.db.key != "cassandra":
        raise LabError("Data cleaning is unavailable for this database.")
    state = store.state()
    if store.mode == "ip" and (
        not store.config()["nodes"] or profile != store.config()["profile"]
    ):
        raise LabError("Connect to the nodes by IP in Infrastructure first.")
    if not state["active"] or state["stopped"]:
        raise LabError("Start the cluster before cleaning its data.")
    return [store.node(name) for name in state["active"]]


def look(store, node):
    """Read one node's own view. Snapshots need Cassandra 4.1 or later, otherwise None."""
    from cassandra import InvalidRequest

    with session({"port": 9042, **node}) as conn:
        host = conn.execute("SELECT host_id FROM system.local").one().host_id
        peers = {
            str(r.host_id)
            for r in conn.execute("SELECT host_id FROM system.peers")
            if r.host_id
        }
        keyspaces = sorted(
            r.keyspace_name
            for r in conn.execute("SELECT keyspace_name FROM system_schema.keyspaces")
            if fresh.generated(store, r.keyspace_name)
        )
        try:
            snapshots = {}
            for r in conn.execute(
                "SELECT keyspace_name,true_size FROM system_views.snapshots",
                timeout=60,
            ):
                if fresh.generated(store, r.keyspace_name):
                    size = snapshots.get(r.keyspace_name, 0)
                    snapshots[r.keyspace_name] = size + (r.true_size or 0)
        except InvalidRequest:
            snapshots = None
    return dict(
        host_id=str(host), peers=peers, keyspaces=keyspaces, snapshots=snapshots
    )


def review(store, nodes):
    rows = []
    for node in nodes:
        seen = look(store, node)["snapshots"]
        rows.append(
            dict(
                ip=node["ip"],
                snapshots=None if seen is None else len(seen),
                snapshot_bytes=None if seen is None else sum(seen.values()),
            )
        )
    return dict(
        reset=fresh.review(store),
        nodes=rows,
        ssh=store.mode == "managed" or bool(store.config()["cluster"].get("ssh_user")),
    )


def clear_snapshots(store, node, host_id, keyspaces):
    if store.mode == "managed":
        return store.db.clear_snapshots(node, keyspaces)
    if not store.config()["cluster"].get("ssh_user"):
        raise LabError("Enable SSH monitoring to remove old snapshots.")
    row = provision.inspect(node)
    if row.get("kind") not in ("native", "docker"):
        raise LabError("Cannot identify the Cassandra deployment over SSH.")
    cassandra_admin.execute(
        node,
        store.mode,
        row,
        "clear_snapshots",
        dict(kind=row["kind"], expected_host_id=host_id, keyspaces=keyspaces),
    )


def sweep(store, nodes, removed):
    """Wait for every node to drop the data, clear old snapshots and read the result back."""
    rows, known, registered = [], set(), set()
    for index, node in enumerate(nodes, 1):
        JOB.checkpoint()
        JOB.say(f"Checking for leftover data • {node['ip']} ({index}/{len(nodes)})")
        deadline = time.monotonic() + SCHEMA_WAIT
        while set((seen := look(store, node))["keyspaces"]) & set(removed):
            if time.monotonic() > deadline:
                raise LabError(
                    f"{node['ip']} still holds removed benchmark data. Check schema agreement with nodetool describecluster."
                )
            JOB.sleep(1)
        registered.add(seen["host_id"])
        known |= seen["peers"]
        before = seen["snapshots"]
        # Without the snapshot list, only the names removed now are known.
        names = sorted(removed if before is None else before)
        notes = []
        if names:
            try:
                clear_snapshots(store, node, seen["host_id"], names)
                seen = look(store, node)
            except LabError as exc:
                notes.append(str(exc))
        after = seen["snapshots"]
        if after:
            notes.append(
                f"{len(after)} old snapshots remain ({sum(after.values()) / 1e6:,.1f} MB)."
            )
        if seen["keyspaces"]:
            notes.append(
                "Other keyspaces with a DBMetron name remain: "
                + ", ".join(seen["keyspaces"])
                + "."
            )
        row = dict(
            ip=node["ip"],
            clean=not notes,
            cleared_snapshots=len(set(before or ()) - set(after or ())),
            cleared_bytes=sum((before or {}).values()) - sum((after or {}).values()),
            detail=" ".join(notes),
        )
        rows.append(row)
        JOB.say(
            f"{node['ip']} • "
            + ("Clean" if row["clean"] else "Not fully clean. " + row["detail"])
            + (
                f" · cleared {row['cleared_bytes'] / 1e6:,.1f} MB of old snapshots"
                if row["cleared_snapshots"]
                else ""
            )
        )
    if known - registered:
        JOB.say(
            f"{len(known - registered)} cluster members are not registered here. Their old snapshots were not checked."
        )
    return rows


def require_clean(rows):
    failed = [f"{r['ip']} • {r['detail']}" for r in rows if not r["clean"]]
    if failed:
        raise LabError("Some nodes are not fully clean. " + " / ".join(failed))


def run(store, nodes, reset):
    JOB.phase = "reset"
    JOB.step("Clearing benchmark data", 0, 0)
    store.db.preflight(nodes, {"action": "none"}, store.db.status(nodes[0]))
    removed = fresh.reset(store, nodes, reset)
    JOB.say(f"Removed {len(removed)} benchmark keyspaces from the cluster.")
    require_clean(sweep(store, nodes, reset["keyspaces"]))
