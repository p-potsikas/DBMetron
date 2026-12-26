#!/usr/bin/env bash
# Compatibility entry point for managed Cassandra labs.
set -euo pipefail
cd "$(dirname "$0")"
exec bash ./setup-controller.sh --ssh
