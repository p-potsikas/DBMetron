"""Dataset growth and disk space of the nodes, live and in the saved result."""

RECORD_BYTES = 1000


def keep(job, name, sample):
    """Called under the job lock. The first reading of a run stays as its start."""
    found = sample.get("space")
    data = (sample.get("jmx") or {}).get("storage_bytes")
    if not found and data is None:
        return
    row = job.space.setdefault(name, {})
    if found:
        free = found["free"]
        row.update(
            start=row.get("start", free),
            free=free,
            lowest=min(row.get("lowest", free), free),
            total=found["total"],
            path=found["path"],
        )
    if data is not None:
        row["data"] = data


def dataset(series, test):
    """Logical size of the confirmed inserts. Replicas and compression are not included."""
    loads = [r for r in series if r["phase"] == "load"]
    loaded = sum(r.get("operations", 0) for r in loads)
    added = sum(r.get("insert_samples", 0) for r in series if r["phase"] != "load")
    return dict(
        target_gb=test["gb"],
        # No Load in this run means that an earlier dataset was reused, or Load has not started.
        loaded_gb=loaded * RECORD_BYTES / 1e9 if loads else None,
        inserted_gb=added * RECORD_BYTES / 1e9,
        records=loaded + added,
    )


def snapshot(job, test=None):
    """Called under the job lock."""
    return dict(
        dataset=dataset(job.series, test) if test and test.get("gb") else None,
        nodes={name: row.copy() for name, row in job.space.items()},
    )
