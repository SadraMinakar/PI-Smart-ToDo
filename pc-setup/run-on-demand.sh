#!/usr/bin/env bash
# Run the app and temporary email-requested tunnel watcher on a Linux PC.
set -euo pipefail

REPO_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
APP_PYTHON="${APP_PYTHON:-python3}"
EMAIL_CONFIG="${EMAIL_CONFIG:-$REPO_DIR/email_config.txt}"
FLASK_PID=""

cleanup() {
  local exit_code=$?
  trap - EXIT INT TERM
  if [[ -n "$FLASK_PID" ]]; then
    kill -TERM "$FLASK_PID" 2>/dev/null || true
    wait "$FLASK_PID" 2>/dev/null || true
  fi
  exit "$exit_code"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

cd "$REPO_DIR"

if ! command -v "$APP_PYTHON" >/dev/null 2>&1; then
  echo "Python executable not found: $APP_PYTHON" >&2
  exit 1
fi
if ! command -v ssh >/dev/null 2>&1; then
  echo "The OpenSSH client is required for the localhost.run tunnel." >&2
  exit 1
fi
if ! "$APP_PYTHON" -c 'import flask' >/dev/null 2>&1; then
  echo "Flask is not installed for $APP_PYTHON. Install requirements.txt in this Python environment." >&2
  exit 1
fi
if [[ ! -f "$EMAIL_CONFIG" ]]; then
  install -m 0600 "$REPO_DIR/email_config.example.txt" "$EMAIL_CONFIG"
  echo "Created a private placeholder config at $EMAIL_CONFIG. Edit it with your Gmail address and App Password, then rerun." >&2
  exit 1
fi
chmod 0600 "$EMAIL_CONFIG"

EMAIL_CONFIG="$EMAIL_CONFIG" PYTHONPATH="$REPO_DIR" "$APP_PYTHON" - <<'PY'
import os
import sys
import tunnel

config = tunnel.read_email_config(os.environ["EMAIL_CONFIG"])
address = config.get("EMAIL_ADDRESS", "").strip()
password = config.get("EMAIL_PASSWORD", "").strip()
placeholders = {"your-address@example.com", "replace-with-a-google-app-password"}
if not address or not password or address.casefold() in placeholders or password.casefold() in placeholders:
    raise SystemExit("Edit email_config.txt and replace the example Gmail address and App Password before starting the watcher.")
PY

if ! "$APP_PYTHON" - <<'PY'
import socket
with socket.socket() as sock:
    try:
        sock.bind(("0.0.0.0", 5000))
    except OSError:
        raise SystemExit(1)
PY
then
  echo "Port 5000 is already in use. Stop the existing app, or choose a supported port before running this script." >&2
  exit 1
fi

"$APP_PYTHON" app.py &
FLASK_PID=$!

"$APP_PYTHON" - <<'PY'
import json
import time
import urllib.request

base = "http://127.0.0.1:5000"
last_error = None
for _ in range(20):
    try:
        with urllib.request.urlopen(base + "/", timeout=2) as response:
            html = response.read()
            if response.status != 200 or b"<title>Smart To-Do System</title>" not in html:
                raise RuntimeError("the To-Do frontend is missing")
        with urllib.request.urlopen(base + "/api/tasks", timeout=2) as response:
            if response.status != 200:
                raise RuntimeError("/api/tasks returned HTTP {}".format(response.status))
            json.load(response)
        with urllib.request.urlopen(base + "/api/categories", timeout=2) as response:
            if response.status != 200:
                raise RuntimeError("/api/categories returned HTTP {}".format(response.status))
        print("To-Do frontend, task API, and category settings are responding on port 5000.")
        break
    except Exception as error:
        last_error = error
        time.sleep(1)
else:
    raise SystemExit("Flask did not become ready: {}".format(last_error))
PY

echo "Starting the on-demand mailbox watcher. No public tunnel is opened until an authorized email request arrives."
echo "Gmail sends notifications with SMTP and receives requests with IMAP. The default tunnel limit is 20 minutes."
echo "Keep this terminal open. Press Ctrl+C to stop the watcher and local Flask server."
echo "The app creates a blank tasks.db on first start; task data is kept locally."
echo ""

APP_DIR="$REPO_DIR" EMAIL_CONFIG="$EMAIL_CONFIG" LOCAL_PORT=5000 SSH_CONFIG_FILE=/dev/null \
  "$APP_PYTHON" "$REPO_DIR/on_demand_tunnel.py"
