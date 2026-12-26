"""Generate per-user desktop launchers for the controller."""

import os
import plistlib
import tempfile
from pathlib import Path

from dbmetron import __version__

from .core import CURRENT, MAC


def write(path, content, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temp.write(content)
    os.chmod(temp.name, mode)
    os.replace(temp.name, path)


def mac_app(bundle, name, script):
    contents = bundle / "Contents"
    info = dict(
        CFBundleName=name,
        CFBundleDisplayName=name,
        CFBundleExecutable="dbmetron",
        CFBundleIdentifier="io.github.p-potsikas." + name.replace(" ", "").lower(),
        CFBundleVersion=__version__,
        CFBundleShortVersionString=__version__,
        CFBundlePackageType="APPL",
        CFBundleInfoDictionaryVersion="6.0",
    )
    write(contents / "Info.plist", plistlib.dumps(info), 0o644)
    write(
        contents / "MacOS/dbmetron",
        ("#!/bin/bash\nset -eu\n" + script + "\n").encode(),
        0o755,
    )


def add_launcher():
    if MAC:
        mac_app(
            Path.home() / "Applications/DBMetron.app",
            "DBMetron",
            'exec "$HOME/Library/Application Support/DBMetron/current/start.sh"',
        )
    else:
        directory = Path(
            os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share"
        )
        path = str(CURRENT / "start.sh").replace("%", "%%")
        for char in ("\\", '"', "`", "$"):
            path = path.replace(char, "\\" + char)
        path = path.replace("\\", "\\\\")
        entry = f"""[Desktop Entry]
Type=Application
Name=DBMetron
Comment=Open the local database benchmarking dashboard
Exec="{path}"
Icon=utilities-system-monitor
Terminal=false
Categories=Development;Database;
"""
        write(directory / "applications/dbmetron.desktop", entry.encode(), 0o755)
