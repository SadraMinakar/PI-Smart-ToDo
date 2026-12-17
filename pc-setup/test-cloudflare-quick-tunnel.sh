#!/usr/bin/env bash
# Isolated Cloudflare Quick Tunnel diagnostic on Linux PC.
# Serves only a static smoke-test page from loopback; does not use the To-Do app.
set -euo pipefail

REPO_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
TEST_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/pi-cloudflared-test.XXXXXX")"
WWW_DIR="$TEST_ROOT/www"
CF_HOME="$TEST_ROOT/cloudflared-home"
PORT="${LOCAL_PORT:-18766}"
CF_PROTOCOL="${TUNNEL_PROTOCOL:-auto}"
HTTP_PID=""
CF_PID=""

cleanup() {
  local exit_code=$?
  trap - EXIT INT TERM
  if [[ -n "$CF_PID" ]]; then
    kill -TERM "$CF_PID" 2>/dev/null || true
    wait "$CF_PID" 2>/dev/null || true
  fi
  if [[ -n "$HTTP_PID" ]]; then
    kill -TERM "$HTTP_PID" 2>/dev/null || true
    wait "$HTTP_PID" 2>/dev/null || true
  fi
  rm -rf -- "$TEST_ROOT"
  exit "$exit_code"
}
trap cleanup EXIT INT TERM

if ! command -v python3 >/dev/null 2>&1; then
  echo "This diagnostic needs Python 3." >&2
  exit 1
fi
if ! command -v cloudflared >/dev/null 2>&1; then
  echo "cloudflared is not installed. Install the official Cloudflare package, then rerun." >&2
  echo "See the Cloudflare Quick Tunnel instructions in README.md." >&2
  exit 1
fi
if [[ "$CF_PROTOCOL" != "auto" && "$CF_PROTOCOL" != "quic" && "$CF_PROTOCOL" != "http2" ]]; then
  echo "TUNNEL_PROTOCOL must be auto, quic, or http2." >&2
  exit 2
fi

mkdir -p "$WWW_DIR" "$CF_HOME"
cp "$REPO_DIR/pc-setup/index.html" "$WWW_DIR/index.html"

python3 -m http.server "$PORT" --bind 127.0.0.1 --directory "$WWW_DIR" \
  >"$TEST_ROOT/http-server.log" 2>&1 &
HTTP_PID=$!

# Confirm the isolated local page is ready before contacting Cloudflare.
LOCAL_PORT_TO_CHECK="$PORT" python3 - <<'PY'
import os
import time
import urllib.request

url = "http://127.0.0.1:{}/".format(os.environ["LOCAL_PORT_TO_CHECK"])
for _ in range(30):
    try:
        with urllib.request.urlopen(url, timeout=1) as response:
            if response.status == 200 and b"SSH tunnel is forwarding correctly" in response.read():
                print("Local test page is ready on {}".format(url))
                break
    except Exception:
        time.sleep(1)
else:
    raise SystemExit("The local test page did not start; check the port and try another LOCAL_PORT.")
PY

echo ""
echo "Starting an unauthenticated Cloudflare Quick Tunnel to http://127.0.0.1:${PORT}."
echo "Cloudflared uses temporary config/home directories; no Pi files or credentials are used."
echo "Copy the https://...trycloudflare.com URL from cloudflared's output and open it."
echo "Leave this terminal open for at least 25 minutes; this script has no scheduled reset."
echo "The Quick Tunnel URL is temporary and this is not a production hosting setup."
echo "Press Ctrl+C to stop; the local test server and temporary files will be cleaned up."
echo ""

HOME="$CF_HOME" XDG_CONFIG_HOME="$CF_HOME" \
  cloudflared tunnel --protocol "$CF_PROTOCOL" --url "http://127.0.0.1:${PORT}" &
CF_PID=$!
wait "$CF_PID"
