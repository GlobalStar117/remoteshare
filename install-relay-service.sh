#!/bin/bash
# RemoteShare RELAY — install it as a permanent service on a Linux server
# (systemd). It then starts at boot and restarts by itself if it ever stops.
#
# On the server, in the folder that holds relay.py and viewer.html:
#   sudo bash install-relay-service.sh --turn turn:<server-ip>:3478 --turn-user USER --turn-pass PASS
# Any relay.py flags work (see relay.py --help). Run it again to change flags.
# After copying a new viewer.html nothing needs restarting; after a new
# relay.py:  sudo systemctl restart remoteshare-relay
set -e
cd "$(dirname "$0")"
DIR="$(pwd)"
NAME="remoteshare-relay"

if [ "$(id -u)" != 0 ]; then echo "Please run with sudo:  sudo bash $0 $*"; exit 1; fi
if ! command -v systemctl >/dev/null 2>&1; then
  echo "This server has no systemd. Start the relay by hand instead:"
  echo "  nohup python3 relay.py $* > relay.log 2>&1 &"
  exit 1
fi
for f in relay.py viewer.html; do
  [ -f "$f" ] || { echo "ERROR: $f is missing in $DIR"; exit 1; }
done

PY="$(command -v python3 || true)"
[ -n "$PY" ] || { echo "ERROR: python3 not found (Ubuntu/Debian: apt install python3 python3-venv)"; exit 1; }
if [ ! -x .venv-relay/bin/python ]; then
  echo "[setup] creating .venv-relay…"
  "$PY" -m venv .venv-relay || { echo "ERROR: run  apt install python3-venv  and try again"; exit 1; }
fi
echo "[setup] installing aiohttp…"
./.venv-relay/bin/python -m pip install --quiet --upgrade pip aiohttp

# The exact command line lives in a small script (it holds the TURN password,
# so only its owner can read it); systemd just runs that script.
ARGS=""
for a in "$@"; do ARGS="$ARGS $(printf '%q' "$a")"; done
cat > relay-run.sh <<EOF
#!/bin/bash
exec $(printf '%q' "$DIR/.venv-relay/bin/python") $(printf '%q' "$DIR/relay.py") --port 8080$ARGS
EOF
RUN_AS="${SUDO_USER:-root}"
chown "$RUN_AS" relay-run.sh
chmod 700 relay-run.sh

cat > "/etc/systemd/system/$NAME.service" <<EOF
[Unit]
Description=RemoteShare relay (viewer page + signalling)
After=network-online.target
Wants=network-online.target

[Service]
User=$RUN_AS
WorkingDirectory=$DIR
ExecStart=/bin/bash "$DIR/relay-run.sh"
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

# A relay started by hand from this folder (e.g. "python relay.py") holds port
# 8080: stop it so the service can take over.
for pid in $(pgrep -f 'relay\.py' || true); do
  cwd="$(readlink -f "/proc/$pid/cwd" 2>/dev/null || true)"
  cmd="$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true)"
  if [ "$cwd" = "$DIR" ] || [[ "$cmd" == *"$DIR/relay.py"* ]]; then
    echo "[setup] stopping the relay that was started by hand (pid $pid)"
    kill "$pid" 2>/dev/null || true
  fi
done
sleep 1
if command -v ss >/dev/null 2>&1 && ss -ltn 2>/dev/null | grep -q ':8080 '; then
  if ! systemctl is-active --quiet "$NAME"; then
    echo "WARNING: something else is using port 8080:"
    ss -ltnp 2>/dev/null | grep ':8080 ' || true
    echo "Stop it (Ctrl-C in its terminal), then run this script again."
    exit 1
  fi
fi

systemctl daemon-reload
systemctl enable "$NAME" >/dev/null 2>&1
systemctl restart "$NAME"
sleep 2
if systemctl is-active --quiet "$NAME"; then
  IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
  echo
  echo "Relay is running as a service and starts at every boot."
  echo "  Viewer page : http://${IP:-<this-server>}:8080/   (or the server's public IP)"
  echo "  Logs        : journalctl -u $NAME -f"
  echo "  Restart     : sudo systemctl restart $NAME"
  echo "  Stop        : sudo systemctl stop $NAME"
else
  echo "The relay did not start. Last log lines:"
  journalctl -u "$NAME" -n 20 --no-pager
  exit 1
fi
