#!/usr/bin/env bash
set -e

# Initialize required persistent directories
mkdir -p /config/user /config/base /reports

# Execute native Python application
exec python3 /app/src/main.py
