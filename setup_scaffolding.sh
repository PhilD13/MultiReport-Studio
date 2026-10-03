#!/usr/bin/env bash
set -euo pipefail

echo "=========================================================="
echo " Initializing multireport-gui Repository Structure"
echo "=========================================================="

# Create all application directories
mkdir -p legacy
mkdir -p config
mkdir -p reports
mkdir -p DS_Logs
mkdir -p src/config
mkdir -p src/hal
mkdir -p src/process
mkdir -p src/ui/views
mkdir -p src/utils

# Populate empty Python package markers
touch src/__init__.py
touch src/config/__init__.py
touch src/hal/__init__.py
touch src/process/__init__.py
touch src/ui/__init__.py
touch src/ui/views/__init__.py
touch src/utils/__init__.py

# Populate starter files if they do not exist
touch Dockerfile
touch docker-compose.yml
touch requirements.txt
touch entrypoint.sh

touch src/main.py
touch src/config/models.py
touch src/config/manager.py
touch src/hal/base.py
touch src/hal/live.py
touch src/hal/simulator.py
touch src/process/supervisor.py
touch src/process/telemetry.py
touch src/ui/layout.py
touch src/ui/views/dashboard.py
touch src/ui/views/config_zpool.py
touch src/ui/views/config_global_drives.py
touch src/ui/views/config_custom_drives.py
touch src/ui/views/diagnostics_wizard.py
touch src/ui/views/reports_viewer.py
touch src/ui/views/terminal_console.py
touch src/utils/notifications.py
touch src/utils/system_dump.py

# Ensure executable permissions for scripts
chmod +x setup_scaffolding.sh
chmod +x entrypoint.sh

echo "[✓] Directory tree and placeholder modules initialized successfully."
