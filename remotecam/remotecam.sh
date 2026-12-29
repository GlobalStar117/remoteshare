#!/usr/bin/env bash
# Linux / macOS:  ./remotecam.sh receive         (on the VPS)
#                 ./remotecam.sh send <vps>      (on the computer with the webcam)
set -e
cd "$(dirname "$0")"
# Installs on the first run, and again whenever requirements.txt changes.
if ! cmp -s requirements.txt .venv/installed.txt; then
  PY=$(command -v python3.12 || command -v python3.11 || command -v python3)
  [ -x .venv/bin/python ] || "$PY" -m venv .venv
  .venv/bin/python -m pip install --upgrade pip
  .venv/bin/python -m pip install -r requirements.txt
  cp requirements.txt .venv/installed.txt
fi
exec .venv/bin/python -m remotecam "$@"
