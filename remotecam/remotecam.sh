#!/usr/bin/env bash
# Linux / macOS:  ./remotecam.sh receive         (on the VPS)
#                 ./remotecam.sh send <vps>      (on the computer with the webcam)
set -e
cd "$(dirname "$0")"
if [ ! -f .venv/installed.txt ]; then
  PY=$(command -v python3.12 || command -v python3.11 || command -v python3)
  [ -x .venv/bin/python ] || "$PY" -m venv .venv
  .venv/bin/python -m pip install --upgrade pip
  .venv/bin/python -m pip install -r requirements.txt
  echo ok > .venv/installed.txt
fi
exec .venv/bin/python -m remotecam "$@"
