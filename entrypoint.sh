#!/usr/bin/env bash
set -e

# Create runtime directories if missing
mkdir -p /config/user /config/base /reports /DS_Logs

# Ensure symlinks for legacy scripts and tools
ln -sf /app/legacy/disklayout_config.json /app/disklayout_config.json 2>/dev/null || true
ln -sf /app/legacy/render_case.py /app/render_case.py 2>/dev/null || true
ln -sf /config/user/mail_config.json /config/mail_config.json 2>/dev/null || true

echo "Starting Multi-Report GUI via Uvicorn/NiceGUI..."
cd /app
export PYTHONPATH="/app:${PYTHONPATH:-}"
exec python3 -m src.main
