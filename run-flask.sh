#!/usr/bin/env bash
# Run only the Flask web app in the foreground; no email watcher or tunnel.
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="${APP_DIR:-$SCRIPT_DIR}"
PYTHON_BIN="${PYTHON_BIN:-${APP_PYTHON:-python3}}"

if [[ ! -d "$APP_DIR" || ! -f "$APP_DIR/app.py" ]]; then
  echo "Could not find app.py in APP_DIR: $APP_DIR" >&2
  exit 1
fi
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  echo "Python executable not found: $PYTHON_BIN" >&2
  exit 1
fi
if ! "$PYTHON_BIN" -c 'import flask' >/dev/null 2>&1; then
  echo "Flask is not installed for $PYTHON_BIN." >&2
  echo "On a PC, install requirements.txt in your virtual environment; on Raspberry Pi OS, install python3-flask with apt." >&2
  exit 1
fi

export PYTHONUNBUFFERED=1
echo "Starting Flask only at http://127.0.0.1:5000. No email watcher or tunnel will be started."
echo "Keep this terminal open; press Ctrl+C to stop the app."
exec "$PYTHON_BIN" "$APP_DIR/app.py"
