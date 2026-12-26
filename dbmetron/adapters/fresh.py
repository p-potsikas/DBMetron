"""Cassandra data reset scoped to datasets that DBMetron created."""

import re

from ..job import JOB
from ..settings import LabError, read_json, write_json
from .cassandra_ip import session, snapshot_option

NAME = re.compile(r"dbmetron_[a-f0-9]{16}")
TRIAL = re.compile(r"dbmetron_tune_[a-f0-9]{20}")
TRIAL_TABLE = re.compile(r"research_data|trial_\d+_\d+|stability_\d+")
COLUMNS = {"y_id", *(f"field{i}" for i in range(10))}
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


def generated(store, name):
    """Accept only complete names that this tool generates, never a bare prefix."""
    return bool(
        NAME.fullmatch(name)
        or TRIAL.fullmatch(name)
        or (store.mode == "managed" and name == "ycsb")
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
    """Add datasets still on the cluster that this controller has no record of."""
    result = owned(store)
    if not result["nodes"]:
        return result
    node = {"port": 9042, **store.node(store.state()["active"][0])}
    ledger = {} if store.mode == "managed" else tracked(store)
    with session(node) as conn:
        for row in conn.execute("SELECT keyspace_name FROM system_schema.keyspaces"):
            name = row.keyspace_name
            if name in result["keyspaces"] or not generated(store, name):
                continue
            try:
                found = verify(conn, name, ledger.get(name, {}).get("table_id"))
            except LabError as exc:
                JOB.say(str(exc))
                continue
            if found is not None:
                result["keyspaces"].append(name)
    result["keyspaces"].sort()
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
        and all(isinstance(n, str) and generated(store, n) for n in names)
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


def verify(conn, name, expected):
    """Return the tables of a benchmark keyspace, or None if it does not exist."""
    if not conn.execute(
        "SELECT keyspace_name FROM system_schema.keyspaces WHERE keyspace_name=%s",
        (name,),
    ).one():
        return None
    tables = list(
        conn.execute(
            "SELECT table_name,id FROM system_schema.tables WHERE keyspace_name=%s",
            (name,),
        )
    )
    names = [t.table_name for t in tables]
    # An interrupted run can leave a keyspace without a table.
    known = (
        all(TRIAL_TABLE.fullmatch(n) for n in names)
        if TRIAL.fullmatch(name)
        else names in ([], ["usertable"])
    )
    if not known or (expected and [str(t.id) for t in tables] != [expected]):
        raise LabError(
            f"{name} has an unexpected table or identity. Review it manually."
        )
    columns = {n: set() for n in names}
    for r in conn.execute(
        "SELECT table_name,column_name FROM system_schema.columns WHERE keyspace_name=%s",
        (name,),
    ):
        columns.setdefault(r.table_name, set()).add(r.column_name)
    if any(found != COLUMNS for found in columns.values()):
        raise LabError(f"Unexpected columns in {name}. Review it manually.")
    for kind in ("views", "types", "functions", "aggregates", "indexes"):
        if conn.execute(
            f"SELECT keyspace_name FROM system_schema.{kind} WHERE keyspace_name=%s LIMIT 1",
            (name,),
        ).one():
            raise LabError(f"Unexpected {kind} in {name}. Review it manually.")
    return names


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
            tables = verify(
                conn, name, retry_id or ledger.get(name, {}).get("table_id")
            )
            if tables is not None:
                current[name] = tables
        JOB.checkpoint()
        store.update(dataset=None)
        clean = bool(current) and snapshot_option(conn)
        for name, tables in current.items():
            JOB.checkpoint()
            JOB.say("Removing previous benchmark data • " + name)
            for table in tables if clean else ():
                conn.execute(
                    f"ALTER TABLE {name}.{table} WITH allow_auto_snapshot = false",
                    timeout=120,
                )
            conn.execute(f"DROP KEYSPACE {name}", timeout=120)
        if not managed:
            for name in selection["keyspaces"]:
                ledger.pop(name, None)
            write_json(store.home / LEDGER, ledger)
    return list(current)
