#!/bin/bash
# RemoteShare — run the HOST fully in the BACKGROUND (no window, no Dock icon).
# Installs a macOS LaunchAgent that launches host.py, keeps it alive, and starts
# it again automatically at login. Logs go to host.log / host.err in this folder.
#   Start : double-click this file
#   Stop  : double-click host-background-stop.command
set -e
cd "$(dirname "$0")"
DIR="$(pwd)"
LABEL="com.remoteshare.host"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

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
fi

mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$DIR/.venv/bin/python</string>
    <string>$DIR/host.py</string>
  </array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$DIR/host.log</string>
  <key>StandardErrorPath</key><string>$DIR/host.err</string>
</dict>
</plist>
EOF

launchctl unload "$PLIST" 2>/dev/null || true
launchctl load -w "$PLIST"
sleep 1
echo "[host] Running in the background — no window, no Dock icon."
echo "[host] Logs:  $DIR/host.log   (errors: $DIR/host.err)"
echo "[host] It also restarts automatically at login."
echo "[host] To stop & disable: double-click host-background-stop.command"
if launchctl list | grep -q "$LABEL"; then
  echo "[host] confirmed running."
else
  echo "[host] WARNING: not listed — check $DIR/host.err"
fi
read -r -p "Press Return to close this window (the host keeps running)." _
