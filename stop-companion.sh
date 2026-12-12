#!/usr/bin/env sh
# Stops only the recorded companion_server.py process for this checkout.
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
exec "$PY" scripts/companion_lifecycle.py stop
