#!/usr/bin/env bash
# Fresh Raspberry Pi setup for the Smart To-Do app and email-requested tunnel.
# App code is copied into APP_DIR; task data and credentials are never copied from this repo.
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="${APP_DIR:-/root/smart-todo}"
PYTHON_BIN="${PYTHON_BIN:-/usr/bin/python3}"
EMAIL_CONFIG="${EMAIL_CONFIG:-$APP_DIR/email_config.txt}"
APP_SERVICE="${APP_SERVICE:-smart-todo.service}"
WATCHER_SERVICE="on-demand-tunnel.service"
SYSTEMD_DIR="/etc/systemd/system"
TIMESTAMP="$(date +%Y%m%d%H%M%S)"

fail() {
  echo "Error: $*" >&2
  exit 1
}

if [[ "${EUID}" -ne 0 ]]; then
  fail "Run as root, for example: sudo ./setup-on-demand-pi.sh"
fi

pi_model=""
if [[ -r /proc/device-tree/model ]]; then
  pi_model="$(tr -d '\0' < /proc/device-tree/model 2>/dev/null || true)"
fi
[[ "$pi_model" == *"Raspberry Pi"* ]] || fail "This installer is for Raspberry Pi hardware; no Raspberry Pi model was detected."

if [[ "$APP_DIR" == *[[:space:]%]* || "$EMAIL_CONFIG" == *[[:space:]%]* || "$PYTHON_BIN" == *[[:space:]%]* ]]; then
  fail "APP_DIR, EMAIL_CONFIG, and PYTHON_BIN must not contain spaces or '%' in systemd unit paths."
fi
[[ -x "$PYTHON_BIN" ]] || fail "Python executable not found: $PYTHON_BIN (install Python 3 first)."
for command in systemctl install cmp cp mv grep date tr mkdir chmod sleep; do
  command -v "$command" >/dev/null 2>&1 || fail "Required command not found: $command"
done

[[ -f "$SCRIPT_DIR/app.py" ]] || fail "app.py is missing beside this installer."
[[ -f "$SCRIPT_DIR/tunnel.py" ]] || fail "tunnel.py is missing beside this installer."
[[ -f "$SCRIPT_DIR/on_demand_tunnel.py" ]] || fail "on_demand_tunnel.py is missing beside this installer."
[[ -f "$SCRIPT_DIR/run-flask.sh" ]] || fail "run-flask.sh is missing beside this installer."
[[ -f "$SCRIPT_DIR/email_config.example.txt" ]] || fail "email_config.example.txt is missing beside this installer."
for asset in index.html app.js app.css search.js search.css category-settings.js category-settings.css; do
  [[ -f "$SCRIPT_DIR/static/$asset" ]] || fail "static/$asset is missing beside this installer."
done

[[ "$APP_SERVICE" =~ ^[A-Za-z0-9_.@-]+\.service$ ]] || fail "APP_SERVICE must be a systemd .service unit name."

if systemctl cat tunnel.service >/dev/null 2>&1; then
  if systemctl is-active --quiet tunnel.service || systemctl is-enabled --quiet tunnel.service; then
    fail "An active or enabled tunnel.service already exists. This fresh installer will not stop or disable it; resolve that service yourself before starting a second tunnel manager."
  fi
fi

if ! "$PYTHON_BIN" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)' >/dev/null 2>&1; then
  fail "Python 3.9 or newer is required."
fi

APT_PACKAGES=()
if ! command -v ssh >/dev/null 2>&1; then
  APT_PACKAGES+=(openssh-client)
fi
if ! "$PYTHON_BIN" -c 'import flask' >/dev/null 2>&1; then
  if [[ "$PYTHON_BIN" != "/usr/bin/python3" ]]; then
    fail "Flask is missing from $PYTHON_BIN. Use the system Python or install Flask in that interpreter."
  fi
  APT_PACKAGES+=(python3-flask)
fi
if [[ "${#APT_PACKAGES[@]}" -gt 0 ]]; then
  command -v apt-get >/dev/null 2>&1 || fail "Missing dependencies: ${APT_PACKAGES[*]}. Install them, then rerun."
  echo "Installing Pi packages: ${APT_PACKAGES[*]}"
  apt-get update
  apt-get install -y "${APT_PACKAGES[@]}"
fi
"$PYTHON_BIN" - <<'PY' || fail "Python 3.9+ and Flask are required."
import flask
import sys
print("Using Python {}.{} with Flask.".format(sys.version_info.major, sys.version_info.minor))
PY
command -v ssh >/dev/null 2>&1 || fail "OpenSSH client was not installed."

APP_UNIT_EXISTS=0
if systemctl cat "$APP_SERVICE" >/dev/null 2>&1; then
  APP_UNIT_EXISTS=1
  if ! systemctl cat "$APP_SERVICE" 2>/dev/null | grep -Fq -- "$APP_DIR/app.py"; then
    fail "$APP_SERVICE does not appear to run $APP_DIR/app.py. Choose a new APP_SERVICE or inspect the existing unit."
  fi
else
  if "$PYTHON_BIN" - <<'PY'
import socket
with socket.socket() as sock:
    sock.settimeout(1)
    if sock.connect_ex(("127.0.0.1", 5000)) == 0:
        raise SystemExit(1)
PY
  then
    :
  else
    fail "Port 5000 is already serving an app, but $APP_SERVICE is not installed; refusing to start a duplicate server."
  fi
fi

mkdir -p "$APP_DIR/static" "$(dirname -- "$EMAIL_CONFIG")"

install_with_backup() {
  local source="$1" destination="$2" mode="$3"
  if [[ -f "$destination" ]] && cmp -s "$source" "$destination"; then
    return
  fi
  if [[ -e "$destination" ]]; then
    cp -a -- "$destination" "${destination}.pre-fresh-setup-${TIMESTAMP}"
    echo "Backed up $destination to ${destination}.pre-fresh-setup-${TIMESTAMP}"
  fi
  local temporary="${destination}.tmp.$$"
  install -m "$mode" "$source" "$temporary"
  mv -f -- "$temporary" "$destination"
}

# Install only code, assets, and a non-secret example. A blank tasks.db is created
# automatically by app.py on its first start; existing database/config files are kept.
install_with_backup "$SCRIPT_DIR/app.py" "$APP_DIR/app.py" 0644
install_with_backup "$SCRIPT_DIR/run-flask.sh" "$APP_DIR/run-flask.sh" 0755
chmod 0755 "$APP_DIR/run-flask.sh"
install_with_backup "$SCRIPT_DIR/tunnel.py" "$APP_DIR/tunnel.py" 0644
install_with_backup "$SCRIPT_DIR/on_demand_tunnel.py" "$APP_DIR/on_demand_tunnel.py" 0644
for asset in index.html app.js app.css search.js search.css category-settings.js category-settings.css; do
  install_with_backup "$SCRIPT_DIR/static/$asset" "$APP_DIR/static/$asset" 0644
done
if [[ ! -f "$APP_DIR/email_config.example.txt" ]]; then
  install -m 0644 "$SCRIPT_DIR/email_config.example.txt" "$APP_DIR/email_config.example.txt"
fi
if [[ ! -e "$EMAIL_CONFIG" ]]; then
  install -m 0600 "$SCRIPT_DIR/email_config.example.txt" "$EMAIL_CONFIG"
  echo "Created a private placeholder email config at $EMAIL_CONFIG."
else
  chmod 0600 "$EMAIL_CONFIG"
fi

EMAIL_CONFIG_READY=0
if "$PYTHON_BIN" - "$EMAIL_CONFIG" <<'PY'
import sys
from pathlib import Path

config = {}
for raw in Path(sys.argv[1]).read_text(encoding="utf-8").splitlines():
    line = raw.strip()
    if line and not line.startswith("#") and "=" in line:
        key, value = line.split("=", 1)
        config[key.strip()] = value.strip()
address = config.get("EMAIL_ADDRESS", "").strip()
password = "".join(config.get("EMAIL_PASSWORD", "").split())
placeholders = {"your-address@example.com", "replace-with-a-google-app-password"}
if not address or not password or address.casefold() in placeholders or password.casefold() in placeholders:
    raise SystemExit(1)
PY
then
  EMAIL_CONFIG_READY=1
fi

if [[ "$APP_UNIT_EXISTS" -eq 0 ]]; then
  APP_UNIT_PATH="$SYSTEMD_DIR/$APP_SERVICE"
  if [[ -e "$APP_UNIT_PATH" ]]; then
    cp -a -- "$APP_UNIT_PATH" "${APP_UNIT_PATH}.pre-fresh-setup-${TIMESTAMP}"
    echo "Backed up $APP_UNIT_PATH to ${APP_UNIT_PATH}.pre-fresh-setup-${TIMESTAMP}"
  fi
  cat > "$APP_UNIT_PATH" <<EOF
[Unit]
Description=Smart To-Do Flask application
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=$APP_DIR
Environment=PYTHONUNBUFFERED=1
ExecStart=$PYTHON_BIN $APP_DIR/app.py
Restart=always
RestartSec=5
TimeoutStopSec=20
KillMode=control-group

[Install]
WantedBy=multi-user.target
EOF
  chmod 0644 "$APP_UNIT_PATH"
fi

WATCHER_UNIT_PATH="$SYSTEMD_DIR/$WATCHER_SERVICE"
if [[ -e "$WATCHER_UNIT_PATH" ]]; then
  cp -a -- "$WATCHER_UNIT_PATH" "${WATCHER_UNIT_PATH}.pre-fresh-setup-${TIMESTAMP}"
  echo "Backed up $WATCHER_UNIT_PATH to ${WATCHER_UNIT_PATH}.pre-fresh-setup-${TIMESTAMP}"
fi
cat > "$WATCHER_UNIT_PATH" <<EOF
[Unit]
Description=Smart To-Do email-requested temporary tunnel watcher
Wants=network-online.target
Requires=$APP_SERVICE
After=network-online.target $APP_SERVICE
StartLimitIntervalSec=0

[Service]
Type=simple
User=root
WorkingDirectory=$APP_DIR
Environment=APP_DIR=$APP_DIR
Environment=EMAIL_CONFIG=$EMAIL_CONFIG
Environment=LOCAL_PORT=5000
Environment=MAIL_POLL_SECONDS=30
Environment=TUNNEL_DURATION_SECONDS=1200
Environment=TUNNEL_SETUP_TIMEOUT_SECONDS=180
Environment=PYTHONUNBUFFERED=1
UMask=0077
Nice=5
ExecStart=$PYTHON_BIN $APP_DIR/on_demand_tunnel.py
Restart=on-failure
RestartSec=10
TimeoutStopSec=35
KillMode=control-group

[Install]
WantedBy=multi-user.target
EOF
chmod 0644 "$WATCHER_UNIT_PATH"

systemctl daemon-reload
systemctl enable "$APP_SERVICE" >/dev/null
if systemctl is-active --quiet "$APP_SERVICE"; then
  systemctl restart "$APP_SERVICE"
else
  systemctl start "$APP_SERVICE"
fi

APP_READY=0
for ((attempt = 0; attempt < 30; attempt++)); do
  if "$PYTHON_BIN" - <<'PY' >/dev/null 2>&1
import json
import urllib.request

base = "http://127.0.0.1:5000"
with urllib.request.urlopen(base + "/", timeout=2) as response:
    html = response.read()
    if response.status != 200 or b"<title>Smart To-Do System</title>" not in html:
        raise SystemExit(1)
with urllib.request.urlopen(base + "/api/tasks", timeout=2) as response:
    json.load(response)
with urllib.request.urlopen(base + "/api/categories", timeout=2) as response:
    json.load(response)
PY
  then
    APP_READY=1
    break
  fi
  sleep 1
done
if [[ "$APP_READY" -ne 1 ]]; then
  echo "The app did not pass its local health check. The email watcher was not started." >&2
  systemctl --no-pager --full status "$APP_SERVICE" || true
  exit 1
fi

if [[ "$EMAIL_CONFIG_READY" -eq 1 ]]; then
  systemctl enable --now "$WATCHER_SERVICE"
else
  systemctl disable --now "$WATCHER_SERVICE" >/dev/null 2>&1 || true
fi

echo ""
echo "Fresh Pi setup complete. The app starts at boot; tasks.db is created automatically if needed."
echo "No public tunnel starts until an authorized email request is received."
echo ""
echo "App status:     systemctl status $APP_SERVICE"
echo "Watcher status: systemctl status $WATCHER_SERVICE"
echo "Watcher logs:   journalctl -u $WATCHER_SERVICE -f"
if [[ "$EMAIL_CONFIG_READY" -eq 1 ]]; then
  echo "Email config is set; the on-demand watcher is enabled and running."
else
  echo "Email config still contains placeholders; the watcher is installed but NOT started."
  echo "Edit credentials: sudo nano $EMAIL_CONFIG"
  echo "Then start it:    sudo systemctl enable --now $WATCHER_SERVICE"
fi
echo "Task database, category settings, and any existing email config were not replaced."
echo "Stop app:        sudo systemctl disable --now $APP_SERVICE"
