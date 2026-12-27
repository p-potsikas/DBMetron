"""Cassandra data reset. Removes every confirmed keyspace except Cassandra's own."""

import re

from ..job import JOB
from ..settings import LabError, read_json, write_json
from .cassandra_ip import session, snapshot_option

NAME = re.compile(r"dbmetron_[a-f0-9]{16}")
KEYSPACE = re.compile(r"[A-Za-z0-9_]{1,222}")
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


def removable(name):
    """The cluster cannot run without its system keyspaces. Everything else is data."""
    return bool(KEYSPACE.fullmatch(name)) and not re.match(
        r"system(_|$)", name, re.IGNORECASE
    )


def owned(store):
    """Datasets recorded by this controller. Needs no connection to the nodes."""
    nodes = [store.node(n) for n in store.state()["active"]]
    if store.mode == "managed":
        return dict(nodes=[n["ip"] for n in nodes], keyspaces=["ycsb"])
    ids = hosts(nodes)
    names = sorted(
        k for k, v in tracked(store).items() if NAME.fullmatch(k) and v["hosts"] == ids
    )
    return dict(nodes=[n["ip"] for n in nodes], keyspaces=names)


def review(store):
    """Add every other keyspace that takes up space on the cluster."""
    result = owned(store)
    if not result["nodes"]:
        return result
    node = {"port": 9042, **store.node(store.state()["active"][0])}
    with session(node) as conn:
        live = {
            r.keyspace_name
            for r in conn.execute("SELECT keyspace_name FROM system_schema.keyspaces")
            if removable(r.keyspace_name)
        }
    result["keyspaces"] = sorted(live | set(result["keyspaces"]))
    return result


def approved(store, reset):
    """Check a confirmed selection. Every recorded dataset must be part of it."""
    mine = owned(store)
    if not isinstance(reset, dict) or set(reset) != {"nodes", "keyspaces"}:
        return False
    names = reset["keyspaces"]
    return (
        reset["nodes"] == mine["nodes"]
        and isinstance(names, list)
        and all(isinstance(n, str) and removable(n) for n in names)
        and len(set(names)) == len(names)
        and set(mine["keyspaces"]) <= set(names)
    )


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


def tables(conn, name):
    """Return table names with their IDs, or None if the keyspace does not exist."""
    if not conn.execute(
        "SELECT keyspace_name FROM system_schema.keyspaces WHERE keyspace_name=%s",
        (name,),
    ).one():
        return None
    return {
        r.table_name: str(r.id)
        for r in conn.execute(
            "SELECT table_name,id FROM system_schema.tables WHERE keyspace_name=%s",
            (name,),
        )
    }


def reset(store, nodes, selection, retry_id=None):
    if not approved(store, selection):
        raise LabError("The dataset selection changed. Review the experiment again.")
    managed = store.mode == "managed"
    ledger = {} if managed else tracked(store)
    node = {"port": 9042, **nodes[0]}
    with session(node) as conn:
        current = {}
        for name in selection["keyspaces"]:
            JOB.checkpoint()
            if (
                retry_id
                and not managed
                and ledger.get(name, {}).get("table_id") != retry_id
            ):
                raise LabError("The failed Load no longer owns this table.")
            found = tables(conn, name)
            if retry_id and found is not None and found != {"usertable": retry_id}:
                raise LabError(
                    f"{name} has an unexpected table or identity. Review it manually."
                )
            if found is not None:
                current[name] = found
        JOB.checkpoint()
        store.update(dataset=None)
        clean = bool(current) and snapshot_option(conn)
        for name, found in current.items():
            JOB.checkpoint()
            JOB.say("Removing keyspace • " + name)
            for table in found if clean else ():
                conn.execute(
                    f'ALTER TABLE "{name}"."{table}" WITH allow_auto_snapshot = false',
                    timeout=120,
                )
            conn.execute(f'DROP KEYSPACE "{name}"', timeout=120)
        if not managed:
            for name in selection["keyspaces"]:
                ledger.pop(name, None)
            write_json(store.home / LEDGER, ledger)
    return list(current)
