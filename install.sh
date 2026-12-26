#!/usr/bin/env bash
# Start the local wizard without requiring Flask, pip or a system JDK.
set -euo pipefail
umask 077
for variable in DBMETRON_DATA YCSB_HOME LAB_DATA; do
  if [[ -n ${!variable:-} && ${!variable} != /* ]]; then
    export "$variable=$PWD/${!variable}"
  fi
done
cd "$(dirname "$0")"
source_dir="$PWD"
case "$(uname -s)" in
  Darwin) base="$HOME/Library/Application Support/DBMetron"; os=apple-darwin ;;
  Linux) base="$HOME/.local/share/dbmetron"; os=unknown-linux-gnu ;;
  *) echo "Use macOS or Ubuntu." >&2; exit 1 ;;
esac
fail() {
  echo "$1" >&2
  if [[ $os == apple-darwin && ! -t 0 ]]; then
    /usr/bin/osascript -e 'on run argv' -e 'display alert "DBMetron Installer" message (item 1 of argv)' -e 'end run' "$1" || true
  fi
  exit 1
}
[[ $EUID != 0 ]] || fail "Run the installer as your regular user without sudo."
if [[ ${1:-} == --launch ]]; then
  shift
  [[ -x "$base/current/start.sh" ]] || fail "Run the DBMetron installer first."
  exec "$base/current/start.sh" "$@"
fi
unset PYTHONHOME PYTHONPATH
export PYTHONDONTWRITEBYTECODE=1
cd "$HOME"
runtime="$base/python-3.12.16"
for python in "$runtime/bin/python3" /opt/homebrew/bin/python3.12 /usr/local/bin/python3.12 python3.12 python3.11 python3 python3.13 python3.10; do
  path=$(command -v "$python") || continue
  if [[ $os == apple-darwin && $path == /usr/bin/python3 ]] && ! /usr/bin/xcode-select -p >/dev/null 2>&1; then continue; fi
  if "$path" -I -B -c 'import ssl,ensurepip,sys,venv;sys.exit(not (3,10) <= sys.version_info[:2] <= (3,13))' 2>/dev/null; then
    exec "$path" -I -B "$source_dir/wizard.py" "$@"
  fi
done
case "$(uname -m)" in
  arm64|aarch64) arch=aarch64 ;;
  x86_64) arch=x86_64 ;;
  *) fail "Install Python 3.10 through 3.13 with venv and retry." ;;
esac
case "$arch-$os" in
  aarch64-apple-darwin) hash=608715a9847420a9928bdf8d2fb8138b85fdd688880a5f957c25513160597255 ;;
  x86_64-apple-darwin) hash=c6383b7e07bfda82bde259e716b1a66b57e794601bc883c4a60a14d5685fa995 ;;
  aarch64-unknown-linux-gnu) hash=377068f63325422b75679c9c1b3f9a73d5630ea545b289cfe4bc6b969dfd1c20 ;;
  x86_64-unknown-linux-gnu) hash=482ab7e324d42b0701f9ae88a8a86e9591b84a9a89d69e91d760796474609aad ;;
esac
question="No compatible Python with venv was found. Download private Python 3.12.16 from Astral on GitHub to start DBMetron setup?"
if [[ $os == apple-darwin && ! -t 0 ]]; then
  /usr/bin/osascript -e "display dialog \"$question\" buttons {\"Cancel\", \"Download\"} default button \"Download\" cancel button \"Cancel\" with title \"DBMetron Installer\"" || exit 1
else
  read -r -p "$question [y/N] " answer || fail "Start ./install.sh from a terminal to approve Python setup."
  [[ $answer == [yY] ]] || exit 1
fi
mkdir -p "$base"
tmp=$(mktemp -d "$base/.bootstrap-XXXXXXXX")
trap 'rm -rf -- "$tmp"' EXIT
url="https://github.com/astral-sh/python-build-standalone/releases/download/20261215/cpython-3.12.16%2B20261215-$arch-$os-install_only_stripped.tar.gz"
curl -q -fsSL --proto '=https' --proto-redir '=https' --retry 2 --max-time 300 "$url" -o "$tmp/python.tgz" || fail "Python download failed. Check curl and your internet connection."
if [[ $os == apple-darwin ]]; then
  digest=$(shasum -a 256 "$tmp/python.tgz")
else
  digest=$(sha256sum "$tmp/python.tgz")
fi
[[ ${digest%% *} == "$hash" ]] || fail "Python checksum mismatch. The download was discarded."
tar -xzf "$tmp/python.tgz" -C "$tmp" || fail "Could not extract Python."
[[ ! -e "$runtime" ]] || fail "The private Python installation is incomplete. Move $runtime aside and retry."
mv "$tmp/python" "$runtime"
rm -rf -- "$tmp"
trap - EXIT
exec "$runtime/bin/python3" -I -B "$source_dir/wizard.py" "$@"
