#!/usr/bin/env bash
# Safe Linux PC diagnostic for the localhost.run SSH tunnel manager.
# Serves only a disposable HTTP test page bound to loopback.
set -euo pipefail

REPO_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
TEST_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/localhost-run-test.XXXXXX")"
WWW_DIR="$TEST_ROOT/www"
STATE_DIR="$TEST_ROOT/state"
PORT="${LOCAL_PORT:-18765}"
KEEPALIVE_INTERVAL="${SSH_KEEPALIVE_INTERVAL:-10}"
KEEPALIVE_COUNT="${SSH_KEEPALIVE_COUNT:-6}"
HTTP_PID=""
TUNNEL_PID=""
LAST_URL=""

cleanup() {
  local exit_code=$?
  trap - EXIT INT TERM
  if [[ -n "$TUNNEL_PID" ]]; then
    kill -TERM "$TUNNEL_PID" 2>/dev/null || true
    wait "$TUNNEL_PID" 2>/dev/null || true
  fi
  if [[ -n "$HTTP_PID" ]]; then
    kill -TERM "$HTTP_PID" 2>/dev/null || true
    wait "$HTTP_PID" 2>/dev/null || true
  fi
  rm -rf -- "$TEST_ROOT"
  exit "$exit_code"
}
trap cleanup EXIT INT TERM

if ! command -v python3 >/dev/null 2>&1 || ! command -v ssh >/dev/null 2>&1; then
  echo "This diagnostic needs Python 3 and the OpenSSH client (ssh)." >&2
  exit 1
fi

mkdir -p "$WWW_DIR" "$STATE_DIR"
cp "$REPO_DIR/pc-setup/index.html" "$WWW_DIR/index.html"

python3 -m http.server "$PORT" --bind 127.0.0.1 --directory "$WWW_DIR" \
  >"$TEST_ROOT/http-server.log" 2>&1 &
HTTP_PID=$!

LOCAL_PORT_TO_CHECK="$PORT" python3 - <<'PY'
import os
import time
import urllib.request

url = "http://127.0.0.1:{}/".format(os.environ["LOCAL_PORT_TO_CHECK"])
for _ in range(30):
    try:
        with urllib.request.urlopen(url, timeout=1) as response:
            if response.status == 200 and b"SSH tunnel is forwarding correctly" in response.read():
                print("Local diagnostic page is ready on {}".format(url))
                break
    except Exception:
        time.sleep(1)
else:
    raise SystemExit("The local test page did not start; check the port and try another LOCAL_PORT.")
PY

verify_public_url() {
  local public_url="$1"
  PUBLIC_TEST_URL="$public_url" python3 - <<'PY'
import os
import time
from urllib.request import Request, urlopen

url = os.environ["PUBLIC_TEST_URL"]
marker = b"SSH tunnel is forwarding correctly"
for attempt in range(3):
    try:
        request = Request(url, headers={"Cache-Control": "no-cache"})
        with urlopen(request, timeout=5) as response:
            body = response.read(65536)
            if marker in body:
                print("Public URL check: local diagnostic page confirmed.")
            else:
                print("WARNING: public URL returned content without the test marker (HTTP {}).".format(response.status))
                print("The test serves only a static page; check for another active tunnel or a URL mismatch.")
            break
    except Exception as error:
        if attempt == 2:
            print("Public URL check could not complete ({}); open the URL manually to inspect it.".format(type(error).__name__))
        else:
            time.sleep(2)
PY
}

APP_DIR="$STATE_DIR" \
LOCAL_PORT="$PORT" \
SSH_KEEPALIVE_INTERVAL="$KEEPALIVE_INTERVAL" \
SSH_KEEPALIVE_COUNT="$KEEPALIVE_COUNT" \
SSH_CONFIG_FILE=/dev/null \
LOG_FILE="$STATE_DIR/tunnel.log" \
EMAIL_CONFIG="$STATE_DIR/no-email-config" \
  python3 "$REPO_DIR/tunnel.py" &
TUNNEL_PID=$!

echo ""
echo "SSH tunnel diagnostic is running. Open the printed public URL and look for the test page."
echo "Keepalive interval: ${KEEPALIVE_INTERVAL}s (max unanswered: ${KEEPALIVE_COUNT})."
echo "The diagnostic ignores your personal SSH config and does not use tasks.db or email credentials."
echo "Keep this terminal open. Press Ctrl+C to stop and remove the temporary page/state."
echo "The relay may throttle or remove a tunnel; keepalives cannot override relay-side limits."
echo ""

while kill -0 "$TUNNEL_PID" 2>/dev/null; do
  URL_FILE="$STATE_DIR/current_url.txt"
  if [[ -s "$URL_FILE" ]]; then
    CURRENT_URL="$(tr -d '\r\n' < "$URL_FILE")"
    if [[ -n "$CURRENT_URL" && "$CURRENT_URL" != "$LAST_URL" ]]; then
      LAST_URL="$CURRENT_URL"
      printf 'Current public test URL: %s\n' "$CURRENT_URL"
      verify_public_url "$CURRENT_URL"
      echo "Open it from a browser and verify the disposable test page appears."
    fi
  fi
  sleep 2
done

wait "$TUNNEL_PID"
