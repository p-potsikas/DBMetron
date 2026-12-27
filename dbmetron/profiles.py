"""Named experiment settings, and the settings of a saved run in the same form."""

import re

from . import calibration, research
from .experiment import utc
from .settings import LabError, fields, read_json, write_json
from .workloads.mix import configure

LIMIT = 200


def load(store):
    return read_json(store.home / "profiles.json", [])


def named(value):
    name = " ".join(value.split()) if isinstance(value, str) else ""
    if not name or len(name) > 80 or not name.isprintable():
        raise LabError("Enter a profile name of up to 80 characters.")
    return name


def settings(store, data):
    """Keep known experiment fields only. Passwords and confirmations never reach the disk."""
    result = fields(store.test_fields, data)
    result["node"] = None
    if result["action"] != "none":
        node = data.get("node")
        if not isinstance(node, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,30}", node):
            raise LabError("Select a node for this topology change.")
        result["node"] = node
    trial = result.copy()
    configure(trial, data)
    if result["workload"] == "custom":
        result["mix"] = trial["mix"]
        if "maxscanlength" in trial:
            result["maxscanlength"] = trial["maxscanlength"]
    if store.db.key != "cassandra":
        return result

    thread_mode = data.get("thread_mode", "automatic")
    if thread_mode not in ("automatic", "manual"):
        raise LabError("Choose automatic or manual threads.")
    cold = data.get("cold_start", False)
    if type(cold) is not bool:
        raise LabError("Cold start must be true or false.")
    # Same rules as a real run, on a copy. Derived values such as a coverage
    # operation count are left out, because the form calculates them again.
    research.configure(trial, data)
    mode = trial["execution_mode"]
    keys = ["execution_mode", "repetitions", "strict_research", "load_recovery"]
    if mode in ("operations", "hybrid"):
        keys.append("operation_count")
    if mode == "sweep":
        keys.append("sweep_rates")
    if mode == "size_sweep":
        keys += ["dataset_sizes", "size_protocol"]
    if "dataset_passes" in trial:
        keys += ["access_order", "dataset_passes", "coverage_seed"]
    result.update({k: trial[k] for k in keys})
    result.update(
        gb=trial["gb"],
        target=trial["target"],
        warmup=0 if cold else trial["warmup"],
        distribution=trial["distribution"],
        reload=True,
        thread_mode=thread_mode,
        cold_start=cold,
    )
    if thread_mode == "automatic":
        result["calibration"] = calibration.settings(
            data.get("calibration", calibration.DEFAULTS),
            automatic=True,
            gb=trial["gb"],
        )
    return result


def save(store, data):
    name = named(data.get("name"))
    if not isinstance(data.get("settings"), dict):
        raise LabError("Expected the experiment settings.")
    items = load(store)
    others = [p for p in items if p["name"] != name]
    if len(others) < len(items) and data.get("replace") is not True:
        raise LabError("A profile with this name exists. Confirm to replace it.")
    if len(others) >= LIMIT:
        raise LabError(f"Delete a profile first. Up to {LIMIT} can be saved.")
    entry = dict(name=name, saved=utc(), settings=settings(store, data["settings"]))
    items = sorted([*others, entry], key=lambda p: p["name"].casefold())
    write_json(store.home / "profiles.json", items)
    return items


def delete(store, name):
    items = load(store)
    rest = [p for p in items if p["name"] != name]
    if len(rest) == len(items):
        raise LabError("This profile no longer exists. Refresh the page.")
    write_json(store.home / "profiles.json", rest)
    return rest


def from_run(store, meta):
    """Restore the settings of a whole experiment, including every run of its series."""
    t = meta.get("test")
    if meta.get("kind") or not isinstance(t, dict) or "workload" not in t:
        raise LabError("Only experiments can run again.")
    if (
        meta.get("engine", store.db.key) != store.db.key
        or meta.get("connection_mode", "managed") != store.mode
    ):
        raise LabError(
            "This run used a different connection mode. Switch to it in Infrastructure first."
        )
    data = dict(t)
    # A Load retry lowers the count for that attempt only.
    data["load_threads"] = t.get("planned_load_threads", t.get("load_threads"))
    calibrated = t.get("thread_mode") == "shared" or bool(
        t.get("thread_mode") == "automatic"
        and (
            meta.get("measurement", {}).get("thread_counts")
            or meta.get("calibration", {}).get("complete")
        )
    )
    # Calibrating again could pick other counts, and the runs would not be comparable.
    if calibrated or t.get("thread_mode") != "automatic":
        data["thread_mode"] = "manual"
    for key in ("load_threads", "threads"):
        if data.get(key) is None:
            data.pop(key, None)
    return dict(
        settings=settings(store, data),
        calibrated=calibrated,
        nodes=[n["ip"] for n in meta.get("nodes", []) if n.get("ip")],
        defaults=[
            spec["label"]
            for key, spec in store.test_fields.items()
            if key not in data and key != "reload"
        ],
    )
