#!/usr/bin/env sh
# Stops only the recorded companion_server.py process for this checkout.
set -e
cd "$(dirname "$0")"
PY="${PYTHON:-.venv/bin/python}"
if [ -z "${PYTHON:-}" ] && [ ! -x "$PY" ]; then
  PY=python3
fi
exec "$PY" scripts/companion_lifecycle.py stop
