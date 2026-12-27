"""Discover usable runtimes and prepare an isolated controller installation."""

import fcntl
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from hashlib import sha256
from pathlib import Path

from dbmetron import __version__

SOURCE = Path(__file__).resolve().parents[1]
MAC = sys.platform == "darwin"
BASE = Path.home() / (
    "Library/Application Support/DBMetron" if MAC else ".local/share/dbmetron"
)
CURRENT = BASE / "current"
PROFILES = ("ip", "monitor", "managed")
JRE = {
    (
        "mac",
        "aarch64",
    ): "398046289ca1acef2d3800d74c55a31f08b2fee32a17ee7c1c4e4ad7489f8311",
    ("mac", "x64"): "5b92ba9954ca63470e896cb50acd17c94dc95d03208803617d04dc53ea2c845b",
    (
        "linux",
        "aarch64",
    ): "ed968eb2cde06ba38c3d957956cab7faced9181aaeebed4904f89e2e6efa8d11",
    (
        "linux",
        "x64",
    ): "5a092a0bc21de4c3d855480edd7945be9cfe157b38cdb84dac280511893bb009",
}
YCSB_URL = "https://github.com/brianfrankcooper/YCSB/releases/download/0.17.0/ycsb-cassandra-binding-0.17.0.tar.gz"
YCSB_SHA = "071f4b9e25d71c07362c25b5fbed10c73bc70f25889ea640d731116dd1794175"
REQUIREMENTS = (SOURCE / "requirements.txt").read_text().strip().splitlines()


def host():
    if MAC:
        system = "macOS " + platform.mac_ver()[0]
        ram = int(subprocess.check_output(["/usr/sbin/sysctl", "-n", "hw.memsize"]))
    else:
        system = platform.freedesktop_os_release()["PRETTY_NAME"]
        ram = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    return dict(
        system=system,
        arch=platform.machine(),
        cores=os.cpu_count(),
        ram=round(ram / 2**30, 1),
        free=round(shutil.disk_usage(Path.home()).free / 2**30, 1),
    )


def output(args):
    try:
        return subprocess.check_output(
            args, stderr=subprocess.STDOUT, text=True, timeout=15
        ).strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return ""


def java_version(binary):
    if not binary or not os.access(binary, os.X_OK):
        return ""
    # The macOS /usr/bin/java stub can display an interactive system prompt.
    if MAC and str(binary) == "/usr/bin/java":
        return ""
    match = re.search(r'version "(17(?:[.][^"]*)?)"', output([binary, "-version"]))
    return match[1] if match else ""


def find_java(previous):
    choices = [previous.get("java"), shutil.which("java")]
    if MAC:
        choices.extend(
            [
                "/opt/homebrew/opt/openjdk@17/bin/java",
                "/usr/local/opt/openjdk@17/bin/java",
            ]
        )
        home = output(["/usr/libexec/java_home", "-F", "-v", "17"])
        if home:
            choices.append(home + "/bin/java")
    else:
        choices.extend(Path("/usr/lib/jvm").glob("java-17*/bin/java"))
    for binary in choices:
        version = java_version(binary)
        if version:
            return str(Path(binary).absolute()), version
    return None, ""


def python_ready(venv):
    if not venv or not (Path(venv) / "bin/python").exists():
        return False
    code = """import sys,flask,cassandra.cluster,paramiko,yaml,xlsxwriter,psutil
from importlib.metadata import version
assert (3,10) <= sys.version_info[:2] <= (3,13)
for pin in sys.argv[1:]:
    name, expected = pin.split('==')
    assert version(name) == expected
print("ready")"""
    return output(
        [Path(venv) / "bin/python", "-I", "-B", "-c", code, *REQUIREMENTS]
    ).endswith("ready")


def binding_ready(path):
    if not path:
        return False
    root = Path(path)
    if (root / "cassandra/lib").is_dir():
        root = root / "cassandra"
    if not (root / "workloads/workloadb").is_file():
        return False
    try:
        for name, entry in [
            ("core", "site/ycsb/Client.class"),
            ("cassandra-binding", "site/ycsb/db/CassandraCQLClient.class"),
        ]:
            with zipfile.ZipFile(root / "lib" / (name + "-0.17.0.jar")) as jar:
                jar.getinfo(entry)
        return True
    except (OSError, KeyError, zipfile.BadZipFile):
        return False


def previous_install():
    try:
        return json.loads((CURRENT / "install.json").read_text())
    except FileNotFoundError:
        return {}


def detect():
    old = previous_install()
    java, version = find_java(old)
    py = old.get("venv")
    ycsb = os.getenv("YCSB_HOME") or old.get("ycsb") or SOURCE / "ycsb"
    if not binding_ready(ycsb):
        ycsb = None
    data = (
        os.getenv("DBMETRON_DATA")
        or os.getenv("LAB_DATA")
        or old.get("data")
        or (SOURCE / "labdata" if (SOURCE / "labdata").is_dir() else BASE / "labdata")
    )
    return dict(
        venv=py if python_ready(py) else None,
        java=java,
        javaVersion=version,
        ycsb=str(Path(ycsb).resolve()) if ycsb else None,
        ssh=shutil.which(os.getenv("DBMETRON_SSH") or os.getenv("LAB_SSH") or "ssh"),
        data=str(Path(data).expanduser().resolve()),
        installed=old.get("version"),
    )


def scan():
    found = detect()
    return dict(
        **host(),
        version=__version__,
        installed=found["installed"],
        location=str(BASE),
        data=found["data"],
        python=platform.python_version(),
        java=found["javaVersion"],
        ssh=bool(found["ssh"]),
        packages=REQUIREMENTS,
        ready=bool(found["venv"]),
        ycsb=bool(found["ycsb"]),
    )


def run(args, failure, **kwargs):
    # Avoid exposing package index credentials or command output to the browser.
    try:
        subprocess.run(
            args,
            timeout=600,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **kwargs,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(failure) from exc


def unpack(url, digest, target):
    archive = target.parent / (target.name + ".tgz")
    run(
        [
            "curl",
            "-q",
            "--fail",
            "--silent",
            "--location",
            "--proto",
            "=https",
            "--proto-redir",
            "=https",
            "--retry",
            "2",
            "--max-time",
            "180",
            "-o",
            archive,
            url,
        ],
        "Download failed. Check curl, your connection and access to GitHub releases.",
    )
    checksum = sha256()
    with archive.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            checksum.update(chunk)
    if checksum.hexdigest() != digest:
        raise RuntimeError("Checksum mismatch. The download was discarded.")
    target.mkdir()
    run(
        ["tar", "-xzf", archive, "-C", target, "--strip-components=1"],
        "Could not extract the verified archive.",
    )
    archive.unlink()


def install_java(target):
    system = "mac" if MAC else "linux"
    arch = {"x86_64": "x64", "arm64": "aarch64", "aarch64": "aarch64"}.get(
        platform.machine()
    )
    if (system, arch) not in JRE:
        raise RuntimeError("Install Java 17 on this architecture and rescan.")
    url = (
        "https://github.com/adoptium/temurin17-binaries/releases/download/jdk-17.0.21.1%2B2/"
        f"OpenJDK17U-jre_{arch}_{system}_hotspot_17.0.21.1_2.tar.gz"
    )
    unpack(url, JRE[system, arch], target)
    binary = target / ("Contents/Home/bin/java" if MAC else "bin/java")
    if not java_version(binary):
        raise RuntimeError(
            "Java 17 could not start. Install a system JRE 17 and retry."
        )
    return str(binary)


def environment(cfg):
    env = os.environ.copy()
    env["DBMETRON_DATA"] = cfg["data"]
    env["YCSB_HOME"] = cfg["ycsb"]
    env["PATH"] = str(Path(cfg["java"]).parent) + os.pathsep + env.get("PATH", "")
    if cfg.get("ssh"):
        env["DBMETRON_SSH"] = cfg["ssh"]
    return env


def prepare(folder, cfg, log):
    for name in ("app.py", "requirements.txt", "LICENSE", "start.sh"):
        shutil.copy2(SOURCE / name, folder / name)
    for name in ("dbmetron", "installer"):
        shutil.copytree(
            SOURCE / name,
            folder / name,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
    if not cfg["venv"]:
        log(15, "Creating a private Python environment.")
        cfg["venv"] = str(folder / ".venv")
        run(
            [sys.executable, "-I", "-m", "venv", cfg["venv"]],
            "Python could not create a virtual environment. Check venv and free space.",
        )
        log(
            25,
            "Installing Flask, Paramiko, PyYAML, XlsxWriter, psutil and the Cassandra driver from PyPI.",
        )
        run(
            [
                Path(cfg["venv"]) / "bin/python",
                "-I",
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--no-input",
                "-r",
                folder / "requirements.txt",
            ],
            "Package installation failed. Check access to PyPI, Python compatibility and free space.",
        )
    else:
        log(25, "Reusing the verified Python environment.")
    python = Path(cfg["venv"]) / "bin/python"
    (folder / "env").symlink_to(cfg["venv"])
    if not cfg["java"]:
        log(45, "Downloading and verifying Eclipse Temurin 17.")
        cfg["java"] = install_java(folder / "jre")
    else:
        log(45, "Using the detected Java 17 runtime.")
    if not cfg["ycsb"]:
        log(70, "Downloading and verifying YCSB 0.17.0.")
        unpack(YCSB_URL, YCSB_SHA, folder / "ycsb")
        cfg["ycsb"] = str(folder / "ycsb")
    else:
        log(70, "Reusing the Cassandra binding.")
    log(85, "Checking the controller, Java and Cassandra binding.")
    if not python_ready(cfg["venv"]) or not binding_ready(cfg["ycsb"]):
        raise RuntimeError(
            "A dependency failed verification. Check your Python environment and YCSB_HOME."
        )
    run(
        [
            python,
            "-B",
            "-E",
            "-s",
            "-c",
            'from dbmetron.api import create_app; from dbmetron.adapters import ADAPTERS; from dbmetron.workloads.ycsb import preflight; preflight(ADAPTERS["cassandra"]); create_app()',
        ],
        "Controller preflight failed. Check the YCSB binding and Python installation.",
        cwd=folder,
        env={**environment(cfg), "DBMETRON_DATA": str(folder / ".preflight")},
    )
    shutil.rmtree(folder / ".preflight")
    data = Path(cfg["data"])
    data.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryFile(dir=data):
        pass
    (folder / "install.json").write_text(json.dumps(cfg, indent=2) + "\n")


def install(profile, log):
    from .desktop import add_launcher

    if profile not in PROFILES:
        raise ValueError("Unknown installation profile.")
    BASE.mkdir(parents=True, exist_ok=True)
    with (BASE / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Another installation is in progress.") from exc
        log(5, "Checking the installation plan.")
        cfg = detect()
        if profile != "ip" and not cfg["ssh"]:
            raise RuntimeError("Install the OpenSSH client or choose Connect by IP.")
        if os.getenv("YCSB_HOME") and not cfg["ycsb"]:
            raise RuntimeError(
                "YCSB_HOME does not contain a valid Cassandra binding. Correct it or unset it and restart."
            )
        cfg.update(profile=profile, version=__version__)
        folder = Path(tempfile.mkdtemp(prefix=__version__ + "-", dir=BASE))
        try:
            prepare(folder, cfg, log)
            log(95, "Adding the dashboard launcher.")
            add_launcher()
            link = folder / "activate"
            link.symlink_to(folder)
            link.replace(CURRENT)
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        log(100, "Installation verified. Your controller is ready.")
