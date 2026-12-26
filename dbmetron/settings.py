"""Local paths, validated fields and isolated state for each database."""

import ipaddress
import json
import os
import re
from copy import deepcopy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = Path(
    os.getenv("DBMETRON_DATA") or os.getenv("LAB_DATA") or ROOT / "labdata"
).resolve()
SSH = os.getenv("DBMETRON_SSH") or os.getenv("LAB_SSH") or "ssh"
PORT = int(os.getenv("DBMETRON_PORT") or os.getenv("LAB_PORT") or 8080)
YCSB = Path(os.getenv("YCSB_HOME", ROOT / "ycsb")).resolve()
INTERVAL = 5


class LabError(Exception):
    """Report a readable configuration or execution error to the operator."""


def read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return deepcopy(default)


def write_json(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False),
        encoding="utf-8",
    )
    tmp.replace(path)


def integer(value, lo, hi, label):
    if isinstance(value, bool) or not re.fullmatch(r"[0-9]{1,12}", str(value).strip()):
        raise LabError(f"{label} • χρειάζεται ακέραιος")
    n = int(value)
    if not lo <= n <= hi:
        raise LabError(f"{label} • επιτρέπεται από {lo} έως {hi}")
    return n


def number(label, default, lo, hi):
    return dict(label=label, type="number", default=default, min=lo, max=hi)


def string(label, default, regex):
    return dict(label=label, type="text", default=default, pattern=regex)


def choice(label, default, options):
    return dict(label=label, type="select", default=default, options=options)


def flag(label, default=False):
    return dict(label=label, type="checkbox", default=default)


def fields(schema, data, prefix=""):
    if not isinstance(data, dict):
        raise LabError("Απαιτείται αντικείμενο JSON")
    result = {}
    for key, s in schema.items():
        value = data.get(key, s["default"])
        label = prefix + s["label"]
        if s["type"] == "number":
            value = integer(value, s["min"], s["max"], label)
        elif s["type"] == "checkbox":
            if not isinstance(value, bool):
                raise LabError(f"{label} • χρειάζεται true ή false")
        else:
            value = str(value if value is not None else "").strip()
            if s["type"] == "select":
                if value not in s["options"]:
                    raise LabError(f"{label} • άγνωστη επιλογή")
            elif not re.fullmatch(s["pattern"], value):
                raise LabError(f"{label} • μη έγκυρη τιμή")
        result[key] = value
    return result


NODE = {
    "name": string("Όνομα", "", r"[A-Za-z0-9_-]{1,30}"),
    "ip": string("Διεύθυνση IP", "", r"[0-9.]{7,15}"),
    "user": string("Χρήστης SSH", "lab", r"[a-z_][a-z0-9_-]{0,31}"),
    "data_dir": string("Φάκελος δεδομένων", "/data", r"/[A-Za-z0-9._/-]+"),
    "cpus": string("Πυρήνες CPU", "0-5", r"[0-9]+(-[0-9]+)?(,[0-9]+(-[0-9]+)?)*"),
    "mem_gb": number("RAM (GiB)", 26, 2, 1024),
}
WORKLOAD = {
    "gb": number("Δεδομένα (GB)", 5, 1, 2000),
    "workload": choice(
        "Φορτίο YCSB",
        "B",
        {
            "A": "A · 50% read / 50% update",
            "B": "B · 95% read / 5% update",
            "C": "C · 100% read",
        },
    ),
    "distribution": choice(
        "Κατανομή", "uniform", {"uniform": "Uniform", "zipfian": "Zipfian"}
    ),
    "threads": number("Threads", 64, 1, 2000),
    "load_threads": number("Threads φόρτωσης", 128, 1, 2000),
    "target": number("Στόχος ops/s (0 = μέγιστο)", 0, 0, 10_000_000),
    "warmup": number("Προθέρμανση (s)", 300, 0, 7200),
    "before": number("Μέτρηση πριν (s)", 600, 10, 14400),
    "after": number("Μέτρηση μετά (s)", 600, 0, 14400),
    "note": string("Σημείωση", "", r".{0,300}"),
    "reload": flag("Νέα φόρτωση δεδομένων"),
}


class Store:
    def __init__(self, adapter, root=DATA):
        self.db = adapter
        self.root = Path(root)
        # One shared history. Never reuse another engine's cluster state.
        self.home = (
            self.root if adapter.legacy_layout else self.root / "engines" / adapter.key
        )
        self.runs = self.root / "runs"
        for p in (self.home, self.runs):
            p.mkdir(parents=True, exist_ok=True)
        self.node_fields = {**NODE, **adapter.node_fields}
        self.test_fields = {
            **WORKLOAD,
            **adapter.test_fields,
            "action": choice("Μετάβαση", "none", adapter.actions),
        }
        if set(NODE) & set(adapter.node_fields) or set(
            WORKLOAD | {"action": None, "node": None}
        ) & set(adapter.test_fields):
            raise ValueError("Database fields overlap shared fields")

    def validate(self, data):
        if not isinstance(data, dict) or not isinstance(data.get("nodes"), list):
            raise LabError("Χρειάζεται λίστα κόμβων")
        if data.get("engine", self.db.key) != self.db.key:
            raise LabError("Λάθος τύπος βάσης")
        cluster = fields(self.db.cluster_fields, data.get("cluster", {}))
        nodes = []
        for i, raw in enumerate(data["nodes"], 1):
            prefix = f"Κόμβος {i} • "
            n = fields(self.node_fields, raw, prefix)
            try:
                n["ip"] = str(ipaddress.IPv4Address(n["ip"]))
            except ValueError:
                raise LabError(prefix + "μη έγκυρη IPv4")
            n["data_dir"] = n["data_dir"].rstrip("/")
            if not n["data_dir"] or any(
                p in (".", "..", "") for p in n["data_dir"].split("/")[1:]
            ):
                raise LabError(prefix + "μη έγκυρος φάκελος")
            self.db.validate_node(n)
            nodes.append(n)
        for k in ("ip", "name"):
            if len({n[k] for n in nodes}) != len(nodes):
                raise LabError(f"Δύο κόμβοι έχουν το ίδιο {k}")
        return dict(engine=self.db.key, cluster=cluster, nodes=nodes)

    def config(self):
        return self.validate(read_json(self.home / "config.json", {"nodes": []}))

    def state(self):
        return {
            "active": [],
            "dataset": None,
            "stopped": False,
            **read_json(self.home / "state.json", {}),
        }

    def update(self, **changes):
        write_json(self.home / "state.json", {**self.state(), **changes})

    def save(self, data):
        c = self.validate(data)
        names = {n["name"]: n for n in c["nodes"]}
        old = {n["name"]: n for n in self.config()["nodes"]}
        for a in self.state()["active"]:
            if (
                a not in names
                or a not in old
                or any(names[a][k] != old[a][k] for k in ("ip", "data_dir"))
            ):
                raise LabError(
                    f"Ο {a} ανήκει στο cluster. Κράτησε το όνομα, την IP και τον φάκελό του."
                )
        write_json(self.home / "config.json", c)
        return c

    def node(self, name):
        for n in self.config()["nodes"]:
            if n["name"] == name:
                return n
        raise LabError(f"Άγνωστος κόμβος {name or 'μετάβασης'}")

    def test(self, data):
        t = fields(self.test_fields, data)
        st = self.state()
        active = st["active"]
        if not active or st["stopped"]:
            raise LabError("Ξεκίνα πρώτα το cluster")
        t["node"] = None
        if t["action"] != "none":
            name = self.node(data.get("node"))["name"]
            if (name in active) != (t["action"] == "remove"):
                raise LabError("Ακατάλληλος κόμβος για τη μετάβαση")
            if t["action"] == "remove" and len(active) < 2:
                raise LabError("Απαιτείται τουλάχιστον ένας κόμβος μετά την αφαίρεση")
            t["node"] = name
        self.db.validate_test(t, active)
        return t
