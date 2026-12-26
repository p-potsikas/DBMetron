"""Read-only SSH preflight and explicitly approved Ubuntu monitoring dependencies."""

import secrets
import time
from concurrent.futures import ThreadPoolExecutor

from . import metrics
from .remote import sh
from .settings import LabError

PACKAGES = ("python3", "iproute2")
TTL = 600
# POSIX shell keeps diagnosis available on minimal Ubuntu installations.
CHECK = r"""
export LC_ALL=C
ID=unknown
PRETTY_NAME=unknown
if [ -r /etc/os-release ]; then . /etc/os-release; fi
printf 'kernel=%s\ndistro=%s\nos=%s\n' "$(uname -s)" "$ID" "$PRETTY_NAME"
printf 'python3=%s\niproute2=%s\n' "$(command -v python3)" "$(command -v ip)"
printf 'version=%s\n' "$(python3 --version 2>/dev/null)"
if [ -x /usr/bin/apt-get ]; then echo apt=yes; fi
if [ -x /usr/bin/sudo ]; then echo sudo=yes; fi
echo check=complete
"""
UPDATE = "/usr/bin/sudo -n /usr/bin/apt-get update"
INSTALL = "/usr/bin/sudo -n /usr/bin/apt-get install -y --no-install-recommends --no-remove --no-upgrade "


def diagnose(error):
    # Avoid returning remote command output, repository URLs or key paths.
    text = str(error).lower()
    if "host key" in text or "identification has changed" in text:
        return "Verify this host's SSH fingerprint from the controller before retrying."
    if "permission denied" in text:
        return "SSH access denied. Check the user, key and SSH agent."
    if "timed out" in text or "timeout" in text:
        return "SSH timed out. Check the network and port."
    return "Could not complete the SSH check. Verify the address, port and key."


def inspect(node):
    row = dict(
        ip=node["ip"],
        name=node["name"],
        ssh=False,
        os=None,
        python=None,
        iproute2=False,
        missing=[],
        installable=False,
        status="Unreachable",
    )
    try:
        text = sh(node, CHECK, timeout=20)
        values = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
        if values.get("check") != "complete":
            raise ValueError("Incomplete SSH check")
    except (OSError, ValueError, LabError) as exc:
        return dict(row, detail=diagnose(exc))
    missing = [key for key in PACKAGES if not values.get(key)]
    row.update(
        ssh=True,
        os=values.get("os"),
        python=values.get("version") or None,
        iproute2=bool(values.get("iproute2")),
        missing=missing,
        distro=values.get("distro"),
    )
    if values.get("kernel") != "Linux":
        return dict(row, status="Unsupported", detail="Monitoring needs a Linux host.")
    if missing:
        row["status"] = "Missing packages"
        if values.get("distro") != "ubuntu" or values.get("apt") != "yes":
            row["detail"] = (
                "Install these tools manually. Automatic setup requires Ubuntu and APT."
            )
        elif values.get("sudo") != "yes":
            row["detail"] = (
                "sudo is unavailable. Ask the host administrator to install these tools."
            )
        else:
            row["installable"] = True
        return row
    if not row["python"]:
        return dict(row, status="Check failed", detail="Python 3 could not start.")
    return dict(row, status="Available")


def verify(node, container, row):
    if row["status"] != "Available":
        return row
    stream = None
    try:
        stream = metrics.Stream(node, container)
        first = stream.sample()
        time.sleep(1)
        sample = metrics.delta(first, stream.sample())
        if (
            not {"cpu_pct", "ram_used_mib", "ram_pct", "rx_mbps", "tx_mbps"}
            <= sample.keys()
        ):
            raise ValueError("Incomplete counter sample")
        return dict(row, status="Verified", sample=sample)
    except Exception:
        return dict(
            row,
            status="Probe failed",
            detail="Check Python 3, Linux /proc access and the interface for this IP.",
        )
    finally:
        if stream is not None:
            stream.close()


def install(node, container, approved):
    row = inspect(node)
    if not row["installable"] or row["missing"] != approved:
        return dict(
            row,
            detail="The host changed. Check nodes again before installing.",
            installable=False,
        )
    # Construct only fixed commands from server-owned package names.
    packages = [p for p in PACKAGES if p in row["missing"]]
    try:
        sh(node, UPDATE, timeout=180)
        sh(node, INSTALL + " ".join(packages), timeout=420)
    except (OSError, LabError) as exc:
        text = str(exc).lower()
        reason = (
            "Non-interactive sudo denied. Ask the administrator to install the listed packages."
            if any(
                k in text
                for k in ("password", "sudoers", "not allowed", "a terminal", "sudo:")
            )
            else "Could not complete APT setup. Check SSH, package sources and locks, then check nodes again."
        )
        return dict(row, status="Install failed", detail=reason, installable=False)
    checked = verify(node, container, inspect(node))
    if checked["missing"]:
        checked.update(
            installable=False,
            detail="APT returned successfully but tools are still missing. Check the SSH PATH.",
        )
    return checked


class Provisioner:
    """One short-lived review per controller. The API serializes check and install requests."""

    def __init__(self):
        self.plan = None

    def request(self, store, action, body):
        if action not in ("check", "verify", "install"):
            raise LabError("Unknown provisioning action.")
        allowed = {"connection"}
        if action == "install":
            allowed.update(("token", "selected", "confirm"))
        if set(body) - allowed:
            raise LabError("Unexpected setup options.")
        connection = body.get("connection", {})
        if not isinstance(connection, dict):
            raise LabError("Invalid connection settings.")
        if store.mode == "ip":
            if set(connection) - {
                "ips",
                "ssh_port",
                "ssh_key",
                "ssh_user",
                "ssh_users",
                "port",
            }:
                raise LabError("Unexpected SSH settings.")
            nodes = store.endpoints(connection)
        else:
            if connection:
                raise LabError("Save managed hosts before checking them.")
            nodes = store.config()["nodes"]
        if not nodes or any(not node["user"] for node in nodes):
            raise LabError("Provide a node and SSH username first.")
        scope = (store.job_key, nodes)
        container = store.db.container
        if action == "install":
            plan = self.plan
            if (
                not plan
                or plan["scope"] != scope
                or plan["expires"] <= time.monotonic()
                or body.get("token") != plan["token"]
                or body.get("confirm") is not True
            ):
                raise LabError(
                    "Review a fresh check and confirm installation for these hosts."
                )
            selected = body.get("selected")
            if (
                not isinstance(selected, list)
                or not selected
                or any(
                    not isinstance(ip, str) or ip not in plan["packages"]
                    for ip in selected
                )
                or len(set(selected)) != len(selected)
            ):
                raise LabError("Select only eligible addresses from the reviewed plan.")
            self.plan = None

            def handle(node):
                ip = node["ip"]
                if ip in selected:
                    return install(node, container, plan["packages"][ip])
                return dict(plan["rows"][ip], installable=False)
        else:
            self.plan = None

            def handle(node):
                row = inspect(node)
                return verify(node, container, row) if action == "verify" else row

        with ThreadPoolExecutor(max_workers=4 if action != "install" else 2) as pool:
            rows = list(pool.map(handle, nodes))
        pending = {r["ip"]: r["missing"] for r in rows if r["installable"]}
        token = None
        if action != "install" and pending:
            token = secrets.token_urlsafe(32)
            self.plan = dict(
                token=token,
                scope=scope,
                expires=time.monotonic() + TTL,
                packages=pending,
                rows={r["ip"]: r for r in rows},
            )
        return dict(rows=rows, token=token)
