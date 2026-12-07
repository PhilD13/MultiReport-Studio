#!/usr/bin/env bash
# deploy.sh
# Portable POSIX wrapper executing deploy.py across TrueNAS SCALE and Linux distros.

set -e
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "${SCRIPT_DIR}/deploy.py" "$@"
