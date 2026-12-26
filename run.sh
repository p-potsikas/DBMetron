#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
if [[ ! -x .venv/bin/python ]]; then
    echo "DBMetron is not installed. See README.md or run ./setup-controller.sh" >&2
    exit 1
fi
exec .venv/bin/python app.py
