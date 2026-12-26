"""Fixed operations for a single Cassandra host. Runs over SSH with the system Python."""

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

VERSION = "5.0.9"
DIGEST = "beaf3df6342ef1a0ccc83fa80214f250b32c35cfbb1af591b00e3fd539eef0915bc3b89f0e7ae73f6d50cbb03f6075c4e4cf32d3c46ff9c33f745542fcc925df"
HOME = Path("/opt/dbmetron-cassandra")
CONFIG = Path("/etc/cassandra/cassandra.yaml")
UNIT = Path("/etc/systemd/system/cassandra.service")
MARKER = Path("/etc/dbmetron-cassandra-container")
CONTAINER = "dbmetron-cassandra"
FIELDS = {
    "concurrent_reads": ("Concurrent reads", 2, 1024, ""),
    "concurrent_writes": ("Concurrent writes", 2, 1024, ""),
    "concurrent_counter_writes": ("Counter writes", 2, 1024, ""),
    "concurrent_materialized_view_writes": ("Materialized view writes", 2, 1024, ""),
    "read_request_timeout": ("Read timeout", 10, 600000, "ms"),
    "write_request_timeout": ("Write timeout", 10, 600000, "ms"),
    "range_request_timeout": ("Range timeout", 10, 600000, "ms"),
    "request_timeout": ("Request timeout", 10, 600000, "ms"),
    "compaction_throughput": ("Compaction throughput", 0, 100000, "MiB/s"),
    "concurrent_compactors": ("Concurrent compactors", 1, 128, ""),
    "stream_throughput_outbound": ("Streaming throughput", 0, 100000, "MiB/s"),
}


class Refused(Exception):
    pass


def require(condition, message):
    if not condition:
        raise Refused(message)


def run(*args, data=None, timeout=60):
    return subprocess.run(
        args,
        input=data or b"",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=True,
    ).stdout


def docker(*args, **kwargs):
    return run("/usr/bin/docker", "--host=unix:///var/run/docker.sock", *args, **kwargs)


def containers():
    if not Path("/usr/bin/docker").exists():
        require(
            not Path("/var/run/docker.sock").exists() and not shutil.which("docker"),
            "Check the local Docker installation first.",
        )
        return []
    output = docker(
        "ps", "-a", "--no-trunc", "--format", "{{.ID}} {{.Names}} {{.Image}}"
    ).decode()
    found = []
    for line in output.splitlines():
        ident, name, image = line.split(maxsplit=2)
        if name in ("cassbench", CONTAINER) or re.search(
            r"(^|/)cassandra([:@]|$)", image
        ):
            require(re.fullmatch(r"[a-f0-9]{64}", ident), "Unsupported container ID.")
            found.append((ident, name))
    return found


def target(kind):
    if kind == "docker":
        items = containers()
        require(
            len(items) == 1,
            "Expected one local Cassandra container. Check Docker access and container names.",
        )
        ident, name = items[0]
        if MARKER.exists():
            require(
                MARKER.read_text().strip() == ident,
                "The installed container has changed. Check Docker on the host.",
            )
        return ident, name
    require(
        CONFIG.is_file() and not CONFIG.is_symlink() and not CONFIG.parent.is_symlink(),
        "Expected a regular /etc/cassandra/cassandra.yaml on this node.",
    )
    return "", "cassandra.service"


def validate_changes(changes):
    require(
        isinstance(changes, dict) and changes and not set(changes) - set(FIELDS),
        "Select supported settings only.",
    )
    for key, value in changes.items():
        _, low, high, _ = FIELDS[key]
        require(
            type(value) is int and low <= value <= high,
            f"Invalid value for {key}. Expected {low} to {high}.",
        )


def edit(raw, changes):
    """Edit only supported top-level scalars, preserving comments and unrelated YAML."""
    text = raw.decode()
    values = {}
    for key, (_, low, high, unit) in FIELDS.items():
        matches = list(re.finditer(r"^" + key + r"[ \t]*:[^\r\n]*", text, re.M))
        require(
            len(matches) <= 1,
            "Duplicate Cassandra setting. Review the configuration on the node.",
        )
        if not matches:
            continue
        line = matches[0]
        scalar = re.fullmatch(
            r"[^:]+:[ \t]*(\d+)(ms|s|MiB/s)?[ \t]*(?:#.*)?", line.group()
        )
        if not scalar:
            continue
        old_unit = scalar[2] or ""
        if old_unit != unit and not (old_unit == "s" and unit == "ms"):
            continue
        values[key] = int(scalar[1]) * (1000 if old_unit == "s" else 1)
        if key in changes:
            start = line.start() + scalar.start(1)
            end = line.start() + scalar.end(1) + len(old_unit)
            text = text[:start] + str(changes[key]) + unit + text[end:]
    require(
        not set(changes) - set(values),
        "The selected settings are no longer available. Reload the configuration.",
    )
    return values, text.encode()


def revision(raw, ident):
    return hashlib.sha256(ident.encode() + b"\0" + raw).hexdigest()


def read_config(ident):
    return docker("exec", ident, "cat", str(CONFIG)) if ident else CONFIG.read_bytes()


def write_native(raw, new, backup, path=None):
    path = path or CONFIG
    stat = path.stat()
    require(
        stat.st_nlink == 1 and path.read_bytes() == raw,
        "The settings changed. Reload them.",
    )
    with backup.open("xb") as file:
        os.fchmod(file.fileno(), 0o600)
        file.write(raw)
    with tempfile.NamedTemporaryFile(dir=CONFIG.parent, delete=False) as file:
        tmp = Path(file.name)
        try:
            file.write(new)
            file.flush()
            os.fchown(file.fileno(), stat.st_uid, stat.st_gid)
            os.fchmod(file.fileno(), stat.st_mode & 0o777)
            os.fsync(file.fileno())
            require(path.read_bytes() == raw, "The settings changed. Reload them.")
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


REPLACE = r"""
set -eu
f=${3:-/etc/cassandra/cassandra.yaml}
test -f "$f" && test ! -L "$f" && test ! -e "$1"
test "$(sha256sum "$f" | cut -d' ' -f1)" = "$2"
cp -p "$f" "$1"
chmod 600 "$1"
tmp=$(mktemp /etc/cassandra/.dbmetron.XXXXXX)
trap 'rm -f "$tmp"' EXIT
cp -p "$f" "$tmp"
cat > "$tmp"
cmp -s "$f" "$1"
mv "$tmp" "$f"
"""


def settings(ident, name, params):
    raw = read_config(ident)
    if params["action"] == "settings":
        values, _ = edit(raw, {})
        require(values, "No supported Cassandra settings were found.")
        return dict(values=values, revision=revision(raw, ident), target=name)
    require(
        params["revision"] == revision(raw, ident),
        "Settings changed since review. Check the node again.",
    )
    changes = params["changes"]
    validate_changes(changes)
    _, new = edit(raw, changes)
    require(raw != new, "Change at least one setting before saving.")
    backup = CONFIG.with_name("cassandra.yaml.dbmetron-" + str(time.time_ns()) + ".bak")
    if ident:
        docker(
            "exec",
            "-i",
            "--user",
            "0",
            ident,
            "sh",
            "-c",
            REPLACE,
            "dbmetron",
            str(backup),
            hashlib.sha256(raw).hexdigest(),
            data=new,
        )
    else:
        write_native(raw, new, backup)
    require(
        read_config(ident) == new,
        "Could not verify the saved configuration. Check the backup on the node.",
    )
    return dict(backup=str(backup), target=name)


# The advanced editor handles a pair of fixed paths. Neither path comes from the UI.
BACKUP_ID = r"[0-9]{16,20}"
JVM = "jvm-server.options"
HEAP_LINE = re.compile(rb"(?m)^[ \t]*-Xm([sx])(\d+)([mMgG])[ \t]*\r?$")


def heap_values(options):
    values = {}
    for match in HEAP_LINE.finditer(options):
        key = "initial" if match[1] == b"s" else "maximum"
        require(
            key not in values, "Duplicate JVM heap flag. Review jvm-server.options."
        )
        values[key] = int(match[2]) * (1024 if match[3].lower() == b"g" else 1)
    require(
        len(values) == len(re.findall(rb"(?m)^[ \t]*-Xm[sx]", options)),
        "Unsupported JVM heap unit. Use MiB or GiB.",
    )
    return values


def heap_edit(options, values):
    if values == heap_values(options):
        return options
    require(
        isinstance(values, dict)
        and (not values or set(values) == {"initial", "maximum"}),
        "Set both JVM heap values.",
    )
    clean = HEAP_LINE.sub(b"", options)
    if not values:
        return clean
    lo, hi = values["initial"], values["maximum"]
    require(
        type(lo) is int and type(hi) is int and 256 <= lo <= hi <= 1048576,
        "Set an initial heap of at least 256 MiB and a maximum at least as large.",
    )
    return clean.rstrip(b"\r\n") + f"\n-Xms{lo}M\n-Xmx{hi}M\n".encode()


def pair_revision(raw, options, ident):
    return revision(raw + b"\0" + options, ident)


def config_command(ident, *args, data=None):
    """For a stopped DBMetron container, mount only its named configuration volume."""
    state = docker("inspect", "-f", "{{.State.Status}}", ident).decode().strip()
    if state == "running":
        return docker("exec", "-i", "--user", "0", ident, *args, data=data)
    inspect = json.loads(docker("inspect", ident))[0]
    volume = "dbmetron-cassandra-conf"
    require(
        inspect["Name"] == "/" + CONTAINER
        and inspect["Config"]["Image"] == "docker.io/library/cassandra:" + VERSION
        and any(
            item.get("Destination") == "/etc/cassandra" and item.get("Name") == volume
            for item in inspect["Mounts"]
        ),
        "Start this container or restore its configuration from the host.",
    )
    return docker(
        "run",
        "--rm",
        "-i",
        "--network",
        "none",
        "--entrypoint",
        args[0],
        "--mount",
        "type=volume,source=" + volume + ",target=/etc/cassandra",
        inspect["Image"],
        *args[1:],
        data=data,
    )


def file_read(ident, path):
    if ident:
        return config_command(
            ident,
            "sh",
            "-ec",
            'test -f "$1" && test ! -L "$1" && cat "$1"',
            "read",
            str(path),
        )
    require(
        path.is_file() and not path.is_symlink() and path.stat().st_nlink == 1,
        "Expected regular Cassandra configuration files.",
    )
    return path.read_bytes()


def backups(ident, prefix="cassandra.yaml.dbmetron-"):
    if ident:
        items = (
            config_command(ident, "ls", "-1", str(CONFIG.parent)).decode().splitlines()
        )
    else:
        items = [p.name for p in CONFIG.parent.iterdir()]
    return sorted(
        [
            m[1]
            for name in items
            if (
                m := re.fullmatch(re.escape(prefix) + "(" + BACKUP_ID + r")\.bak", name)
            )
        ],
        reverse=True,
    )


def paired_write(ident, path, old, new, backup):
    if ident:
        config_command(
            ident,
            "sh",
            "-c",
            REPLACE,
            "dbmetron",
            str(backup),
            hashlib.sha256(old).hexdigest(),
            str(path),
            data=new,
        )
    else:
        write_native(old, new, backup, path)


def heap_settings(ident, name, params):
    """Expose only Xms and Xmx. Restoring a backup never restores other JVM options."""
    path = CONFIG.with_name(JVM)
    raw = file_read(ident, path)
    stamp = revision(raw, ident)
    prefix = JVM + ".dbmetron-heap-"
    keys = backups(ident, prefix)
    if params["action"] == "heap_read":
        return dict(target=name, revision=stamp, heap=heap_values(raw), backups=keys)
    require(stamp == params.get("revision"), "JVM settings changed. Reload this node.")
    if params["action"] == "heap_restore":
        key = params["backup_id"]
        require(re.fullmatch(BACKUP_ID, key) and key in keys, "Unknown heap backup.")
        values = heap_values(file_read(ident, path.with_name(prefix + key + ".bak")))
    else:
        values = params["heap"]
    new = heap_edit(raw, values)
    require(raw != new, "Heap settings are unchanged.")
    backup = path.with_name(prefix + str(time.time_ns()) + ".bak")
    paired_write(ident, path, raw, new, backup)
    require(
        file_read(ident, path) == new,
        "JVM write verification failed. Check the backup.",
    )
    return dict(target=name, backup=str(backup))


def configuration(ident, name, params):
    jvm = CONFIG.with_name(JVM)
    raw = file_read(ident, CONFIG)
    options = file_read(ident, jvm)
    stamp = pair_revision(raw, options, ident)
    if params["action"] == "config":
        return dict(
            target=name,
            document=raw.decode(),
            heap=heap_values(options),
            revision=stamp,
            backups=backups(ident),
        )
    require(
        stamp == params.get("revision"),
        "The files changed. Reload this node before saving.",
    )
    if params["action"] == "restore":
        key = params["backup_id"]
        require(
            re.fullmatch(BACKUP_ID, key) and key in backups(ident),
            "The selected backup is unavailable on this node.",
        )
        suffix = ".dbmetron-" + key + ".bak"
        document = file_read(ident, CONFIG.with_name(CONFIG.name + suffix))
        saved = jvm.with_name(jvm.name + suffix)
        exists = (
            (
                saved.name
                in config_command(ident, "ls", "-1", str(CONFIG.parent))
                .decode()
                .splitlines()
            )
            if ident
            else saved.exists()
        )
        updated = (
            heap_edit(options, heap_values(file_read(ident, saved)))
            if exists
            else options
        )
    else:
        document = params["document"].encode()
        updated = heap_edit(options, params["heap"])
    require((document, updated) != (raw, options), "The configuration is unchanged.")
    suffix = ".dbmetron-" + str(time.time_ns()) + ".bak"
    backup = CONFIG.with_name(CONFIG.name + suffix)
    paired_write(ident, CONFIG, raw, document, backup)
    try:
        paired_write(ident, jvm, options, updated, jvm.with_name(jvm.name + suffix))
    except Exception:
        paired_write(
            ident,
            CONFIG,
            document,
            raw,
            CONFIG.with_name("rollback-" + str(time.time_ns())),
        )
        raise Refused(
            "The JVM update failed. The previous YAML was restored."
        ) from None
    require(
        file_read(ident, CONFIG) == document and file_read(ident, jvm) == updated,
        "File verification failed. Review the backups on the host.",
    )
    return dict(target=name, backup=str(backup))


def jmx_edit(raw):
    """Recognize the stock local branch only. Never source the node's shell file."""
    text = raw.decode()
    lines = text.splitlines(keepends=True)
    live = [l.strip() for l in lines if l.strip() and not l.lstrip().startswith("#")]
    reason = (
        "Unsupported JMX layout or remote policy. Review cassandra-env.sh manually."
    )
    defaults = ['if [ "x$LOCAL_JMX" = "x" ]; then', "LOCAL_JMX=yes", "fi"]
    branch = 'if [ "$LOCAL_JMX" = "yes" ]; then'
    require(
        [l for l in live if "LOCAL_JMX" in l] == [defaults[0], defaults[1], branch],
        reason,
    )
    i = live.index(defaults[0])
    require(live[i : i + 3] == defaults, reason)
    require(
        not any(
            "jmxremote.port=" in l or "java.rmi.server.hostname=" in l for l in live
        ),
        reason,
    )
    port = [i for i, l in enumerate(lines) if re.match(r"^\s*#?\s*JMX_PORT=", l)]
    local = [i for i, l in enumerate(lines) if "cassandra.jmx.local.port" in l]
    require(len(port) == len(local) == 1, reason)
    j, k = port[0], local[0]
    require(
        re.fullmatch(r'\s*#?\s*JMX_PORT=(?:"[0-9]{1,5}"|[0-9]{1,5})\s*', lines[j]),
        reason,
    )
    require(
        re.fullmatch(
            r'\s*#?\s*JVM_OPTS="\$JVM_OPTS -Dcassandra\.jmx\.local\.port=(?:\$JMX_PORT|[0-9]{1,5})"\s*',
            lines[k],
        ),
        reason,
    )
    require(
        j < k
        and lines[k - 1].strip() == branch
        and [l for l in live if re.search(r"\bJMX_PORT=", l)]
        in ([], [lines[j].strip()]),
        reason,
    )
    start = live.index(branch)
    require("else" in live[start:] and "fi" in live[start:], reason)
    alt = live.index("else", start)
    end = live.index("fi", start)
    require(
        alt < end
        and all(
            alt < idx < end
            for idx, l in enumerate(live)
            if "cassandra.jmx.remote.port" in l or "jmxremote.rmi.port" in l
        ),
        reason,
    )
    if not re.fullmatch(r'\s*JMX_PORT=(?:"7199"|7199)\s*', lines[j]):
        lines[j] = 'JMX_PORT="7199"\n'
    if not re.fullmatch(
        r'\s*JVM_OPTS="\$JVM_OPTS -Dcassandra\.jmx\.local\.port=(?:\$JMX_PORT|7199)"\s*',
        lines[k],
    ):
        lines[k] = '  JVM_OPTS="$JVM_OPTS -Dcassandra.jmx.local.port=$JMX_PORT"\n'
    return "".join(lines).encode()


def jmx_configuration(ident, name, params):
    path = CONFIG.with_name("cassandra-env.sh")
    raw = file_read(ident, path)
    yaml = file_read(ident, CONFIG)
    current = revision(raw + b"\0" + yaml, ident)
    keys = backups(ident, "cassandra-env.sh.dbmetron-jmx-")
    action = params["action"]
    try:
        require(
            not re.search(rb"(?m)^[ \t]*jmx_server_options\s*:", yaml),
            "Cassandra manages JMX in YAML. Review the existing policy manually.",
        )
        new = jmx_edit(raw)
    except Refused as exc:
        if action != "jmx_plan":
            raise
        return dict(
            target=name,
            revision=current,
            backups=keys,
            change=False,
            blocked=True,
            message=str(exc),
        )
    if action == "jmx_plan":
        return dict(
            target=name,
            revision=current,
            backups=keys,
            change=raw != new,
            blocked=False,
            message="Enable the stock local JMX branch on port 7199 in cassandra-env.sh."
            if raw != new
            else "The local branch already selects port 7199. Verify live metrics. Check runtime overrides, authentication and TLS if verification fails.",
        )
    require(
        params.get("revision") == current, "Configuration changed. Review JMX again."
    )
    if action == "jmx_restore":
        key = params["backup_id"]
        require(re.fullmatch(BACKUP_ID, key) and key in keys, "Unknown JMX backup.")
        saved = file_read(
            ident, path.with_name(path.name + ".dbmetron-jmx-" + key + ".bak")
        )
        # Only undo recognized edits. Never restore unrelated shell commands or settings.
        require(
            jmx_edit(saved) == new,
            "Other settings have changed. Review this backup on the node.",
        )
        new = saved
    require(raw != new, "The JMX configuration is unchanged.")
    backup = path.with_name(path.name + ".dbmetron-jmx-" + str(time.time_ns()) + ".bak")
    paired_write(ident, path, raw, new, backup)
    require(
        file_read(ident, path) == new,
        "JMX write verification failed. Review the backup.",
    )
    return dict(target=name, backup=str(backup))


def apt(package):
    require(Path("/usr/bin/apt-get").exists(), "APT is required on Ubuntu.")
    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    run("/usr/bin/apt-get", "update", timeout=240)
    run(
        "/usr/bin/apt-get",
        "install",
        "-y",
        "--no-remove",
        "--no-install-recommends",
        package,
        timeout=420,
    )


def pristine():
    require(
        not containers(), "A Cassandra container already exists. Nothing was replaced."
    )
    for path in (
        HOME,
        UNIT,
        CONFIG.parent,
        MARKER,
        Path("/opt/cassandra"),
        Path("/var/lib/cassandra"),
        Path("/var/log/cassandra"),
        Path("/usr/sbin/cassandra"),
        Path("/etc/init.d/cassandra"),
    ):
        require(
            not os.path.lexists(path),
            "An installation, configuration or data directory already exists. Review the host first.",
        )
    if Path("/run/systemd/system").is_dir():
        state = subprocess.run(
            [
                "/usr/bin/systemctl",
                "show",
                "-p",
                "LoadState",
                "--value",
                "cassandra.service",
            ],
            capture_output=True,
            timeout=10,
        ).stdout.strip()
        require(state == b"not-found", "A Cassandra unit already exists on this host.")
    with socket.socket() as sock:
        try:
            sock.bind(("0.0.0.0", 9042))
        except OSError:
            raise Refused("Port 9042 is already in use.")


def install_native(address):
    require(Path("/run/systemd/system").is_dir(), "This host needs systemd.")
    require(
        not any(
            line.startswith("dbmetron-cass:")
            for line in Path("/etc/passwd").read_text().splitlines()
        ),
        "The service user already exists. Review the host.",
    )
    with tempfile.TemporaryDirectory() as work:
        archive = Path(work) / "release.tar.gz"
        release = f"apache-cassandra-{VERSION}"
        for host in ("downloads.apache.org", "archive.apache.org/dist"):
            try:
                with (
                    urllib.request.urlopen(
                        f"https://{host}/cassandra/{VERSION}/{release}-bin.tar.gz",
                        timeout=60,
                    ) as response,
                    archive.open("wb") as file,
                ):
                    shutil.copyfileobj(response, file)
                break
            except OSError:
                continue
        require(
            archive.exists()
            and hashlib.sha512(archive.read_bytes()).hexdigest() == DIGEST,
            "Could not download and verify the Apache Cassandra archive.",
        )
        run("/usr/bin/tar", "--no-same-owner", "-xzf", str(archive), "-C", work)
        source = Path(work) / release
        conf = source / "conf" / "cassandra.yaml"
        text = conf.read_text()
        require(
            text.count("\nrpc_address: localhost\n") == 1,
            "Unexpected Cassandra configuration.",
        )
        conf.write_text(
            text.replace("\nrpc_address: localhost\n", f"\nrpc_address: {address}\n")
        )
        homes = list(Path("/usr/lib/jvm").glob("java-17-openjdk-*/bin/java"))
        if not homes:
            apt("openjdk-17-jre-headless")
            homes = list(Path("/usr/lib/jvm").glob("java-17-openjdk-*/bin/java"))
        require(homes, "OpenJDK 17 is missing. Check Ubuntu package sources.")
        java = homes[0].parents[1]
        run(
            "/usr/sbin/useradd",
            "--system",
            "--user-group",
            "--home-dir",
            "/var/lib/cassandra",
            "--no-create-home",
            "--shell",
            "/usr/sbin/nologin",
            "dbmetron-cass",
        )
        shutil.copytree(source, HOME, symlinks=True)
        shutil.copytree(HOME / "conf", CONFIG.parent)
        (HOME / "data").symlink_to("/var/lib/cassandra")
        with UNIT.open("x") as file:
            file.write(f"""[Unit]
Description=Apache Cassandra {VERSION}
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=dbmetron-cass
Group=dbmetron-cass
StateDirectory=cassandra
LogsDirectory=cassandra
WorkingDirectory=/var/lib/cassandra
Environment=JAVA_HOME={java}
Environment=CASSANDRA_CONF=/etc/cassandra
Environment=CASSANDRA_LOG_DIR=/var/log/cassandra
Environment=MAX_HEAP_SIZE=1G
ExecStart={HOME}/bin/cassandra -f
LimitNOFILE=1048576
LimitMEMLOCK=infinity
TimeoutStopSec=180
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
""")
    run("/usr/bin/systemctl", "daemon-reload")
    run("/usr/bin/systemctl", "enable", "--now", "cassandra.service")


def install_docker(address, allow_engine):
    if not Path("/usr/bin/docker").exists():
        require(
            allow_engine,
            "Install Docker first or explicitly approve docker.io on Ubuntu.",
        )
        apt("docker.io")
        if not Path("/usr/bin/docker").exists():
            apt("docker-cli")
        run("/usr/bin/systemctl", "enable", "--now", "docker.service")
    volumes = ("dbmetron-cassandra-data", "dbmetron-cassandra-conf")
    existing = docker("volume", "ls", "--format", "{{.Name}}").decode().splitlines()
    require(
        not set(volumes).intersection(existing),
        "A DBMetron volume already exists. Review the host first.",
    )
    image = "docker.io/library/cassandra:" + VERSION
    docker("pull", image, timeout=600)
    ident = (
        docker(
            "run",
            "-d",
            "--name",
            CONTAINER,
            "--restart",
            "unless-stopped",
            "--publish",
            address + ":9042:9042",
            "-e",
            "CASSANDRA_BROADCAST_RPC_ADDRESS=" + address,
            "-e",
            "MAX_HEAP_SIZE=1G",
            "-v",
            volumes[0] + ":/var/lib/cassandra",
            "-v",
            volumes[1] + ":/etc/cassandra",
            image,
        )
        .decode()
        .strip()
    )
    require(re.fullmatch("[0-9a-f]{64}", ident), "Check the new container in Docker.")
    if os.geteuid() == 0:
        with MARKER.open("x") as file:
            file.write(ident + "\n")


def admin_tool(ident, *command, timeout=20):
    if ident:
        return docker("exec", ident, "nodetool", *command, timeout=timeout)
    if (HOME / "bin/nodetool").is_file():
        java = next(Path("/usr/lib/jvm").glob("java-17-openjdk-*/bin/java"))
        user = ("/usr/sbin/runuser", "-u", "dbmetron-cass", "--")
        return run(
            *(user if os.geteuid() == 0 else ()),
            "/usr/bin/env",
            "JAVA_HOME=" + str(java.parents[1]),
            "CASSANDRA_CONF=/etc/cassandra",
            "CASSANDRA_LOG_DIR=/var/log/cassandra",
            str(HOME / "bin/nodetool"),
            *command,
            timeout=timeout,
        )
    for path in ("/usr/bin/nodetool", "/opt/cassandra/bin/nodetool"):
        if Path(path).is_file():
            return run(path, *command, timeout=timeout)
    raise Refused("nodetool was not found on this node.")


SNAPSHOT_OWNER = r"dbmetron_[a-f0-9]{16}|dbmetron_tune_[a-f0-9]{20}"


def clear_snapshots(ident, name, params):
    """Remove snapshots of generated benchmark keyspaces only."""
    names = params["keyspaces"]
    require(
        isinstance(names, list)
        and names
        and all(isinstance(n, str) and re.fullmatch(SNAPSHOT_OWNER, n) for n in names),
        "Only snapshots of DBMetron keyspaces can be removed.",
    )
    check_host(ident, params["expected_host_id"])
    for start in range(0, len(names), 50):
        admin_tool(
            ident,
            "clearsnapshot",
            "--all",
            "--",
            *names[start : start + 50],
            timeout=600,
        )
    return dict(target=name)


def check_host(ident, expected):
    info = admin_tool(ident, "info").decode()
    match = re.search(r"(?m)^ID\s*:\s*([0-9a-fA-F-]+)", info)
    require(
        match and match[1].lower() == expected,
        "The SSH deployment does not match the CQL host ID.",
    )


def check_identity(ident, expected):
    check_host(ident, expected)
    if not ident:
        run("/usr/bin/systemctl", "is-active", "--quiet", "cassandra.service")


def wait_ready(kind, ident, healthy=False):
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        try:
            if admin_tool(ident, "statusbinary").strip().lower() == b"running":
                if not healthy:
                    return True
                states = re.findall(
                    r"(?m)^\s*([UD][NLJM])\s+", admin_tool(ident, "status").decode()
                )
                if states and all(state == "UN" for state in states):
                    return True
        except (OSError, StopIteration, subprocess.SubprocessError):
            pass
        time.sleep(2)
    return False


def main(params):
    os.environ["PATH"] = "/usr/sbin:/usr/bin:/sbin:/bin"
    action, kind = params["action"], params["kind"]
    if action == "install":
        pristine()
        address = params["address"]
        with socket.socket() as test:
            try:
                test.bind((address, 9042))
            except OSError:
                raise Refused(
                    "The selected IP is not local to the node or port 9042 is busy."
                )
        if kind == "docker":
            install_docker(address, params["engine"])
        else:
            install_native(address)
        ident, name = target(kind)
    else:
        ident, name = target(kind)
        if ident:
            require(
                ident == params.get("container_id"),
                "The Docker container changed. Check the node again.",
            )
        if action in ("heap_read", "heap_apply", "heap_restore"):
            return heap_settings(ident, name, params)
        if action in ("jmx_plan", "jmx_apply", "jmx_restore"):
            return jmx_configuration(ident, name, params)
        if action in ("config", "apply", "restore"):
            return configuration(ident, name, params)
        if action in ("save", "settings"):
            return settings(ident, name, params)
        if action == "clear_snapshots":
            return clear_snapshots(ident, name, params)
        if params.get("expected_host_id"):
            check_identity(ident, params["expected_host_id"])
            if action == "cold_check":
                return dict(target=name, ready=wait_ready(kind, ident, True))
        require(action == "restart", "Unknown node operation.")
        if ident:
            docker("restart", "--time", "120", ident, timeout=180)
        else:
            run("/usr/bin/systemctl", "restart", "cassandra.service", timeout=240)
    if params.get("expected_host_id"):
        return dict(target=name, ready=wait_ready(kind, ident, True))
    return dict(target=name, ready=wait_ready(kind, ident))


if __name__ == "__main__":
    try:
        if sys.argv[1] == "--input":
            print("__DBMETRON_CONFIG_INPUT__", file=sys.stderr, flush=True)
            data = json.loads(sys.stdin.buffer.readline(4096 * 1024))
        else:
            data = json.loads(sys.argv[1])
        result = main(data)
    except Refused as exc:
        result = dict(error=str(exc))
    except PermissionError:
        result = dict(
            error="Permission denied. Check sudo access and file permissions."
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        result = dict(
            error="Operation failed. Check host permissions, package sources, Docker or the Cassandra service log before retrying."
        )
    print(json.dumps(result))
