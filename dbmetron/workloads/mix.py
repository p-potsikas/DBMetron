"""CoreWorkload operation percentages in YCSB property order."""

import re
from decimal import Decimal

OPERATIONS = ("read", "update", "insert", "scan", "readmodifywrite")
PRESETS = {
    key: dict(zip(OPERATIONS, weights))
    for key, weights in {
        "A": (50, 50, 0, 0, 0),
        "B": (95, 5, 0, 0, 0),
        "C": (100, 0, 0, 0, 0),
        "D": (95, 0, 5, 0, 0),
        "E": (0, 0, 5, 95, 0),
        "F": (50, 0, 0, 0, 50),
    }.items()
}


def configure(test, data):
    from ..settings import LabError, integer

    name = test["workload"]
    if name == "custom":
        raw = data.get("mix")
        if not isinstance(raw, dict) or set(raw) != set(OPERATIONS):
            raise LabError("Specify all five custom workload percentages.")
        weights = {}
        for op, value in raw.items():
            if not re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,2})?", str(value)):
                raise LabError(
                    "Each percentage must be between 0 and 100 with up to two decimal places."
                )
            weights[op] = Decimal(str(value))
        if sum(weights.values()) != 100:
            raise LabError("Custom workload percentages must add up to 100%.")
        test["mix"] = {op: float(weights[op]) for op in OPERATIONS}
    else:
        test["mix"] = PRESETS[name].copy()
        if "distribution" not in data:
            test["distribution"] = "latest" if name == "D" else "zipfian"
    if test["mix"]["scan"]:
        test["maxscanlength"] = (
            integer(data.get("maxscanlength", 100), 1, 10000, "Maximum scan length")
            if name == "custom"
            else 100
        )
