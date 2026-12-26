"""Read bounded Cassandra log segments on a node. Only counts and times leave the host."""

import json
import re
import subprocess
import sys
import time
from pathlib import Path

SYSTEM = Path("/var/log/cassandra/system.log")
LIMIT = 256 * 1024
EVENTS = {
    "Storage full": r"no space left|disk full|out of disk space|disk quota exceeded",
    "Storage error": r"FSWriteError|FSReadError|I/O error|corruptsstable",
    "Out of memory": r"OutOfMemoryError|out of memory|oom.kill",
    "GC pause": r"GCInspector|GC pause|paused the JVM",
    "Write timeout": r"WriteTimeout|write timeout|timed out waiting for.*write",
    "Timeout": r"timed out|TimeoutException|timeout waiting",
    "Dropped messages": r"dropped.*messages|messages were dropped",
    "Overload": r"overloaded|backpressure|rejectedexecution|blocked on allocation",
    "Compaction": r"compaction|compacting",
    "Flush": r"flushing|memtable flush|flushwriter",
    "Service stopped": r"shutting down|stopping cassandra|exited with code",
    "Other error": r"\bERROR\b|exception",
    "Other warning": r"\bWARN\b",
}


def summarize(text):
    result = {}
    for line in text.splitlines():
        for label, pattern in EVENTS.items():
            if not re.search(pattern, line[:4096], re.I):
                continue
            entry = result.setdefault(label, dict(count=0))
            entry["count"] += 1
            stamp = re.search(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d", line[:160])
            if stamp:
                entry["last_node_time"] = stamp[0]
            break
    return result


def probe(container, marker):
    if not marker:
        cursor = dict(epoch=int(time.time()))
        if not container:
            try:
                st = SYSTEM.stat()
                cursor.update(inode=st.st_ino, offset=st.st_size)
            except OSError:
                pass
        return cursor
    if not container and marker.get("inode"):
        try:
            with SYSTEM.open("rb") as f:
                size = f.seek(0, 2)
                if SYSTEM.stat().st_ino != marker["inode"] or size < marker["offset"]:
                    return dict(source="system.log", status="Log rotated", events={})
                f.seek(max(marker["offset"], size - LIMIT))
                text = f.read(LIMIT).decode(errors="replace")
                return dict(
                    source="system.log",
                    status="Tail only" if size - marker["offset"] > LIMIT else "Read",
                    events=summarize(text),
                )
        except OSError:
            pass
    if container:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", container):
            raise ValueError()
        cmd = [
            "docker",
            "--host=unix:///var/run/docker.sock",
            "logs",
            "--timestamps",
            "--tail",
            "800",
            "--since",
            str(marker["epoch"]),
            container,
        ]
    else:
        cmd = [
            "journalctl",
            "--no-pager",
            "-q",
            "-o",
            "short-iso",
            "-u",
            "cassandra.service",
            "--since",
            "@" + str(marker["epoch"]),
            "-n",
            "800",
        ]
    p = subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=6, check=True
    )
    return dict(
        source=cmd[0],
        status="Tail only" if p.stdout else "No readable entries",
        events=summarize(p.stdout[-LIMIT:].decode(errors="replace")),
    )


if __name__ == "__main__":
    print(json.dumps(probe(sys.argv[1], json.loads(sys.argv[2]))))
