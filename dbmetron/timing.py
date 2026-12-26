"""Controller-side elapsed time and estimates based on remaining work."""

from math import ceil
from statistics import median
from time import monotonic

from .settings import INTERVAL


def load_rate(calibration):
    """Use the selected load count when available, otherwise the best observed median."""
    selected = (calibration.get("selection") or {}).get("load", {})
    if selected:
        return selected.get("ops")
    groups = {}
    for row in calibration["trials"]:
        if row["phase"] == "load" and row["ok"] and row["ops"] > 0:
            groups.setdefault(row["threads"], []).append(row["ops"])
    return max((median(group) for group in groups.values()), default=None)


def sweep_seconds(calibration, budget, speed, step_elapsed):
    """Estimate unsampled trials and any Research fill. The shared budget caps only this work."""
    if calibration["status"] != "running" or budget is None:
        return 0
    opts = calibration["options"]
    rows = calibration["trials"]
    count = len(opts["threads"]) * opts["repeats"]
    loads = [r for r in rows if r["phase"] == "load"]
    runs = [r for r in rows if r["phase"] == "benchmark"]
    stops = calibration["stops"]
    overhead = max(
        0, calibration["elapsed_s"] - sum(r.get("elapsed_s", 0) for r in rows)
    ) / max(1, len(rows))
    seconds = 0
    if opts.get("sustainable") and not any(
        r["phase"] == "stability" and r["ok"] for r in rows
    ):
        seconds += opts["stability_seconds"] + overhead
    if opts.get("sustainable") and not any(
        r["phase"] == "benchmark_stability" and r["ok"] for r in rows
    ):
        seconds += max(opts["stability_seconds"], opts["seconds"]) + overhead
    if "benchmark" not in stops:
        seconds += (count - len(runs)) * (opts["seconds"] + overhead)
    remaining = 0 if "load" in stops else count - len(loads)
    if opts.get("mode") == "research":
        records = max(
            0,
            opts["records"]
            - sum(
                r.get("insertcount", 0)
                for r in rows
                if r["phase"] in ("load", "fill") and r["ok"]
            ),
        )
    else:
        records = remaining * opts["records"]
    if records:
        if not speed:
            return None
        seconds += records / speed + max(1, remaining) * overhead
    return min(max(0, budget), max(0, seconds - step_elapsed))


class RunTimer:
    """Keep the original plan across browser reloads and edits to the next experiment."""

    def __init__(self, test=None):
        self.started = self.step_start = self.reported_at = monotonic()
        self.finished = None
        self.record_until = None
        self.test = test

    def stop(self):
        if self.finished is None:
            self.finished = monotonic()

    def elapsed(self):
        return round(
            (self.finished if self.finished is not None else monotonic())
            - self.started,
            3,
        )

    def estimate(self, phase, progress, calibration, deadline, now):
        if self.record_until is not None:
            return self.record_until - now, "Based on the requested recording duration."
        step = max(0, now - self.step_start)
        t = self.test
        sweep = 0
        speed = None
        if calibration:
            speed = load_rate(calibration)
            if not speed and progress.get("trial_phase") == "load":
                speed = progress.get("rate")
            sweep = sweep_seconds(
                calibration, None if deadline is None else deadline - now, speed, step
            )
        if t is None:
            if calibration is None:
                return None, "Preparing the run."
            return (
                sweep or None,
                "Based on remaining trials and the calibration time limit.",
            )
        if phase in ("finish", "settle"):
            return None, "Finishing the run and checking the cluster."
        if phase in ("cold", "transition"):
            return (
                None,
                "Waiting for Cassandra. The estimate will resume with the workload.",
            )
        after = t["after"] if t["action"] != "none" else 0
        note = "Excludes setup, restarts, topology changes and final checks."
        if t.get("size_protocol") == "coverage" or t.get("execution_mode") in (
            "operations",
            "hybrid",
        ):
            hybrid = t["execution_mode"] == "hybrid"
            running = phase == "before" and progress.get("unit") == "operations"
            rate = progress.get("rate") if running else t.get("target")
            if running and now - self.reported_at > 2 * INTERVAL:
                rate = None
            left = t["operation_count"] - (progress["current"] if running else 0)
            prediction = left / rate if rate else None
            if hybrid:
                cap = max(0, t["before"] - (step if running else 0))
                prediction = min(cap, prediction) if prediction is not None else cap
            if prediction is None:
                return None, "Waiting for a measured operation rate."
            if running:
                return (
                    prediction,
                    "Based on the latest operation rate and active limits. Shutdown can take longer.",
                )
            if phase == "warmup":
                return max(0, t["warmup"] - step) + prediction, note
            timed = t["warmup"] + prediction
        elif phase in ("warmup", "before", "after"):
            duration = t[phase]
            if progress.get("unit") == "seconds":
                duration -= max(step, progress.get("current", 0))
            if phase == "warmup":
                duration += t["before"]
            return duration + (0 if phase == "after" else after), note
        else:
            timed = (
                t["warmup"]
                + t["before"]
                + after
                + (0 if t.get("cold_start") else INTERVAL)
            )
        if phase == "startup":
            return timed - min(step, INTERVAL), note
        records = t["gb"] * 1_000_000
        if phase == "load":
            done = progress.get("current", 0)
            records = max(0, records - done)
            # Average across status windows to avoid reacting to every short spike.
            if done and records:
                age = max(0, now - self.reported_at)
                if not progress.get("rate") or age > 2 * INTERVAL:
                    return None, "Waiting for a fresh load rate from YCSB."
                speed = done / max(1, self.reported_at - self.step_start)
                records = max(0, records - speed * age)
        if sweep is None or (records and not speed):
            return None, "Waiting for the first load rate from YCSB."
        return sweep + (records / speed if records else 0) + timed, note

    def snapshot(self, job):
        remaining, note = None, ""
        if self.finished is not None:
            if job.status == "done":
                remaining = 0
        else:
            remaining, note = self.estimate(
                job.phase,
                job.progress or {},
                job.calibration,
                job.calibration_deadline,
                monotonic(),
            )
            if remaining is not None:
                remaining = max(1, ceil(remaining))
        return dict(elapsed_s=self.elapsed(), remaining_s=remaining, note=note)
