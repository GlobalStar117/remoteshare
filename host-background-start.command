#!/bin/bash
# RemoteShare — run the HOST in the BACKGROUND on macOS (no window, no Dock icon).
# Installs a LaunchAgent that starts host.py, keeps it alive, and starts it
# again at every login. Logs go to host.log / host.err in this folder.
#   Start : double-click this file (flags pass through, e.g. --no-audio)
#   Stop  : double-click host-background-stop.command
set -e
cd "$(dirname "$0")"
DIR="$(pwd)"
LABEL="com.remoteshare.host"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

./start-host.command --setup-only

EXTRA=""
for a in "$@"; do
  a="${a//&/&amp;}"; a="${a//</&lt;}"; a="${a//>/&gt;}"
  EXTRA="$EXTRA    <string>$a</string>
"
done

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
$EXTRA  </array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>$DIR/host.log</string>
  <key>StandardErrorPath</key><string>$DIR/host.err</string>
</dict>
</plist>
EOF

launchctl unload "$PLIST" 2>/dev/null || true
launchctl load -w "$PLIST"
sleep 2
echo "[host] Running in the background — no window, no Dock icon."
echo "[host] Logs:  $DIR/host.log   (errors: $DIR/host.err)"
echo "[host] It also restarts automatically at login."
echo "[host] To stop & disable: double-click host-background-stop.command"
if launchctl list | grep -q "$LABEL"; then
  echo "[host] confirmed running."
else
  echo "[host] WARNING: not listed — check $DIR/host.err"
fi
echo
./.venv/bin/python host.py --show-password
echo "Viewers need this password. (Change it: ./.venv/bin/python host.py --new-password,"
echo "then run this file again.)"
echo
FILESDIR="$HOME/Downloads/RemoteShare"; [ -d "$HOME/Downloads" ] || FILESDIR="$HOME/RemoteShare"
echo "[host] File transfer is on (upload + download). Shared folder:"
echo "       $FILESDIR"
echo "       Drop files there to let viewers download them. Limit it by running this file"
echo "       with --no-download (upload only) or --no-files (off). Exact status: host.log."
read -r -p "Press Return to close this window (the host keeps running)." _
