"""Read-only SSH preflight and explicitly approved Ubuntu monitoring dependencies."""

import re
import secrets
import shlex
import time
import weakref
from concurrent.futures import ThreadPoolExecutor

from . import access, environment, metrics
from .adapters import cassandra_admin, cassandra_check
from .adapters.cassandra_ip import live_tables
from .job import JOB
from .remote import sh
from .settings import LabError

HOST_PACKAGES = ("python3", "iproute2")
PACKAGES = (*HOST_PACKAGES, "openjdk-17-jre-headless", "coreutils")
# Run inside the selected container when Cassandra runs in Docker.
TOOLS = r"""
export LC_ALL=C
java_bin=java
for candidate in /usr/lib/jvm/java-17-openjdk-*/bin/java; do
    if [ -x "$candidate" ]; then java_bin="$candidate"; break; fi
done
"$java_bin" -version 2>&1 | awk -F'"' '/version "/ {print "java=" $2; exit}'
if command -v base64 >/dev/null && command -v mktemp >/dev/null; then echo coreutils=yes; fi
echo tools_checked=yes
"""
RUNTIME = (
    r"""
if [ "$docker_state" = running ]; then
  runtime_id=$(printf '%s\n' "$containers" | awk '$1=="dbmetron-cassandra" || $1=="cassbench" || $2 ~ /(^|\/)cassandra([:@]|$)/ {print $4}')
  case "$runtime_id" in
    *[!0-9a-f]*|"") echo ambiguous=yes ;;
    *) docker --host=unix:///var/run/docker.sock exec "$runtime_id" sh -c """
    + shlex.quote(TOOLS)
    + """ 2>/dev/null ;;
  esac
elif [ "$native" != unknown ]; then
"""
    + TOOLS
    + """
fi
"""
)
# Report each filesystem once, even if several data directories share it.
DF_SUM = r"""
df_sum() { awk 'NR>1 && !seen[$1 $6]++ {total+=$2; free+=$4} END {if (total) print "disk_total_kib=" total "\ndisk_free_kib=" free}'; }
"""
DISK = (
    DF_SUM
    + r"""
disk=
if [ "$docker_state" = running ] && [ -n "$runtime_id" ]; then
  disk=$(docker --host=unix:///var/run/docker.sock exec "$runtime_id" df -Pk /var/lib/cassandra 2>/dev/null | df_sum)
  [ -z "$disk" ] || echo disk_path=/var/lib/cassandra
elif [ "$native" != unknown ]; then
  dirs=$(awk '/^data_file_directories:/ {on=1; next} on && /^[ \t]*-/ {sub(/^[ \t]*-[ \t]*/, ""); gsub(/["\047]/, ""); print $1; next} on && /^[^ \t#]/ {on=0}' /etc/cassandra/cassandra.yaml 2>/dev/null | grep '^/')
  [ -n "$dirs" ] || dirs=/var/lib/cassandra
  # Paths come from the node's own file. Pass them to df as plain arguments.
  disk=$(printf '%s\n' "$dirs" | while IFS= read -r d; do df -Pk -- "$d" 2>/dev/null; done | awk 'NR==1 || !/^Filesystem/' | df_sum)
  [ -z "$disk" ] || printf 'disk_path=%s\n' "$(printf '%s\n' "$dirs" | tr '\n' ' ')"
fi
if [ -z "$disk" ]; then
  disk=$(df -Pk / 2>/dev/null | df_sum)
  echo disk_path=/
fi
printf '%s\n' "$disk"
"""
)
# Benchmark and calibration samples stay free of extra SSH connections.
DISK_PHASES = ("prepare", "reset", "load", "settle", "finish")
TTL = 600
# POSIX shell keeps diagnosis available on minimal Ubuntu installations.
HOST_CHECK = r"""
export LC_ALL=C
printf 'hostname=%s\n' "$(hostname)"
ID=unknown
PRETTY_NAME=unknown
if [ -r /etc/os-release ]; then . /etc/os-release; fi
printf 'kernel=%s\ndistro=%s\nos=%s\n' "$(uname -s)" "$ID" "$PRETTY_NAME"
printf 'python3=%s\niproute2=%s\n' "$(command -v python3)" "$(command -v ip)"
printf 'version=%s\n' "$(python3 --version 2>/dev/null)"
if [ -x /usr/bin/apt-get ]; then echo apt=yes; fi
if [ -x /usr/bin/sudo ]; then echo sudo=yes; fi
"""
CHECKS = {"cassandra": cassandra_check}


def command(engine):
    probe = CHECKS.get(engine)
    return (
        HOST_CHECK
        + (probe.CHECK + RUNTIME + DISK if probe else "")
        + "\necho check=complete\n"
    )


CHECK = command("cassandra")
UPDATE = "/usr/bin/sudo -n /usr/bin/apt-get update"
INSTALL = "/usr/bin/sudo -n /usr/bin/apt-get install -y --no-install-recommends --no-remove --no-upgrade "


def diagnose(error):
    # Avoid returning remote command output, repository URLs or key paths.
    text = str(error).lower()
    if "host key" in text or "identification has changed" in text:
        return "Verify this host's SSH fingerprint from the controller before retrying."
    if "session unavailable" in text:
        return "SSH session unavailable. Enter the node password again."
    if "permission denied" in text:
        return "SSH access denied. Check the username, password or SSH key."
    if "timed out" in text or "timeout" in text:
        return "SSH timed out. Check the network and port."
    return "Could not complete the SSH check. Verify the address, port and key."


def inspect(node, engine="cassandra"):
    row = dict(
        ip=node["ip"],
        name=node["name"],
        ssh=False,
        database="Unknown",
        os=None,
        python=None,
        iproute2=False,
        missing=[],
        installable=False,
        status="Unreachable",
    )
    try:
        text = sh(node, command(engine), timeout=20)
        values = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
        if values.get("check") != "complete":
            raise ValueError("Incomplete SSH check")
    except (OSError, ValueError, LabError) as exc:
        return dict(row, detail=diagnose(exc))
    missing = [key for key in HOST_PACKAGES if not values.get(key)]
    row.update(
        ssh=True,
        database=CHECKS[engine].status(values)
        if engine in CHECKS and values.get("kernel") == "Linux"
        else "Unknown",
        os=values.get("os"),
        python=values.get("version") or None,
        iproute2=bool(values.get("iproute2")),
        missing=missing,
        version=values.get("cassandra_version") or None,
        hostname=values.get("hostname") or None,
        container_id=values.get("container_id") or None,
        docker_cli=values.get("docker_cli") == "yes",
        docker_root=values.get("docker_root") == "yes",
        distro=values.get("distro"),
    )
    total, free = values.get("disk_total_kib", ""), values.get("disk_free_kib", "")
    if total.isdigit() and free.isdigit():
        row.update(
            checked_at=time.time(),
            disk_total_bytes=int(total) * 1024,
            disk_free_bytes=int(free) * 1024,
            disk_path=values.get("disk_path", "").strip() or None,
        )
    if engine == "cassandra" and values.get("kernel") == "Linux":
        if values.get("cassandra_docker") in ("running", "stopped", "managed"):
            row["kind"] = "docker"
        elif values.get("cassandra") in ("active", "inactive", "installed"):
            row["kind"] = "native"
    if values.get("kernel") != "Linux":
        return dict(row, status="Unsupported", detail="Monitoring needs a Linux host.")
    if row.get("kind"):
        java = values.get("java", "")
        major = re.match(r"^(\d{1,3})(?:[.+-]|$)", java)
        row.update(
            java=java or None,
            java_ok=bool(major and int(major[1]) >= 17),
            coreutils=values.get("coreutils") == "yes",
        )
        if values.get("ambiguous") == "yes":
            return dict(
                row,
                status="Check failed",
                detail="Multiple Cassandra containers detected. Select a dedicated host.",
            )
        if row["kind"] == "native" and values.get("tools_checked") == "yes":
            if not row["java_ok"]:
                missing.append("openjdk-17-jre-headless")
            if not row["coreutils"]:
                missing.append("coreutils")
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


GROUPS = {
    "CPU": {"cpu_pct"},
    "RAM": {"ram_used_mib", "ram_pct", "ram_total_mib"},
    "Network": {"rx_mbps", "tx_mbps"},
    "Disk": {"disk_read_mb_s", "disk_write_mb_s", "disk_iops", "disk_util_pct"},
    "JVM GC": {"gc_count", "gc_ms"},
    "Compactions": {"compactions", "pending_compactions", "compacted_mib"},
    "SSTables": {"storage_mib", "storage_ram_pct"},
}


def evaluate(node, row, sample, first, last):
    host = last.get("host_id")
    checks = {
        "SSH": row["ssh"],
        "Cassandra": bool(host)
        and host == first.get("host_id")
        and (not node.get("host_id") or host == node["host_id"]),
        "Python": bool(row.get("python")),
        "iproute2": row.get("iproute2", False),
        "Java 17+": row.get("java_ok", False),
        "Probe tools": row.get("coreutils", False),
        "JMX": bool(host and first.get("host_id")),
        **{name: fields <= sample.keys() for name, fields in GROUPS.items()},
    }
    problems = [k for k, v in checks.items() if not v]
    row.update(checks=checks, passed=not problems, problems=problems, jmx_host_id=host)
    if checks["Cassandra"] and "data_free_bytes" in last:
        row["data_free_bytes"] = last["data_free_bytes"]
    if last.get("version"):
        row["version"] = last["version"]
    if (
        row["status"] == "Verified"
        and problems
        and (row.get("kind") or node.get("_benchmark_keyspace"))
    ):
        row.update(
            status="Incomplete", detail="Unavailable: " + ", ".join(problems) + "."
        )
        if first.get("issue") == "listener-unavailable":
            row["detail"] += (
                " No verified loopback-only listener on port 7199. Review the local JMX branch and runtime overrides."
            )
        elif first.get("issue") == "access-denied":
            row["detail"] += (
                " JMX access denied. Keep authentication and TLS enabled and review permissions."
            )
        elif not host:
            row["detail"] += (
                " Check local JMX on 127.0.0.1:7199, Java, access policy and Docker permissions."
            )
        elif not checks["Cassandra"]:
            row["detail"] += " Cassandra identity does not match the connection."
    return row


def verify(node, container, row):
    stream = None
    if row["status"] != "Available" and not (
        row["status"] == "Missing packages" and row.get("python") and row["iproute2"]
    ):
        return evaluate(node, row, {}, {}, {})
    try:
        if row.get("kind") or container:
            node = dict(
                node, _benchmark_keyspace=node.get("_benchmark_keyspace", "system")
            )
        if row.get("kind") == "docker" and not container:
            ident = row.get("container_id") or ""
            if not re.fullmatch("[0-9a-f]{64}", ident):
                raise ValueError("Invalid container identity")
            container = ident
        stream = metrics.Stream(node, container)
        first = stream.sample()
        time.sleep(1)
        last = stream.sample()
        sample = metrics.delta(first, last)
        if (
            not {"cpu_pct", "ram_used_mib", "ram_pct", "rx_mbps", "tx_mbps"}
            <= sample.keys()
        ):
            raise ValueError("Incomplete counter sample")
        if row["status"] == "Available":
            row = dict(row, status="Verified")
        return evaluate(
            node,
            dict(row, sample=sample),
            sample,
            first.get("jmx", {}),
            last.get("jmx", {}),
        )
    except Exception:
        return evaluate(
            node,
            dict(
                row,
                status="Probe failed",
                detail="Check Python 3, Linux /proc access and the interface for this IP.",
            ),
            {},
            {},
            {},
        )
    finally:
        if stream is not None:
            stream.close()


def install(node, container, approved, secret=None, engine="cassandra"):
    row = inspect(node, engine)
    if not row["installable"] or row["missing"] != approved:
        return dict(
            row,
            detail="The host changed. Run Check monitoring again before installing.",
            installable=False,
        )
    # Construct only fixed commands from server-owned package names.
    packages = [p for p in PACKAGES if p in row["missing"]]
    try:
        options = {"sudo_password": secret} if secret else {}
        sh(node, UPDATE, timeout=180, **options)
        sh(node, INSTALL + " ".join(packages), timeout=420, **options)
    except (OSError, LabError) as exc:
        text = str(exc).lower()
        reason = (
            "Check sudo permissions and the sudo password, then check this host again."
            if secret
            or any(
                k in text
                for k in ("password", "sudoers", "not allowed", "a terminal", "sudo:")
            )
            else "Could not complete APT setup. Check SSH, package sources and locks, then check nodes again."
        )
        return dict(row, status="Install failed", detail=reason, installable=False)
    checked = verify(node, container, inspect(node, engine))
    if checked["missing"]:
        checked.update(
            installable=False,
            detail="APT returned successfully but tools are still missing. Check the SSH PATH.",
        )
    return checked


def disk_command(row):
    """Read the same filesystem as the last full check."""
    paths = (row.get("disk_path") or "").split()
    if not paths or not all(re.fullmatch(r"/[\w./-]*", p) for p in paths):
        return None
    df = "df -Pk -- " + " ".join(paths)
    ident = row.get("container_id") or ""
    if row.get("kind") == "docker" and paths != ["/"]:
        if not re.fullmatch(r"[a-f0-9]{12,64}", ident):
            return None
        df = f"docker --host=unix:///var/run/docker.sock exec {ident} {df}"
    return f"export LC_ALL=C\n{DF_SUM}\n{df} 2>/dev/null | df_sum\n"


class Provisioner:
    """One short-lived review per controller. The API serializes check and install requests."""

    def __init__(self):
        self.plan = None
        self.targets = {}
        self.disks = {}

    def register(self, store, node, row):
        if not row["ssh"] or store.db.key != "cassandra":
            return
        token = secrets.token_urlsafe(32)
        conn = access.client(node)
        self.targets[token] = (
            store.job_key,
            node.copy(),
            (
                row.get("kind"),
                row.get("container_id"),
                row.get("database") == "Not detected",
            ),
            weakref.ref(conn) if conn is not None else None,
            time.monotonic() + TTL,
        )
        row["node_token"] = token
        self.disks[node["ip"]] = (store.job_key, node.copy(), disk_command(row))

    def disk(self, store):
        """Read the free space of the checked nodes. Runs only df, so it can repeat often."""
        if JOB.busy() and JOB.phase not in DISK_PHASES:
            return dict(paused=True, rows=[])

        def read(item):
            _, node, cmd = item
            try:
                text = sh(node, cmd, timeout=10)
                values = dict(ln.split("=", 1) for ln in text.splitlines() if "=" in ln)
                return dict(
                    ip=node["ip"],
                    checked_at=time.time(),
                    disk_total_bytes=int(values["disk_total_kib"]) * 1024,
                    disk_free_bytes=int(values["disk_free_kib"]) * 1024,
                )
            except (OSError, KeyError, ValueError, LabError):
                return dict(ip=node["ip"], failed=True)

        items = [
            item
            for item in list(self.disks.values())
            if item[0] == store.job_key and item[2]
        ]
        if not items:
            return dict(paused=False, rows=[])
        with ThreadPoolExecutor(max_workers=4) as pool:
            return dict(paused=False, rows=list(pool.map(access.inherit(read), items)))

    def node_action(self, store, action, data):
        key = data.get("node_token")
        target = self.targets.get(key) if isinstance(key, str) else None
        if not target:
            raise LabError("Check this node again before continuing.")
        scope, node, deployment, session, expires = target
        if (
            scope != store.job_key
            or node["ip"] != data.get("ip")
            or expires <= time.monotonic()
            or (
                session is not None
                and (session() is None or session() is not access.client(node))
            )
            or (session is None and access.client(node) is not None)
            or (store.mode == "managed" and node not in store.config()["nodes"])
        ):
            raise LabError("The host or SSH session changed. Check this node again.")
        args = {k: v for k, v in data.items() if k not in ("node_token", "ip")}
        cassandra_admin.validate(action, args)
        row = inspect(node)
        if not row["ssh"]:
            raise LabError(row["detail"])
        if action == "info":
            try:
                hardware = (
                    environment.collect(node, store.db.container)
                    if row["python"]
                    else None
                )
            except Exception:
                hardware = None
            return dict(row=row, hardware=hardware)
        if deployment != (
            row.get("kind"),
            row.get("container_id"),
            row.get("database") == "Not detected",
        ):
            raise LabError("Deployment changed. Check this node again.")
        if action in (
            "install",
            "save",
            "apply",
            "restore",
            "restart",
            "jmx_apply",
            "jmx_restore",
            "heap_apply",
            "heap_restore",
            "space_clean",
        ):
            del self.targets[key]
            self.plan = None
        if action in ("space_scan", "space_clean"):
            args.update(live_tables(node))
        result = cassandra_admin.execute(node, store.mode, row, action, args)
        if action in (
            "install",
            "save",
            "apply",
            "restore",
            "restart",
            "jmx_apply",
            "jmx_restore",
            "heap_apply",
            "heap_restore",
            "space_clean",
        ):
            row = inspect(node)
            self.register(store, node, row)
            result["row"] = row
        return result

    def request(self, store, action, body):
        if action not in ("check", "verify", "install"):
            raise LabError("Unknown provisioning action.")
        allowed = {"connection"}
        if action == "install":
            allowed.update(("token", "selected", "confirm", "sudo_passwords"))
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
        engine = store.db.key
        scope = (
            store.job_key,
            nodes,
            [
                weakref.ref(conn) if (conn := access.client(n)) is not None else None
                for n in nodes
            ],
        )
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
            passwords = body.get("sudo_passwords", {})
            if not isinstance(passwords, dict) or set(passwords) - set(selected):
                raise LabError("Provide sudo passwords only for selected hosts.")
            for secret in passwords.values():
                access.password(secret)
            self.plan = None

            def handle(node):
                ip = node["ip"]
                if ip in selected:
                    return install(
                        node, container, plan["packages"][ip], passwords.get(ip), engine
                    )
                return dict(plan["rows"][ip], installable=False)
        else:
            self.plan = None

            def handle(node):
                row = inspect(node, engine)
                return verify(node, container, row) if action == "verify" else row

        with ThreadPoolExecutor(max_workers=4 if action != "install" else 2) as pool:
            rows = list(pool.map(access.inherit(handle), nodes))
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
        self.targets.clear()
        self.disks.clear()
        for node, row in zip(nodes, rows, strict=True):
            self.register(store, node, row)
        return dict(rows=rows, token=token)
