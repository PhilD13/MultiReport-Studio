#!/usr/bin/env bash
# Runs the test suite inside the container if running, or locally if python environment is ready
if docker compose ps | grep -q "multireport-gui"; then
    sudo docker compose exec multireport-gui python3 -m unittest discover tests
else
    python3 -m unittest discover tests
fi
