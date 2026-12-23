#!/usr/bin/env bash
# ==============================================================================
# MultiReport Studio — Host Deployment Entrypoint Wrapper
# Launches deploy.py cleanly without forcing root escalation upfront.
# ==============================================================================
set -e

# Resolve script root directory
BASE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)"
cd "${BASE_DIR}"

# Verify python3 is installed on host
if ! command -v python3 >/dev/null 2>&1; then
    echo -e "\033[1;31m[ERROR] python3 is required on host to run the deployment manager.\033[0m"
    echo -e "Please install python3 using your distribution package manager."
    exit 1
fi

# Execute deploy.py directly as current user
exec python3 "${BASE_DIR}/deploy.py" "$@"
