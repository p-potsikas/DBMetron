"""Persist one pre-measurement hardware snapshot per run, including failed nodes."""

import json
import shlex
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .access import inherit
from .remote import sh
from .settings import write_json

SCRIPT = Path(__file__).with_name("inventory_probe.py").read_text(encoding="utf-8")


def collect(node, container):
    args = [
        "python3",
        "-I",
        "-B",
        "-c",
        SCRIPT,
        node["ip"],
        node.get("data_dir", ""),
        container,
    ]
    output = sh(node, shlex.join(args), timeout=35)
    result = json.loads(output.strip().splitlines()[-1])
    if not isinstance(result, dict) or not all(
        k in result for k in ("cpu", "os", "network", "storage", "virtualization")
    ):
        raise ValueError("Incomplete inventory data.")
    return result


def public_fields(values):
    """Omit the controller's SSH identity filename from downloadable metadata."""
    return {k: v for k, v in values.items() if k != "ssh_key"}


def capture(store, nodes, meta, out):
    db = store.db

    def snapshot(node):
        database = dict(
            engine=db.key,
            name=db.label,
            version=node.get("version"),
            configured_version=meta["cluster"].get("version"),
            host_id=node.get("host_id"),
            datacenter=node.get("datacenter"),
        )
        item = dict(
            node=node["name"],
            ip=node["ip"],
            database=database,
            hardware=None,
            status="ssh_disabled",
        )
        if not meta["measurement"]["host_monitoring"]:
            return item
        try:
            hardware = collect(node, db.container)
            runtime = hardware.pop("runtime", {})
            database["version"] = database["version"] or runtime.get("version")
            database["image"] = runtime.get("image")
            item.update(hardware=hardware, status="collected")
        except Exception:
            # SSH errors can contain private paths or host diagnostics.
            item.update(
                status="unavailable",
                error="Hardware collection failed. Check SSH and Python 3 on this host.",
            )
        return item

    captured = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    with ThreadPoolExecutor(max_workers=4) as pool:
        entries = list(pool.map(inherit(snapshot), nodes))
    document = dict(
        schema_version=1,
        run_id=meta["id"],
        dbmetron_version=__version__,
        captured_utc=captured,
        connection_mode=store.mode,
        kind=meta.get("kind", "experiment"),
        nodes=entries,
    )
    write_json(out / "environment.json", document)
    meta["environment"] = {item["node"]: item["status"] for item in entries}
