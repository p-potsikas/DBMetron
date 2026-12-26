"""Small Linux probe sent over stdin-controlled SSH. No installation or writes."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path


def interface(ip):
    # Hosts with several interfaces must use the address configured in DBMetron.
    if ip.startswith("127."):
        return "lo"
    for line in subprocess.check_output(
        ["ip", "-o", "-4", "addr", "show"], text=True
    ).splitlines():
        p = line.split()
        if len(p) >= 4 and p[3].split("/")[0] == ip:
            return p[1].split("@")[0]
    raise ValueError(f"No interface with address {ip}")


def get_group(container):
    if not container:
        return None
    try:
        pid = subprocess.check_output(
            ["docker", "inspect", "-f", "{{.State.Pid}}", container],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        ).strip()
        if not pid.isdigit() or int(pid) <= 0:
            return None
        for line in Path("/proc", pid, "cgroup").read_text().splitlines():
            if line.startswith("0::/") and len(line) > 4:
                return Path("/sys/fs/cgroup") / line[4:]
    except (OSError, subprocess.SubprocessError):
        return None


def counters(nic, group):
    with open("/proc/stat") as f:
        cpu = [int(i) for i in f.readline().split()[1:9]]
    mem = {
        p[0].rstrip(":"): int(p[1])
        for p in (l.split() for l in Path("/proc/meminfo").read_text().splitlines())
        if p[0] in ("MemTotal:", "MemAvailable:")
    }
    for line in Path("/proc/net/dev").read_text().splitlines():
        dev, _, stats = line.partition(":")
        if dev.strip() == nic:
            rx, tx = map(int, stats.split()[0:9:8])
            break
    else:
        raise OSError("Interface disappeared: " + nic)
    result = dict(
        at=time.monotonic(),
        cpu=cpu,
        logical_cpus=os.cpu_count(),
        ticks_per_s=os.sysconf("SC_CLK_TCK"),
        used=mem["MemTotal"] - mem["MemAvailable"],
        total=mem["MemTotal"],
        nic=nic,
        rx=rx,
        tx=tx,
    )
    if group:
        try:
            use = dict(
                line.split() for line in (group / "cpu.stat").read_text().splitlines()
            )
            memory = int((group / "memory.current").read_text())
            result.update(cg=group.name, usage=int(use["usage_usec"]), memory=memory)
        except (OSError, KeyError, ValueError):
            pass
    return result


def main(ip, container):
    nic = interface(ip)
    group = get_group(container)
    for _ in sys.stdin:
        if group is None or not group.is_dir():
            group = get_group(container)
        print(json.dumps(counters(nic, group)), flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
