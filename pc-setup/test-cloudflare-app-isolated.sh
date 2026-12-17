#!/usr/bin/env bash
# Run an isolated copy of the To-Do app behind a Cloudflare Quick Tunnel on a Linux PC.
# Uses a fresh temporary SQLite database and only binds the app to loopback.
set -euo pipefail

REPO_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
TEST_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/todo-cloudflared-app.XXXXXX")"
APP_DIR="$TEST_ROOT/app"
CF_HOME="$TEST_ROOT/cloudflared-home"
PORT="${LOCAL_PORT:-18767}"
APP_PYTHON="${APP_PYTHON:-python3}"
if [[ "$APP_PYTHON" == */* && "$APP_PYTHON" != /* ]]; then
  APP_PYTHON="$REPO_DIR/$APP_PYTHON"
fi
APP_PID=""
CF_PID=""

cleanup() {
  local exit_code=$?
  trap - EXIT INT TERM
  if [[ -n "$CF_PID" ]]; then
    kill -TERM "$CF_PID" 2>/dev/null || true
    wait "$CF_PID" 2>/dev/null || true
  fi
  if [[ -n "$APP_PID" ]]; then
    kill -TERM "$APP_PID" 2>/dev/null || true
    wait "$APP_PID" 2>/dev/null || true
  fi
  rm -rf -- "$TEST_ROOT"
  exit "$exit_code"
}
trap cleanup EXIT INT TERM

if ! command -v "$APP_PYTHON" >/dev/null 2>&1; then
  echo "Python executable not found: $APP_PYTHON" >&2
  echo "Set APP_PYTHON to the interpreter where Flask is installed." >&2
  exit 1
fi
if ! "$APP_PYTHON" -c 'import flask' >/dev/null 2>&1; then
  echo "Flask is not installed for $APP_PYTHON." >&2
  echo "If you already use a virtual environment, run with APP_PYTHON=/path/to/venv/bin/python." >&2
  exit 1
fi
if ! command -v cloudflared >/dev/null 2>&1; then
  echo "cloudflared is not installed. Install the official Cloudflare package first." >&2
  exit 1
fi

# Refuse to reuse an existing server's port; choose another with LOCAL_PORT=18768.
PORT_TO_CHECK="$PORT" "$APP_PYTHON" - <<'PY'
import os
import socket

port = int(os.environ["PORT_TO_CHECK"])
with socket.socket() as sock:
    try:
        sock.bind(("127.0.0.1", port))
    except OSError:
        raise SystemExit("Port {} is already in use; retry with LOCAL_PORT=18768 (or another free port).".format(port))
PY

mkdir -p "$APP_DIR/static" "$CF_HOME"
cp "$REPO_DIR/app.py" "$APP_DIR/app.py"
cp -a "$REPO_DIR/static/." "$APP_DIR/static/"
# Deliberately do not copy tasks.db: app.init_db() creates a blank disposable DB here.
# Run outside the repository so Python cannot accidentally import its app.py/tasks.db.
cd "$TEST_ROOT"

PYTHONPATH="$APP_DIR" APP_TEST_PORT="$PORT" "$APP_PYTHON" \
  >"$TEST_ROOT/app.log" 2>&1 <<'PY' &
import os
import threading
import app

app.init_db()
threading.Thread(target=app.background_day_checker, daemon=True).start()
app.app.run(
    host="127.0.0.1",
    port=int(os.environ["APP_TEST_PORT"]),
    debug=False,
    use_reloader=False,
)
PY
APP_PID=$!

if ! PORT_TO_CHECK="$PORT" "$APP_PYTHON" - <<'PY'
import json
import os
import time
import urllib.request

port = os.environ["PORT_TO_CHECK"]
base = "http://127.0.0.1:{}".format(port)
last_error = None
for _ in range(30):
    try:
        with urllib.request.urlopen(base + "/", timeout=2) as response:
            if response.status != 200:
                raise RuntimeError("app root returned HTTP {}".format(response.status))
            html = response.read().decode("utf-8")
        # A successful HTTP status alone can still be an empty/blank frontend.
        required_frontend = (
            "<title>Smart To-Do System</title>",
            'id="root"',
            'src="/app.js"',
            'href="/app.css"',
            'src="/category-settings.js"',
        )
        if len(html) < 1000 or any(marker not in html for marker in required_frontend):
            raise RuntimeError("served frontend is missing the To-Do title, root, or separate app assets")
        for path in ("/app.js", "/app.css", "/search.js", "/category-settings.js", "/category-settings.css"):
            with urllib.request.urlopen(base + path, timeout=2) as response:
                if response.status != 200:
                    raise RuntimeError("{} returned HTTP {}".format(path, response.status))
        with urllib.request.urlopen(base + "/api/tasks", timeout=2) as response:
            if response.status != 200:
                raise RuntimeError("task API returned HTTP {}".format(response.status))
            json.load(response)
        with urllib.request.urlopen(base + "/api/categories", timeout=2) as response:
            if response.status != 200:
                raise RuntimeError("category API returned HTTP {}".format(response.status))
        print("Temporary To-Do frontend assets, task API, and categories are ready at {}".format(base))
        break
    except Exception as error:
        last_error = error
        time.sleep(1)
else:
    raise SystemExit("The temporary app did not become ready or its frontend/API check failed: {}".format(last_error))
PY
then
  echo "--- Isolated Flask app log ---" >&2
  cat "$TEST_ROOT/app.log" >&2 || true
  exit 1
fi

echo ""
echo "Starting an accountless Cloudflare Quick Tunnel over HTTP/2 to ${PORT}."
echo "This uses a fresh disposable database; no repository/Pi tasks.db or Cloudflare credentials are copied."
echo "The app binds only to 127.0.0.1. The public URL still has no login, so use only test data."
echo "Open the https://...trycloudflare.com URL printed by cloudflared and leave this terminal open for 24 hours."
echo "Press Ctrl+C to stop; the temporary app, database, credentials directory, and temporary files will be removed."
echo ""

HOME="$CF_HOME" XDG_CONFIG_HOME="$CF_HOME" \
  cloudflared tunnel --protocol http2 --url "http://127.0.0.1:${PORT}" &
CF_PID=$!
wait "$CF_PID"
