"""SSH transport and host preflight checks."""

import os
import select
import shlex
import subprocess
import time
from pathlib import Path

from . import access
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


INPUT_READY = b"__DBMETRON_CONFIG_INPUT__"
PROMPT = b"__DBMETRON_SUDO_PASSWORD__"


def _execute(channel, timeout, check, secret, payload=None):
    deadline = time.monotonic() + timeout
    out, err = bytearray(), bytearray()
    try:
        while True:
            JOB.checkpoint()
            if time.monotonic() > deadline:
                raise LabError("SSH command timed out.")
            if channel.recv_ready():
                out.extend(channel.recv(65536))
            elif channel.recv_stderr_ready():
                err.extend(channel.recv_stderr(65536))
                if secret and PROMPT in err:
                    channel.sendall((secret + "\n").encode())
                    if payload is None:
                        channel.shutdown_write()
                    secret = None
                if payload is not None and INPUT_READY in err:
                    channel.sendall(payload.encode())
                    channel.shutdown_write()
                    payload = None
                    secret = None
            elif channel.exit_status_ready():
                break
            else:
                time.sleep(0.02)
        if channel.recv_exit_status() != 0 and check:
            raise LabError("Remote command failed. Check node permissions.")
        return out.decode(errors="replace")
    except (OSError, EOFError):
        raise LabError("SSH connection interrupted.") from None
    finally:
        channel.close()


def _sudo_prompt(process, secret, deadline, wait_for_input=False):
    """Use a pipe only after sudo requests input. Never pass a password as an argument."""
    pending = b""
    while process.poll() is None:
        if time.monotonic() > deadline:
            raise LabError("sudo prompt timed out.")
        if select.select([process.stderr], [], [], 0.5)[0]:
            data = os.read(process.stderr.fileno(), 4096)
            if not data:
                return
            pending += data
            if wait_for_input and INPUT_READY in pending:
                return
            if secret and PROMPT in pending:
                process.stdin.write(secret + "\n")
                process.stdin.flush()
                if not wait_for_input:
                    return
                secret = None
            pending = pending[-max(len(PROMPT), len(INPUT_READY)) :]


def sh(node, cmd, timeout=60, check=True, *, sudo_password=None, payload=None):
    JOB.checkpoint()
    if sudo_password:
        if not cmd.startswith(
            (
                "/usr/bin/sudo -n /usr/bin/apt-get ",
                "/usr/bin/sudo -n /usr/bin/python3 -I -B -c ",
            )
        ):
            raise LabError("Unexpected sudo command.")
        cmd = cmd.replace("sudo -n ", "sudo -S -p " + PROMPT.decode() + " ", 1)
    channel = access.channel(node, cmd, timeout)
    if channel is not None:
        return _execute(channel, timeout, check, sudo_password, payload)
    p = subprocess.Popen(
        ssh_args(node, cmd),
        stdout=subprocess.DEVNULL
        if sudo_password and "/usr/bin/apt-get " in cmd[:90]
        else subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.PIPE
        if sudo_password or payload is not None
        else subprocess.DEVNULL,
        text=True,
    )
    end = time.monotonic() + timeout
    try:
        if sudo_password:
            _sudo_prompt(p, sudo_password, end, payload is not None)
        while True:
            try:
                out, err = p.communicate(input=payload, timeout=1)
                break
            except subprocess.TimeoutExpired:
                payload = None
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
        if sudo_password:
            raise LabError("sudo or APT failed. Check credentials and permissions.")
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
