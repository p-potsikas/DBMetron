"""Read-only Linux hardware inventory, sent over SSH without installing an agent."""

import json
import platform
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path


def read(path):
    try:
        return Path(path).read_text(errors="replace").strip()
    except OSError:
        return ""


def command(*args):
    try:
        return subprocess.check_output(
            args, stderr=subprocess.DEVNULL, timeout=4, universal_newlines=True
        ).strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return ""


def positive(value):
    try:
        n = int(value)
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None


def cpu():
    info = read("/proc/cpuinfo")
    model = re.search(r"^(?:model name|Hardware)\s*:\s*(.+)", info, re.M)
    proc = Path("/sys/devices/system/cpu")
    cores = set()
    for path in proc.glob("cpu[0-9]*/topology"):
        socket = read(path / "physical_package_id")
        core = read(path / "core_id")
        if socket.isdigit() and core.isdigit():
            cores.add((socket, core))
    if not cores:
        for record in info.split("\n\n"):
            socket = re.search(r"^physical id\s*:\s*(\d+)", record, re.M)
            core = re.search(r"^core id\s*:\s*(\d+)", record, re.M)
            if socket and core:
                cores.add((socket[1], core[1]))
    freq = re.search(r"^cpu MHz\s*:\s*(\d+(?:\.\d+)?)", info, re.M)
    maximum = positive(read(proc / "cpu0/cpufreq/cpuinfo_max_freq"))
    return dict(
        model=model[1].strip() if model else None,
        architecture=platform.machine(),
        physical_cores=len(cores) or None,
        logical_cpus=positive(command("nproc", "--all"))
        or len(re.findall(r"^processor\s*:", info, re.M))
        or None,
        current_mhz=float(freq[1]) if freq else None,
        max_mhz=maximum / 1000 if maximum else None,
    )


def storage(data_dir):
    drives = []
    try:
        records = json.loads(
            command("lsblk", "-J", "-b", "-d", "-o", "NAME,TYPE,SIZE,ROTA,TRAN,MODEL")
        ).get("blockdevices", [])
    except (ValueError, AttributeError):
        records = []
    source = "lsblk"
    if not records:
        source = "proc_partitions"
        for line in read("/proc/partitions").splitlines():
            fields = line.split()
            if len(fields) != 4 or not fields[2].isdigit():
                continue
            name = fields[3]
            if re.fullmatch(
                r"(?:[svh]d[a-z]+|xvd[a-z]+|nvme\d+n\d+|pmem\d+|mmcblk\d+)", name
            ):
                records.append(dict(name=name, type="disk", size=int(fields[2]) * 1024))
    for disk in records:
        if disk.get("type") != "disk":
            continue
        name = disk.get("name", "")
        kind = "unknown"
        if name.startswith("nvme") or disk.get("tran") == "nvme":
            kind = "NVMe"
        elif (
            name.startswith(("vd", "xvd"))
            or "virtual" in (disk.get("model") or "").lower()
        ):
            kind = "virtual"
        elif disk.get("rota") in (False, "0"):
            kind = "SSD"
        elif disk.get("rota") in (True, "1"):
            kind = "HDD"
        drives.append(
            dict(
                device=name,
                type=kind,
                model=disk.get("model") or None,
                capacity_bytes=positive(disk.get("size")),
                transport=disk.get("tran") or None,
            )
        )
    result = dict(devices=drives, source=source, data_filesystem=None)
    if data_dir:
        try:
            usage = shutil.disk_usage(data_dir)
            result["data_filesystem"] = dict(
                capacity_bytes=usage.total,
                free_bytes=usage.free,
                mount=command("findmnt", "-no", "TARGET", "-T", data_dir) or None,
            )
        except OSError:
            pass
    return result


def network(ip):
    for line in command("ip", "-o", "-4", "addr", "show").splitlines():
        words = line.split()
        if len(words) > 3 and words[3].split("/")[0] == ip:
            name = words[1].split("@")[0]
            root = Path("/sys/class/net") / name
            return dict(
                interface=name,
                mtu=positive(read(root / "mtu")),
                link_mbps=positive(read(root / "speed")),
            )
    if ip.startswith("127."):
        return dict(
            interface="lo", mtu=positive(read("/sys/class/net/lo/mtu")), link_mbps=None
        )
    return dict(interface=None, mtu=None, link_mbps=None)


def virtualization():
    try:
        p = subprocess.run(
            ["systemd-detect-virt"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            universal_newlines=True,
            timeout=3,
        )
        kind = p.stdout.strip()
        if p.returncode == 0 and kind:
            return dict(
                type="container"
                if command("systemd-detect-virt", "--container")
                else "vm",
                technology=kind,
            )
        if p.returncode == 1 and kind == "none":
            return dict(type="physical", technology=None)
    except (OSError, subprocess.SubprocessError):
        pass
    if Path("/.dockerenv").exists():
        return dict(type="container", technology="docker")
    return dict(type="unknown", technology=None)


def inspect(ip, data_dir, container):
    release = {}
    for line in read("/etc/os-release").splitlines():
        key, _, raw = line.partition("=")
        if key in ("ID", "VERSION_ID", "PRETTY_NAME"):
            try:
                release[key] = " ".join(shlex.split(raw))
            except ValueError:
                continue
    ram = re.search(r"^MemTotal:\s*(\d+)", read("/proc/meminfo"), re.M)
    sync = command("timedatectl", "show", "-p", "NTPSynchronized", "--value")
    runtime = {}
    if container:
        runtime["image"] = (
            command("docker", "inspect", "-f", "{{.Config.Image}}", container) or None
        )
        if runtime["image"]:
            runtime["version"] = (
                command("docker", "exec", container, "printenv", "CASSANDRA_VERSION")
                or None
            )
    return dict(
        os=dict(
            distribution=release.get("ID"),
            version=release.get("VERSION_ID"),
            name=release.get("PRETTY_NAME"),
            kernel=platform.release(),
        ),
        cpu=cpu(),
        ram_total_bytes=int(ram[1]) * 1024 if ram else None,
        storage=storage(data_dir),
        network=network(ip),
        virtualization=virtualization(),
        ntp_synchronized={"yes": True, "no": False}.get(sync),
        python_version=platform.python_version(),
        runtime=runtime,
    )


if __name__ == "__main__":
    print(json.dumps(inspect(*sys.argv[1:]), allow_nan=False))
