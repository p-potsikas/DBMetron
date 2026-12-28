"""Build the DBMetron desktop installers without bundling user data or dependencies."""

import argparse
import hashlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from dbmetron import __version__
from installer.core import SOURCE
from installer.desktop import mac_app, write

OUT = SOURCE / "downloads"
DEB = OUT / f"dbmetron-installer_{__version__}_all.deb"
DMG = OUT / "DBMetron-Installer.dmg"


def payload(dest):
    dest.mkdir(parents=True)
    for name in (
        "app.py",
        "requirements.txt",
        "LICENSE",
        "install.sh",
        "start.sh",
        "wizard.py",
    ):
        shutil.copyfile(SOURCE / name, dest / name)
        (dest / name).chmod(0o755 if name.endswith(".sh") else 0o644)
    for folder in ("dbmetron", "installer"):
        for path in (SOURCE / folder).rglob("*"):
            if path.suffix not in {
                ".py",
                ".css",
                ".html",
                ".svg",
                ".js",
                ".jar",
                ".java",
            }:
                continue
            target = dest / path.relative_to(SOURCE)
            target.parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(path, target)


def deb(tmp):
    root = tmp / "deb"
    payload(root / "usr/share/dbmetron-installer")
    control = f"""Package: dbmetron-installer
Version: {__version__}
Section: utils
Priority: optional
Architecture: all
Maintainer: DBMetron Project <p-potsikas@users.noreply.github.com>
Depends: bash, python3, python3-venv, curl, ca-certificates, tar, xdg-utils
Homepage: https://github.com/p-potsikas/DBMetron
Description: Local web setup for the DBMetron benchmark controller
 Start the setup wizard as a normal user to install DBMetron for this account.
 No database nodes are changed by this package.
"""
    write(root / "DEBIAN/control", control.encode(), 0o644)
    write(
        root / "usr/bin/dbmetron-installer",
        b'#!/bin/bash\nexec /usr/share/dbmetron-installer/install.sh "$@"\n',
        0o755,
    )
    entry = """[Desktop Entry]
Type=Application
Name=DBMetron Installer
Comment=Set up the DBMetron benchmark controller in your browser
Exec=/usr/bin/dbmetron-installer
Icon=utilities-system-monitor
Terminal=true
Categories=Development;Database;
"""
    write(
        root / "usr/share/applications/dbmetron-installer.desktop",
        entry.encode(),
        0o644,
    )
    write(
        root / "usr/share/doc/dbmetron-installer/copyright",
        (SOURCE / "LICENSE").read_bytes(),
        0o644,
    )
    subprocess.run(
        ["dpkg-deb", "--root-owner-group", "-Zxz", "--build", root, DEB], check=True
    )


def dmg(tmp):
    stage = tmp / "image"
    bundle = stage / "DBMetron Installer.app"
    mac_app(
        bundle,
        "DBMetron Installer",
        'exec "$(dirname "$0")/../Resources/controller/install.sh"',
    )
    payload(bundle / "Contents/Resources/controller")
    if sys.platform == "darwin":
        subprocess.run(
            [
                "hdiutil",
                "create",
                "-ov",
                "-fs",
                "HFS+",
                "-format",
                "UDZO",
                "-volname",
                "DBMetron Installer",
                "-srcfolder",
                stage,
                DMG,
            ],
            check=True,
        )
    else:
        raw = tmp / "installer.hfs"
        with raw.open("wb") as stream:
            stream.truncate(16 * 1024 * 1024)
        subprocess.run(["mkfs.hfsplus", "-v", "DBMetron Installer", raw], check=True)
        subprocess.run(["hfsplus", raw, "addall", stage], check=True)
        for file in stage.rglob("*"):
            if file.is_file():
                mode = "755" if file.stat().st_mode & 0o111 else "644"
                subprocess.run(
                    ["hfsplus", raw, "chmod", mode, "/" + str(file.relative_to(stage))],
                    check=True,
                )
        subprocess.run(["dmg", "-c", "zlib", "build", raw, DMG], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("target", choices=["deb", "dmg", "both"])
    args = parser.parse_args()
    OUT.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as work:
        for target, build in [("deb", deb), ("dmg", dmg)]:
            if args.target in (target, "both"):
                build(Path(work))
    (OUT / "SHA256SUMS").write_text(
        "".join(
            f"{hashlib.sha256(file.read_bytes()).hexdigest()}  {file.name}\n"
            for file in (DMG, *sorted(OUT.glob("dbmetron-installer_*_all.deb")))
            if file.exists()
        )
    )
