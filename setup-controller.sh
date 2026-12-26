#!/usr/bin/env bash
# DBMetron controller • Ubuntu 24.04
set -euo pipefail
cd "$(dirname "$0")"
if (( $# > 1 )) || [[ -n "${1:-}" && "$1" != "--ssh" ]]; then
    echo "Usage: ./setup-controller.sh [--ssh]" >&2
    exit 2
fi
ssh_packages=()
if [[ ${1:-} == --ssh ]]; then ssh_packages+=(openssh-client); fi
sudo apt-get update
sudo apt-get install -y python3-venv openjdk-17-jre-headless curl ca-certificates "${ssh_packages[@]}"
python3 -m venv .venv
.venv/bin/python -m pip install -q -r requirements.txt
if [[ ! -d ycsb/lib && -z "${YCSB_HOME:-}" ]]; then
    tmp=$(mktemp -d .ycsb-XXXXXXXX)
    trap 'rm -rf -- "$tmp"' EXIT
    curl -fsSL --retry 3 -o "$tmp/release.tgz" \
      https://github.com/brianfrankcooper/YCSB/releases/download/0.17.0/ycsb-cassandra-binding-0.17.0.tar.gz
    echo "071f4b9e25d71c07362c25b5fbed10c73bc70f25889ea640d731116dd1794175  $tmp/release.tgz" | sha256sum --check
    mkdir "$tmp/ycsb"
    tar -xzf "$tmp/release.tgz" -C "$tmp/ycsb" --strip-components=1
    test -f "$tmp/ycsb/lib/cassandra-binding-0.17.0.jar"
    if [[ -e ycsb ]]; then
        echo 'The existing ycsb directory is incomplete. Check it before continuing.' >&2
        exit 1
    fi
    mv "$tmp/ycsb" ycsb
fi
.venv/bin/python -c 'from dbmetron.adapters import ADAPTERS; from dbmetron.workloads.ycsb import preflight; preflight(ADAPTERS["cassandra"])'
if [[ ${1:-} != --ssh ]]; then
    echo 'DBMetron is ready. Start it with ./run.sh and enter the Cassandra node IP addresses.'
    exit 0
fi
if [[ ! -e "$HOME/.ssh/id_ed25519" && ! -e "$HOME/.ssh/id_ed25519.pub" ]]; then
    mkdir -p "$HOME/.ssh"
    ssh-keygen -t ed25519 -f "$HOME/.ssh/id_ed25519"
fi
echo 'DBMetron is ready. Use ssh-copy-id USER@IP for each node, then start the dashboard with ./run.sh'
