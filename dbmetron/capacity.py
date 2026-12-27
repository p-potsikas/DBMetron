"""Compare the space a dataset needs with the space each node has after cleaning."""

from concurrent.futures import ThreadPoolExecutor

from . import access, provision, reliability
from .adapters import fresh
from .adapters.cassandra_ip import session
from .settings import LabError


def reclaimable(node):
    """Bytes that cleaning returns on this node: tables and snapshots of removed keyspaces."""
    from cassandra import InvalidRequest

    total = 0
    with session({"port": 9042, **node}) as conn:
        for query in (
            "SELECT keyspace_name AS ks, mebibytes AS size FROM system_views.disk_usage",
            "SELECT keyspace_name AS ks, true_size AS size FROM system_views.snapshots",
        ):
            unit = 2**20 if "mebibytes" in query else 1
            try:
                for row in conn.execute(query, timeout=60):
                    if unit == 1 or fresh.removable(row.ks):
                        total += (row.size or 0) * unit
            except InvalidRequest:
                # Older versions lack one of the views. The estimate is then lower.
                continue
    return total


def look(node):
    row = provision.inspect(node) if node.get("user") else {}
    free = row.get("disk_free_bytes")
    try:
        reclaim = reclaimable(node) if free is not None else 0
    except LabError:
        reclaim = 0
    return dict(name=node["name"], free=free, reclaim=reclaim)


def forecast(store, test, calibration=None):
    """Report each node before anything is deleted. The run checks the space again later."""
    nodes = [store.node(name) for name in store.state()["active"]]
    if not nodes:
        return None
    required, peak = reliability.footprint(test, len(nodes), calibration)
    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(access.inherit(look), nodes))
    for row in rows:
        available = None if row["free"] is None else row["free"] + row["reclaim"]
        row["available"] = available
        row["status"] = reliability.fit(available, required, peak)
    known = [row["available"] for row in rows if row["available"] is not None]
    return dict(
        gb=test["gb"],
        required=required,
        peak=peak,
        nodes=rows,
        # The largest dataset that leaves room for compaction on every node.
        fits_gb=int(min(known) * len(nodes) // (2e9 * test["rf"])) if known else None,
    )
