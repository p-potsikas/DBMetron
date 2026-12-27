"""Controller for explicit, single-node Cassandra maintenance."""

import ipaddress
import json
import re
import shlex
from pathlib import Path

import yaml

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
    "heap_read": {"kind", "sudo_password", "elevated"},
    "heap_apply": {"kind", "confirm", "revision", "heap", "sudo_password"},
    "heap_restore": {"kind", "confirm", "revision", "backup_id", "sudo_password"},
    "jmx_plan": {"kind", "sudo_password", "elevated"},
    "jmx_apply": {"kind", "sudo_password", "confirm", "revision"},
    "jmx_restore": {"kind", "sudo_password", "confirm", "revision", "backup_id"},
    "info": set(),
    "config": {"kind", "sudo_password", "elevated"},
    "apply": {"kind", "confirm", "sudo_password", "revision", "document", "heap"},
    "restore": {"kind", "confirm", "sudo_password", "revision", "backup_id"},
    "settings": {"kind", "sudo_password", "elevated"},
    "install": {"kind", "confirm", "sudo_password", "network", "engine"},
    "save": {"kind", "confirm", "sudo_password", "changes", "revision"},
    "restart": {"kind", "confirm", "sudo_password"},
    "space_scan": {"kind", "sudo_password", "elevated"},
    "space_clean": {"kind", "confirm", "sudo_password", "items", "elevated"},
}


class ConfigurationLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        result = super().construct_mapping(node, deep)
        if len(result) != len(node.value):
            raise LabError(f"Duplicate YAML key near line {node.start_mark.line + 1}.")
        return result


def validate_yaml(text):
    if (
        not isinstance(text, str)
        or not text.strip()
        or len(text.encode("utf-8", errors="replace")) > 512 * 1024
        or "\0" in text
    ):
        raise LabError("Enter a non-empty Cassandra YAML file up to 512 KiB.")
    try:
        config = yaml.load(text, Loader=ConfigurationLoader)
    except (yaml.YAMLError, ValueError, RecursionError, OverflowError) as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise LabError("Invalid YAML" + where + ".") from None
    if (
        not isinstance(config, dict)
        or not all(isinstance(k, str) for k in config)
        or not isinstance(config.get("cluster_name"), str)
        or not config["cluster_name"].strip()
    ):
        raise LabError("Expected a Cassandra mapping with a non-empty cluster_name.")
    for key in ("native_transport_port", "storage_port", "ssl_storage_port"):
        if key in config and (
            type(config[key]) is not int or not 1 <= config[key] <= 65535
        ):
            raise LabError(f"Check {key}. Use a port from 1 to 65535.")


def validate(action, args):
    if action not in OPTIONS or set(args) - OPTIONS[action]:
        raise LabError("Unexpected node operation or options.")
    if action == "info":
        return
    if args.get("kind") not in ("native", "docker"):
        raise LabError("Choose Ubuntu or Docker.")
    if (
        action not in ("settings", "config", "jmx_plan", "heap_read", "space_scan")
        and args.get("confirm") is not True
    ):
        raise LabError("Confirm the operation for this node.")
    for key in ("network", "engine", "elevated"):
        if key in args and type(args[key]) is not bool:
            raise LabError("Invalid node option.")
    if "sudo_password" in args:
        access.password(args["sudo_password"])
    if action == "space_clean":
        items = args.get("items")
        if (
            not isinstance(items, list)
            or not items
            or not all(isinstance(i, str) and i in node_agent.SPACE for i in items)
            or len(set(items)) != len(items)
        ):
            raise LabError("Select what to remove from this node.")
    if action in (
        "save",
        "apply",
        "restore",
        "jmx_apply",
        "jmx_restore",
        "heap_apply",
        "heap_restore",
    ):
        if not isinstance(args.get("revision"), str) or not re.fullmatch(
            "[a-f0-9]{64}", args["revision"]
        ):
            raise LabError("Reload the node settings.")
        if action == "jmx_apply":
            return
        if action in ("restore", "jmx_restore", "heap_restore"):
            if not isinstance(args.get("backup_id"), str) or not re.fullmatch(
                node_agent.BACKUP_ID, args["backup_id"]
            ):
                raise LabError("Select an existing node backup.")
            return
        if action in ("apply", "heap_apply"):
            if action == "apply":
                validate_yaml(args.get("document"))
            if not isinstance(args.get("heap"), dict):
                raise LabError("Review JVM heap settings.")
            try:
                node_agent.heap_edit(b"", args["heap"])
            except node_agent.Refused as exc:
                raise LabError(str(exc)) from None
            return
        try:
            node_agent.validate_changes(args.get("changes"))
        except node_agent.Refused as exc:
            raise LabError(str(exc)) from None


def execute(node, mode, row, action, args):
    kind = args["kind"]
    secret = args.get("sudo_password")
    params = dict(action=action, kind=kind)
    if args.get("expected_host_id"):
        params["expected_host_id"] = args["expected_host_id"]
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
        if action in (
            "apply",
            "restore",
            "jmx_apply",
            "jmx_restore",
            "heap_apply",
            "heap_restore",
        ):
            params.update(
                {
                    k: args[k]
                    for k in ("revision", "heap", "document", "backup_id")
                    if k in args
                }
            )
        if action in ("space_scan", "space_clean"):
            params.update(live=args["live"], items=args.get("items"))
        if action == "save":
            params.update(changes=args["changes"], revision=args["revision"])
    elevated = bool(
        secret
        or args.get("elevated")
        or (
            kind == "native"
            and action
            not in ("settings", "config", "jmx_plan", "heap_read", "clear_snapshots")
        )
        or (kind == "docker" and (row.get("docker_root") or args.get("engine")))
    )
    secure_input = action in ("config", "apply", "restore")
    command = shlex.join(
        [
            "/usr/bin/python3",
            "-I",
            "-B",
            "-c",
            SCRIPT,
            "--input" if secure_input else json.dumps(params),
        ]
    )
    if elevated:
        command = "/usr/bin/sudo -n " + command
    try:
        text = sh(
            node,
            command,
            timeout={
                "install": 2100,
                "restart": 900,
                "cold_check": 300,
                "clear_snapshots": 900,
                "space_scan": 600,
                "space_clean": 1800,
            }.get(action, 90),
            sudo_password=secret,
            **({"payload": json.dumps(params) + "\n"} if secure_input else {}),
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
