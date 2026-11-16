#!/bin/bash
# RemoteShare — HOST launcher (the machine being shared).
# Double-click this in Finder, or run it from a terminal.
#   First run : creates the .venv and installs dependencies (needs python3.12).
#   Every run : just launches host.py, dialing the relay baked into host.py.
# Pass flags through when run from a terminal, e.g.:
#   ./start-host.command --audio
#   ./start-host.command --signal ws://OTHER-RELAY:8080/ws
set -e
cd "$(dirname "$0")"

PY="$(command -v python3.12 || command -v python3 || true)"
if [ -z "$PY" ]; then
  echo "ERROR: Python 3 not found. Install it first:  brew install python@3.12"
  read -r -p "Press Return to close." _; exit 1
fi

if [ ! -d .venv ]; then
  echo "[setup] First run — creating virtualenv and installing dependencies…"
  "$PY" -m venv .venv
  ./.venv/bin/pip install --quiet --upgrade pip
  ./.venv/bin/pip install --quiet -r requirements.txt
  echo "[setup] Done."
fi

echo "[host] Starting… (Ctrl-C to stop)"
exec ./.venv/bin/python host.py "$@"
