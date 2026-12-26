"""SSH transport and host preflight checks."""

import shlex
import subprocess
import time
from pathlib import Path

from .job import JOB
from .settings import SSH, LabError, ssh_options


def ssh_args(node, cmd):
    options = ssh_options(node)
    flags = []
    if options["ssh_port"]:
        flags.extend(["-p", options["ssh_port"]])
    if options["ssh_key"]:
        flags.extend(
            [
                "-o",
                "IdentitiesOnly=yes",
                "-i",
                str(Path.home() / ".ssh" / options["ssh_key"]),
            ]
        )
    return [
        SSH,
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "ForwardAgent=no",
        "-o",
        "ClearAllForwardings=yes",
        "-o",
        "ControlMaster=no",
        "-o",
        "ControlPath=none",
        *flags,
        "-o",
        "ConnectTimeout=6",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=8",
        f"{node['user']}@{node['ip']}",
        cmd,
    ]


def sh(node, cmd, timeout=60, check=True):
    JOB.checkpoint()
    p = subprocess.Popen(
        ssh_args(node, cmd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        text=True,
    )
    end = time.monotonic() + timeout
    try:
        while True:
            try:
                out, err = p.communicate(timeout=1)
                break
            except subprocess.TimeoutExpired:
                JOB.checkpoint()
                if time.monotonic() > end:
                    raise LabError(
                        f"{node['name']} • Command timed out after {timeout} s."
                    )
    finally:
        if p.poll() is None:
            p.kill()
            p.communicate()
    if check and p.returncode:
        raise LabError(
            f"{node['name']} • {(err + chr(10) + out).strip()[-900:] or 'Command failed'}"
        )
    return out


CHECK = r"""
echo "python=$(command -v python3)"
echo "os=$(uname -s) $(uname -r)"
echo "cpu=$(LC_ALL=C lscpu | sed -n 's/^Model name: *//p' | head -1)"
echo "threads=$(nproc --all)"
echo "ram=$(awk '/MemTotal/{printf "%.0f",$2/1048576}' /proc/meminfo)"
echo "swap=$(awk '/SwapTotal/{printf "%.0f",$2/1048576}' /proc/meminfo)"
echo "docker=$(docker version --format '{{.Server.Version}}' 2>/dev/null)"
echo "container=$(docker inspect -f '{{.State.Status}}' NAME 2>/dev/null)"
echo "clock=$(timedatectl show -p NTPSynchronized --value 2>/dev/null)"
echo "free=$(df -BG --output=avail DIR 2>/dev/null | tail -1 | tr -dc 0-9)"
S=$(findmnt -no SOURCE -T DIR 2>/dev/null | head -1)
echo "mount=$(findmnt -no TARGET -T DIR 2>/dev/null | head -1)"
echo "rota=$(lsblk -dno ROTA "$S" 2>/dev/null | tr -dc 01)"
I=$(ip -o -4 addr show | awk -v ip="IPADDR" '{split($4,a,"/"); if (a[1]==ip) {split($2,b,"@");print b[1];exit}}')
echo "interface=$I"
echo "speed=$(cat /sys/class/net/$I/speed 2>/dev/null)"
"""


def check_node(n, container):
    cmd = (
        CHECK.replace("NAME", shlex.quote(container))
        .replace("DIR", shlex.quote(n["data_dir"]))
        .replace("IPADDR", n["ip"])
    )
    kv = dict(l.split("=", 1) for l in sh(n, cmd, 30).splitlines() if "=" in l)
    w = []
    if not kv.get("interface"):
        w.append("No network interface has this IP address.")
    if not kv.get("python"):
        w.append("Python 3 is required for host monitoring.")
    if not kv.get("os", "").startswith("Linux"):
        w.append("The host is not running Linux.")
    if "microsoft" in kv.get("os", "").lower():
        w.append("This host runs WSL. Use a native Linux host for final measurements.")
    if not kv.get("docker"):
        w.append("Docker is unavailable to the SSH user.")
    if not kv.get("free"):
        w.append("The data directory does not exist.")
    if kv.get("rota") == "1":
        w.append("The data directory is on a rotating disk.")
    if kv.get("mount") == "/":
        w.append("The data directory is on the system disk.")
    if kv.get("swap", "0") not in ("0", ""):
        w.append("Swap is enabled.")
    if kv.get("speed", "").isdigit() and int(kv["speed"]) < 1000:
        w.append(f"Network link speed is only {kv['speed']} Mb/s.")
    if kv.get("clock") == "no":
        w.append("The system clock is not synchronized.")
    if kv.get("ram", "").isdigit() and int(kv["ram"]) < n["mem_gb"]:
        w.append("The memory limit exceeds the host's available physical memory.")
    kv["warnings"] = w
    return kv


def net_bytes(n):
    cmd = (
        "I=$(ip -o -4 addr show | awk -v ip="
        + shlex.quote(n["ip"])
        + """ '{split($4,a,"/"); if (a[1]==ip) {split($2,b,"@");print b[1];exit}}'); """
        'test -n "$I" && cat "/sys/class/net/$I/statistics/rx_bytes" "/sys/class/net/$I/statistics/tx_bytes"'
    )
    rx, tx = sh(n, cmd, 20).split()
    return int(rx), int(tx)
