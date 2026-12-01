#!/bin/bash
# RemoteShare — HOST launcher for macOS (the computer being shared).
# Double-click this in Finder, or run it from a terminal (flags pass through):
#   ./start-host.command --no-audio
#   ./start-host.command --signal ws://OTHER-RELAY:8080/ws
# First run creates .venv and installs dependencies; later runs just start.
# Dependencies are reinstalled automatically when requirements.txt changes.
set -e
cd "$(dirname "$0")"

pick_python() {
  for c in python3.12 python3.13 python3.11 python3.10 python3; do
    if command -v "$c" >/dev/null 2>&1 &&
       "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
      echo "$c"; return 0
    fi
  done
  return 1
}

if [ ! -x .venv/bin/python ]; then
  PY="$(pick_python)" || {
    echo "ERROR: Python 3.10+ not found. Install it first:  brew install python@3.12"
    read -r -p "Press Return to close." _; exit 1; }
  echo "[setup] First run — creating virtualenv…"
  "$PY" -m venv .venv
fi
if ! cmp -s requirements.txt .venv/.installed-requirements 2>/dev/null; then
  echo "[setup] Installing dependencies (one time, takes a minute)…"
  ./.venv/bin/python -m pip install --quiet --upgrade pip
  ./.venv/bin/python -m pip install --quiet -r requirements.txt
  cp requirements.txt .venv/.installed-requirements
  echo "[setup] Done."
fi
if [ "$1" = "--setup-only" ]; then exit 0; fi

echo "[host] Starting… (Ctrl-C to stop)"
exec ./.venv/bin/python host.py "$@"
