#!/usr/bin/env bash
# Resolve the active version once so a concurrent upgrade cannot mix releases.
set -eu
cd -P "$(dirname "$0")"
exec ./env/bin/python -E -s -B -m installer.launch "$@"
