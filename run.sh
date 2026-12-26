#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
if [[ ! -x .venv/bin/python ]]; then
    if [[ -x "$HOME/.local/share/dbmetron/current/start.sh" || -x "$HOME/Library/Application Support/DBMetron/current/start.sh" ]]; then
        exec ./install.sh --launch "$@"
    fi
    echo "DBMetron is not installed. Run ./install.sh" >&2
    exit 1
fi
exec .venv/bin/python app.py
