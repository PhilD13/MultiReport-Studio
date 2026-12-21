#!/usr/bin/env bash
# deploy.sh
# Portable pre-flight launcher and wrapper executing deploy.py across TrueNAS SCALE and Linux distros.

set -e

# 1. Resolve script directory and immediately self-heal execute permissions
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
chmod +x "${SCRIPT_DIR}/deploy.sh" "${SCRIPT_DIR}/deploy.py" 2>/dev/null || true
cd "$SCRIPT_DIR"

exec python3 "${SCRIPT_DIR}/deploy.py" "$@"
