#!/usr/bin/env bash
# DBMetron client • Ubuntu 24.04
set -euo pipefail
cd "$(dirname "$0")"
sudo apt-get update
sudo apt-get install -y python3-venv openjdk-17-jre-headless openssh-client curl ca-certificates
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
        echo 'Ο φάκελος ycsb υπάρχει ήδη και είναι ημιτελής. Έλεγξέ τον πριν συνεχίσεις.' >&2
        exit 1
    fi
    mv "$tmp/ycsb" ycsb
fi
.venv/bin/python -c 'from dbmetron.adapters import ADAPTERS; from dbmetron.workloads.ycsb import preflight; preflight(ADAPTERS["cassandra"])'
if [[ ! -e "$HOME/.ssh/id_ed25519" && ! -e "$HOME/.ssh/id_ed25519.pub" ]]; then
    mkdir -p "$HOME/.ssh"
    ssh-keygen -t ed25519 -f "$HOME/.ssh/id_ed25519"
fi
echo 'DBMetron • Μοίρασε το δημόσιο κλειδί με ssh-copy-id ΧΡΗΣΤΗΣ@IP. Δοκίμασε ./run.sh.'
