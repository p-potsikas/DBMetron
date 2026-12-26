"""Controller for explicit, single-node Cassandra maintenance."""

import ipaddress
import json
import re
import shlex
from pathlib import Path

from .. import access
from ..remote import sh
from ..settings import LabError
from . import node_agent

SCRIPT = Path(node_agent.__file__).read_text(encoding="utf-8")
PRIVATE = tuple(
    ipaddress.ip_network(block)
    for block in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)
OPTIONS = {
    "info": set(),
    "settings": {"kind", "sudo_password", "elevated"},
    "install": {"kind", "confirm", "sudo_password", "network", "engine"},
    "save": {"kind", "confirm", "sudo_password", "changes", "revision"},
    "restart": {"kind", "confirm", "sudo_password"},
}


def validate(action, args):
    if action not in OPTIONS or set(args) - OPTIONS[action]:
        raise LabError("Unexpected node operation or options.")
    if action == "info":
        return
    if args.get("kind") not in ("native", "docker"):
        raise LabError("Choose Ubuntu or Docker.")
    if action != "settings" and args.get("confirm") is not True:
        raise LabError("Confirm the operation for this node.")
    for key in ("network", "engine", "elevated"):
        if key in args and type(args[key]) is not bool:
            raise LabError("Invalid node option.")
    if "sudo_password" in args:
        access.password(args["sudo_password"])
    if action == "save":
        if not isinstance(args.get("revision"), str) or not re.fullmatch(
            "[a-f0-9]{64}", args["revision"]
        ):
            raise LabError("Reload the node settings.")
        try:
            node_agent.validate_changes(args.get("changes"))
        except node_agent.Refused as exc:
            raise LabError(str(exc)) from None


def execute(node, mode, row, action, args):
    kind = args["kind"]
    secret = args.get("sudo_password")
    params = dict(action=action, kind=kind)
    if not row["python"]:
        raise LabError(
            "Install Python 3 under SSH monitoring setup and check this node again."
        )
    if action == "install":
        if mode != "ip":
            raise LabError("Use Start or Join in the managed Docker lab.")
        if row["database"] != "Not detected":
            raise LabError("Cassandra may already be installed. Check the node again.")
        engine = args.get("engine", False)
        if (kind == "native" or engine) and row["distro"] != "ubuntu":
            raise LabError("Native or Docker engine installation requires Ubuntu.")
        if engine and kind != "docker":
            raise LabError("Unexpected Docker engine selection.")
        if kind == "docker" and not row["docker_cli"] and not engine:
            raise LabError("Select Docker engine installation or prepare Docker first.")
        address = "127.0.0.1"
        if args.get("network"):
            if not any(
                ipaddress.ip_address(node["ip"]) in subnet for subnet in PRIVATE
            ):
                raise LabError("Remote CQL requires a private lab IPv4 address.")
            address = node["ip"]
        params.update(address=address, engine=engine)
    else:
        if row.get("kind") != kind:
            raise LabError("Deployment changed or unavailable. Check this node again.")
        if kind == "docker":
            ident = row.get("container_id") or ""
            if not re.fullmatch("[0-9a-f]{64}", ident):
                raise LabError("Check Docker access and the container ID.")
            params["container_id"] = ident
        if action == "save":
            params.update(changes=args["changes"], revision=args["revision"])
    elevated = bool(
        secret
        or args.get("elevated")
        or (kind == "native" and action != "settings")
        or (kind == "docker" and (row.get("docker_root") or args.get("engine")))
    )
    command = shlex.join(
        ["/usr/bin/python3", "-I", "-B", "-c", SCRIPT, json.dumps(params)]
    )
    if elevated:
        command = "/usr/bin/sudo -n " + command
    try:
        text = sh(
            node,
            command,
            timeout={"install": 2100, "restart": 900}.get(action, 90),
            sudo_password=secret,
        )
        result = json.loads(text.strip().splitlines()[-1])
        if not isinstance(result, dict):
            raise ValueError()
    except (OSError, ValueError, IndexError, LabError):
        raise LabError(
            "Could not run the node operation. Check SSH, sudo and /usr/bin/python3, then check the node again."
        ) from None
    if "error" in result:
        raise LabError(str(result["error"])[:220])
    if action == "settings":
        result["fields"] = {
            k: node_agent.FIELDS[k] for k in result["values"] if k in node_agent.FIELDS
        }
    return result
