#!/usr/bin/env sh
# Starts companion_server.py in the background and records its PID in data/companion.pid.
set -e
# Follow symlinks so the script also works when linked into a PATH directory.
self="$0"
while [ -L "$self" ]; do
  link="$(readlink "$self")"
  case "$link" in /*) self="$link" ;; *) self="$(dirname "$self")/$link" ;; esac
done
cd "$(dirname "$self")"
PY="${PYTHON:-.venv/bin/python}"
if [ -z "${PYTHON:-}" ] && [ ! -x "$PY" ]; then
  PY=python3
fi
exec "$PY" scripts/companion_lifecycle.py start
