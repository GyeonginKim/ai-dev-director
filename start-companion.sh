#!/usr/bin/env sh
# Starts companion_server.py in the background and records its PID in data/companion.pid.
set -e
cd "$(dirname "$0")"
PY="${PYTHON:-.venv/bin/python}"
if [ -z "${PYTHON:-}" ] && [ ! -x "$PY" ]; then
  PY=python3
fi
exec "$PY" scripts/companion_lifecycle.py start
