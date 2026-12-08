#!/usr/bin/env bash
# deploy.sh
# Portable wrapper executing deploy.py across TrueNAS SCALE and Linux distros.

set -e
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

chmod +x "${SCRIPT_DIR}/deploy.sh" 2>/dev/null || true
cd "$SCRIPT_DIR"

exec python3 "${SCRIPT_DIR}/deploy.py" "$@"
