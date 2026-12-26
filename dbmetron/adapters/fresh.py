"""Cassandra data reset scoped to the controller's recorded datasets."""

import re

from ..job import JOB
from ..settings import LabError, read_json, write_json
from .cassandra_ip import session, snapshot_option

NAME = re.compile(r"dbmetron_[a-f0-9]{16}")
LEDGER = "datasets.json"


def hosts(nodes):
    return sorted(n["host_id"] for n in nodes)


def tracked(store):
    """Import successful legacy loads once. Never infer ownership from a prefix."""
    path = store.home / LEDGER
    if path.exists():
        return read_json(path, {})
    result = {}
    for file in store.runs.glob("*/run.json"):
        run = read_json(file, {})
        name = (run.get("test") or {}).get("keyspace", "")
        if (
            run.get("connection_mode") == "ip"
            and run.get("engine") == "cassandra"
            and run.get("complete")
            and NAME.fullmatch(name or "")
            and run.get("nodes")
            and all(n.get("host_id") for n in run["nodes"])
        ):
            result[name] = dict(hosts=hosts(run["nodes"]))
    state = read_json(store.home / "state.json", {})
    name = (state.get("dataset") or {}).get("keyspace", "")
    if NAME.fullmatch(name or "") and state.get("identity"):
        result[name] = dict(hosts=state["identity"])
    return result


def preserve(store):
    """Write the ledger before run files, its only source on older installations, disappear."""
    path = store.home / LEDGER
    if not path.exists():
        write_json(path, tracked(store))


def review(store):
    nodes = [store.node(n) for n in store.state()["active"]]
    if store.mode == "managed":
        return dict(nodes=[n["ip"] for n in nodes], keyspaces=["ycsb"])
    ids = hosts(nodes)
    names = sorted(
        k for k, v in tracked(store).items() if NAME.fullmatch(k) and v["hosts"] == ids
    )
    return dict(nodes=[n["ip"] for n in nodes], keyspaces=names)


def table_id(conn, name):
    return str(
        conn.execute(
            "SELECT id FROM system_schema.tables WHERE keyspace_name=%s AND table_name='usertable'",
            (name,),
        )
        .one()
        .id
    )


def remember(store, nodes, name):
    if not NAME.fullmatch(name):
        raise LabError("Invalid benchmark keyspace.")
    with session(nodes[0]) as conn:
        ident = table_id(conn, name)
    ledger = tracked(store)
    ledger[name] = dict(hosts=hosts(nodes), table_id=ident)
    write_json(store.home / LEDGER, ledger)


def verify(conn, name, expected):
    """Check all objects before dropping a previously reviewed namespace."""
    if not conn.execute(
        "SELECT keyspace_name FROM system_schema.keyspaces WHERE keyspace_name=%s",
        (name,),
    ).one():
        return False
    tables = list(
        conn.execute(
            "SELECT table_name,id FROM system_schema.tables WHERE keyspace_name=%s",
            (name,),
        )
    )
    if (
        len(tables) != 1
        or tables[0].table_name != "usertable"
        or (expected and str(tables[0].id) != expected)
    ):
        raise LabError(
            f"{name} has an unexpected table or identity. Review it manually."
        )
    columns = {
        r.column_name
        for r in conn.execute(
            "SELECT column_name FROM system_schema.columns WHERE keyspace_name=%s AND table_name='usertable'",
            (name,),
        )
    }
    if columns != {"y_id", *(f"field{i}" for i in range(10))}:
        raise LabError(f"Unexpected columns in {name}. Review it manually.")
    for kind in ("views", "types", "functions", "aggregates", "indexes"):
        if conn.execute(
            f"SELECT keyspace_name FROM system_schema.{kind} WHERE keyspace_name=%s LIMIT 1",
            (name,),
        ).one():
            raise LabError(f"Unexpected {kind} in {name}. Review it manually.")
    return True


def reset(store, nodes, approved, retry_id=None):
    if approved != review(store):
        raise LabError("The dataset selection changed. Review the experiment again.")
    managed = store.mode == "managed"
    ledger = {} if managed else tracked(store)
    node = {"port": 9042, **nodes[0]}
    with session(node) as conn:
        current = []
        for name in approved["keyspaces"]:
            JOB.checkpoint()
            if (
                retry_id
                and not managed
                and ledger.get(name, {}).get("table_id") != retry_id
            ):
                raise LabError("The failed Load no longer owns this table.")
            if verify(conn, name, retry_id or ledger.get(name, {}).get("table_id")):
                current.append(name)
        JOB.checkpoint()
        store.update(dataset=None)
        clean = bool(current) and snapshot_option(conn)
        if current and not clean:
            JOB.say(
                "This Cassandra version keeps snapshots of dropped tables. Clear them with nodetool to free disk space."
            )
        for name in current:
            JOB.checkpoint()
            JOB.say("Removing previous benchmark data • " + name)
            if clean:
                conn.execute(
                    f"ALTER TABLE {name}.usertable WITH allow_auto_snapshot = false",
                    timeout=120,
                )
            conn.execute(f"DROP KEYSPACE {name}", timeout=120)
        if not managed:
            for name in approved["keyspaces"]:
                ledger.pop(name, None)
            write_json(store.home / LEDGER, ledger)
    return current
