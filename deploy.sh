#!/usr/bin/env bash
# deploy.sh
# Portable pre-flight launcher and wrapper executing deploy.py across TrueNAS SCALE and Linux distros.

set -e

# 1. Resolve script directory and immediately self-heal execute permissions
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
chmod +x "${SCRIPT_DIR}/deploy.sh" "${SCRIPT_DIR}/deploy.py" 2>/dev/null || true
cd "$SCRIPT_DIR"

# 2. Root / Sudo Auto-Escalation Check
if [ "$EUID" -ne 0 ]; then
    if command -v sudo >/dev/null 2>&1; then
        echo -e "\033[1;33m[!] Elevated privileges (sudo) required for storage container operations.\033[0m"
        echo -e "\033[1;36m[*] Escalating with sudo...\033[0m"
        exec sudo bash "${SCRIPT_DIR}/deploy.sh" "$@"
    else
        echo -e "\033[1;31m[ERROR] This deployment script requires root or sudo privileges.\033[0m"
        exit 1
    fi
fi

exec python3 "${SCRIPT_DIR}/deploy.py" "$@"
