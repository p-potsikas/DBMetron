"""Small Linux probe sent over stdin-controlled SSH. JMX uses a temporary class file."""

import json
import os
import re
import select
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


def mount_source(container, target):
    """Host path behind a directory of a container."""
    try:
        info = subprocess.check_output(
            ["docker", "inspect", "-f", "{{json .Mounts}}", container],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        )
        mounts = [
            (m["Destination"].rstrip("/"), m["Source"])
            for m in json.loads(info) or []
            if (target + "/").startswith(m["Destination"].rstrip("/") + "/")
        ]
        if mounts:
            inside, source = max(mounts, key=lambda m: len(m[0]))
            return source + target[len(inside) :]
        # Without a volume, the data is in Docker's own directory.
        return subprocess.check_output(
            ["docker", "info", "-f", "{{.DockerRootDir}}"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        ).strip()
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
        return None


def configured_dirs():
    """Data directories of a Cassandra that runs without Docker."""
    try:
        text = Path("/etc/cassandra/cassandra.yaml").read_text()
        block = re.search(
            r"^data_file_directories:[^\n]*\n((?:[ \t]*(?:#[^\n]*|-[^\n]*)?\n)*)",
            text + "\n",
            re.M,
        )
        found = re.findall(
            r"^[ \t]*-[ \t]*[\"']?(/[^\"'\s#]*)", block[1] if block else "", re.M
        )
        if found:
            return found
    except (OSError, UnicodeDecodeError):
        pass
    for path in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            args = path.read_bytes().decode(errors="replace").split("\0")
        except OSError:
            continue
        if "org.apache.cassandra.service.CassandraDaemon" in args:
            for arg in args:
                if arg.startswith("-Dcassandra.storagedir="):
                    # A tarball starts with a path relative to its own directory.
                    return [os.path.join(path.parent / "cwd", arg.partition("=")[2])]
    return ["/var/lib/cassandra"]


def filesystem(path):
    """Mount point of a path. Its size is readable even if the directory itself is not."""
    best = "/"
    for line in Path("/proc/self/mounts").read_text().splitlines():
        mount = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), line.split(" ")[1])
        if len(mount) > len(best) and (path + "/").startswith(mount + "/"):
            best = mount
    return best


def data_volumes(container):
    """One path per filesystem that holds Cassandra data, found once per connection."""
    marker = Path("/etc/dbmetron-cassandra-container")
    try:
        if not container and marker.is_file():
            container = marker.read_text().strip()
        if container:
            source = mount_source(container, "/var/lib/cassandra/data")
            dirs = [source] if source else []
        else:
            dirs = configured_dirs()
        volumes = {}
        for path in dirs:
            real = os.path.realpath(path)
            # A missing directory says nothing about where the data is.
            try:
                os.stat(real)
            except PermissionError:
                pass
            except OSError:
                continue
            mount = filesystem(real)
            volumes[mount] = mount
        return sorted(volumes)
    except (OSError, IndexError, UnicodeDecodeError):
        return []


def space(volumes):
    """Free and total bytes from filesystem metadata. Reads no files."""
    try:
        stats = [os.statvfs(path) for path in volumes]
    except OSError:
        return None
    if not stats:
        return None
    return dict(
        free=sum(s.f_bavail * s.f_frsize for s in stats),
        total=sum(s.f_blocks * s.f_frsize for s in stats),
        path=" ".join(volumes),
    )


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
        disks=disks(),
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


def disks():
    """Aggregate only whole leaf devices. Skip partitions, RAID and device mapper layers."""
    devices = {}
    try:
        for line in Path("/proc/diskstats").read_text().splitlines():
            fields = line.split()
            if len(fields) < 14:
                continue
            name = fields[2]
            path = Path("/sys/block") / name
            if Path("/sys/block").is_dir():
                if (
                    name.startswith(("loop", "ram", "zram", "sr", "dm-", "md"))
                    or not path.is_dir()
                    or any((path / "slaves").iterdir())
                ):
                    continue
            elif not re.fullmatch(
                r"(?:sd|vd|xvd|hd)[a-z]+|nvme[0-9]+n[0-9]+|mmcblk[0-9]+", name
            ):
                continue
            devices[name] = [int(fields[i]) for i in (3, 5, 6, 7, 9, 10, 12)]
    except (OSError, ValueError):
        return {}
    return devices


class Jmx:
    """Run a small transient Java reader in the node's own network namespace."""

    def __init__(self, container, keyspace, code):
        self.p = None
        self.source = container, keyspace, code
        self.ready = False  # A first reading proves that this node allows JMX.
        self.late = False  # An unanswered request is still in the pipe.
        self.retry = None
        self.start()

    def start(self):
        container, keyspace, code = self.source
        self.late = False
        self.retry = None
        if not keyspace or not code:
            return
        try:
            marker = Path("/etc/dbmetron-cassandra-container")
            if not container and marker.is_file():
                container = marker.read_text().strip()
            if container and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", container):
                return
            cmd = (
                [
                    "docker",
                    "--host=unix:///var/run/docker.sock",
                    "exec",
                    "-i",
                    container,
                ]
                if container
                else []
            )
            script = """set -eu
d=$(mktemp -d)
trap 'rm -rf -- "$d"' EXIT
trap 'exit 143' TERM
mkdir "$d/dbmetron"
printf '%s' "$1" | base64 -d > "$d/dbmetron/NodeStats.class"
java_bin=java
for candidate in /usr/lib/jvm/java-17-openjdk-*/bin/java; do
    if [ -x "$candidate" ]; then java_bin="$candidate"; break; fi
done
"$java_bin" -Xms8m -Xmx48m -XX:ActiveProcessorCount=1 -cp "$d" dbmetron.NodeStats "$2"
"""
            self.p = subprocess.Popen(
                cmd + ["sh", "-c", script, "stats", code, keyspace],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except (OSError, ValueError):
            pass

    def read(self):
        if not self.p and self.retry is not None and time.monotonic() >= self.retry:
            self.start()
        if not self.p:
            return {}
        deadline = time.monotonic() + 3
        try:
            if self.late:
                # A paused JVM answers later. Discard that old reading and keep the connection.
                if not self.wait(deadline):
                    return {}
                self.late = False
                if not self.p.stdout.readline():
                    raise OSError("JMX reader stopped")
            self.p.stdin.write(b"sample\n")
            self.p.stdin.flush()
            self.late = not self.wait(deadline)
            if self.late:
                return {}
            line = self.p.stdout.readline().split()
            if line in ([b"listener-unavailable"], [b"access-denied"]):
                self.fail()
                return {"issue": line[0].decode()}
            if len(line) in (8, 12, 13):
                result = {
                    k: int(v)
                    for k, v in zip(
                        (
                            "gc_count",
                            "gc_ms",
                            "compactions",
                            "pending_compactions",
                            "storage_bytes",
                            "compacted_bytes",
                        ),
                        line,
                    )
                    if v.isdigit()
                }
                if re.fullmatch(rb"[a-f0-9-]{36}", line[6]):
                    result["host_id"] = line[6].decode()
                if re.fullmatch(rb"[A-Za-z0-9._+-]{1,60}", line[7]):
                    result["version"] = line[7].decode()
                for field, value in zip(
                    (
                        "heap_used",
                        "heap_committed",
                        "heap_max",
                        "heap_initial",
                        "data_free_bytes",
                    ),
                    line[8:],
                ):
                    if value.isdigit():
                        result[field] = int(value)
                self.ready = True
                return result
        except (OSError, ValueError):
            pass
        self.fail()
        return {}

    def wait(self, deadline):
        return select.select(
            [self.p.stdout], [], [], max(0, deadline - time.monotonic())
        )[0]

    def fail(self):
        """Reconnect after a restart. Leave nodes alone that never provided a reading."""
        self.close()
        if self.ready:
            self.retry = time.monotonic() + 15

    def close(self):
        if self.p:
            try:
                self.p.stdin.close()
                self.p.wait(timeout=1)
            except (OSError, subprocess.TimeoutExpired):
                self.p.terminate()
            self.p.stdout.close()
            self.p = None


def main(ip, container, keyspace="", code=""):
    nic = interface(ip)
    group = get_group(container)
    volumes = data_volumes(container)
    stats = Jmx(container, keyspace, code)
    try:
        for _ in sys.stdin:
            if group is None or not group.is_dir():
                group = get_group(container)
            extra = stats.read()
            sample = dict(counters(nic, group), jmx=extra, space=space(volumes))
            print(json.dumps(sample), flush=True)
    finally:
        stats.close()


if __name__ == "__main__":
    main(*sys.argv[1:])
