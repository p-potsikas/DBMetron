"""Opt-in Cassandra process restarts before collecting the first YCSB interval."""

import time

from . import access, provision
from .adapters import cassandra_admin
from .adapters.cassandra_ip import identify_one
from .job import JOB
from .settings import LabError


def credentials(store, data, review):
    if data.get("confirm_restart") != review["nodes"]:
        raise LabError("Confirm the Cassandra restart on every listed node.")
    if store.mode == "ip" and not store.config()["cluster"].get("ssh_user"):
        raise LabError("Connect with SSH monitoring enabled for a cold start.")
    passwords = data.get("sudo_passwords", {})
    if not isinstance(passwords, dict) or set(passwords) - set(review["nodes"]):
        raise LabError("Provide sudo passwords only for the confirmed nodes.")
    for value in passwords.values():
        access.password(value)
    return passwords


def command(store, node, row, action, host_id, passwords):
    args = dict(kind=row["kind"], expected_host_id=host_id)
    if node["ip"] in passwords:
        args["sudo_password"] = passwords[node["ip"]]
    result = cassandra_admin.execute(node, store.mode, row, action, args)
    if not result.get("ready"):
        raise LabError(
            f"{node['ip']} • Check Cassandra readiness and ring status before continuing."
        )


def check(store, nodes, passwords):
    targets = []
    for node in nodes:
        JOB.checkpoint()
        row = provision.inspect(node)
        if row.get("kind") not in ("native", "docker") or (
            store.mode == "managed" and row["kind"] != "docker"
        ):
            raise LabError(
                f"{node['ip']} • Cannot identify a restartable Cassandra deployment over SSH."
            )
        live = identify_one({"port": 9042, **node})
        ident = live["host_id"]
        if node.get("host_id", ident) != ident:
            raise LabError("CQL identity changed before cold start.")
        command(store, node, row, "cold_check", ident, passwords)
        targets.append((node, row, ident))
    known = set(live["peers"]) | {live["host_id"]}
    if known != {item[2] for item in targets}:
        raise LabError(
            "Register every member of this Cassandra cluster before a cold start."
        )
    return targets


def restart(store, targets, passwords, events):
    JOB.phase = "cold"
    for index, (node, row, ident) in enumerate(targets, 1):
        JOB.checkpoint()
        title = f"Cold start · {node['ip']} · {index}/{len(targets)}"
        JOB.step(title, 75, 75)
        JOB.say(title)
        start = time.monotonic()
        command(store, node, row, "restart", ident, passwords)
        live = identify_one({"port": 9042, **node})
        if live["host_id"] != ident:
            raise LabError("Cassandra identity changed after restart. Check the node.")
        events.append(
            dict(
                ip=node["ip"], host_id=ident, seconds=round(time.monotonic() - start, 3)
            )
        )
        JOB.say(f"{node['ip']} • CQL ready after {events[-1]['seconds']:.1f} s")
