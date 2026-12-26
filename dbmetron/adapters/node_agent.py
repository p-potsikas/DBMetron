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


def write_native(raw, new, backup):
    stat = CONFIG.stat()
    require(
        stat.st_nlink == 1 and CONFIG.read_bytes() == raw,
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
            require(CONFIG.read_bytes() == raw, "The settings changed. Reload them.")
            os.replace(tmp, CONFIG)
        finally:
            tmp.unlink(missing_ok=True)


REPLACE = r"""
set -eu
f=/etc/cassandra/cassandra.yaml
test -f "$f" && test ! -L "$f" && test ! -e "$1"
test "$(sha256sum "$f" | cut -d' ' -f1)" = "$2"
cp -p "$f" "$1"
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


def wait_ready(kind, ident):
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        try:
            if kind == "docker":
                result = docker("exec", ident, "nodetool", "statusbinary", timeout=10)
            elif (HOME / "bin/nodetool").is_file():
                java = next(Path("/usr/lib/jvm").glob("java-17-openjdk-*/bin/java"))
                result = run(
                    "/usr/sbin/runuser",
                    "-u",
                    "dbmetron-cass",
                    "--",
                    "/usr/bin/env",
                    "JAVA_HOME=" + str(java.parents[1]),
                    "CASSANDRA_CONF=/etc/cassandra",
                    "CASSANDRA_LOG_DIR=/var/log/cassandra",
                    str(HOME / "bin/nodetool"),
                    "statusbinary",
                    timeout=10,
                )
            else:
                result = run("/usr/bin/nodetool", "statusbinary", timeout=10)
            if result.strip().lower() == b"running":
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
        if action in ("save", "settings"):
            return settings(ident, name, params)
        require(action == "restart", "Unknown node operation.")
        if ident:
            docker("restart", "--time", "120", ident, timeout=180)
        else:
            run("/usr/bin/systemctl", "restart", "cassandra.service", timeout=240)
    return dict(target=name, ready=wait_ready(kind, ident))


if __name__ == "__main__":
    try:
        result = main(json.loads(sys.argv[1]))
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
