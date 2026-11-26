#!/bin/bash
# RemoteShare — stop the background HOST and disable login auto-start (macOS).
cd "$(dirname "$0")"
DIR="$(pwd)"
LABEL="com.remoteshare.host"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

if [ -f "$PLIST" ]; then
  launchctl unload -w "$PLIST" 2>/dev/null || true
  rm -f "$PLIST"
  echo "[host] Background host stopped and disabled."
else
  # Not installed as an agent — stop a host started from this folder, if any.
  pkill -f "$DIR/host.py" 2>/dev/null && echo "[host] Stopped running host.py." \
    || echo "[host] Nothing was running."
fi
read -r -p "Press Return to close." _
