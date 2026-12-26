#!/usr/bin/env python3
"""Manage a localhost.run SSH tunnel for a bounded on-demand session.

The email watcher starts this reconnecting manager only after an authorized
request, then stops it when the temporary session expires. If the network,
relay, or SSH process drops the connection, this manager retries with backoff.
"""

import ipaddress
import json
import os
import queue
import re
import signal
import smtplib
import socket
import subprocess
import threading
import time
from datetime import datetime
from email.mime.text import MIMEText
from pathlib import Path
from urllib.parse import urlsplit


BASE_DIR = Path(__file__).resolve().parent
APP_DIR = Path(os.environ.get("APP_DIR", str(BASE_DIR))).expanduser().resolve()


def _port_from_env(name, default):
    raw = os.environ.get(name, str(default))
    try:
        port = int(raw)
    except ValueError:
        raise SystemExit("{} must be an integer port".format(name))
    if not 1 <= port <= 65535:
        raise SystemExit("{} must be between 1 and 65535".format(name))
    return port


LOCAL_PORT = _port_from_env("LOCAL_PORT", 5000)
REMOTE_PORT = _port_from_env("REMOTE_PORT", 80)
SSH_PORT = _port_from_env("SSH_PORT", 22)
SSH_HOST = os.environ.get("SSH_HOST", "localhost.run")
SSH_USER = os.environ.get("SSH_USER", "nokey")
SSH_KEEPALIVE_INTERVAL = _port_from_env("SSH_KEEPALIVE_INTERVAL", 20)
SSH_KEEPALIVE_COUNT = _port_from_env("SSH_KEEPALIVE_COUNT", 3)
SSH_CONNECT_TIMEOUT = _port_from_env("SSH_CONNECT_TIMEOUT", 20)
URL_WAIT_SECONDS = _port_from_env("URL_WAIT_SECONDS", 150)
RETRY_MIN_SECONDS = _port_from_env("RETRY_MIN_SECONDS", 5)
RETRY_MAX_SECONDS = _port_from_env("RETRY_MAX_SECONDS", 60)

URL_FILE = Path(os.environ.get("URL_FILE", str(APP_DIR / "current_url.txt"))).expanduser()
STATE_FILE = Path(os.environ.get("STATE_FILE", str(APP_DIR / "tunnel_state.json"))).expanduser()
EMAIL_CONFIG = Path(os.environ.get("EMAIL_CONFIG", str(APP_DIR / "email_config.txt"))).expanduser()
EMAIL_ENABLED = os.environ.get("TUNNEL_EMAIL_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")
LOG_FILE = Path(os.environ.get("LOG_FILE", "/tmp/tunnel.log")).expanduser()

STOP_EVENT = threading.Event()
LOG_LOCK = threading.Lock()
URL_PATTERN = re.compile(r"https?://[A-Za-z0-9.-]+", re.IGNORECASE)
TUNNEL_HOST_PATTERN = re.compile(
    r"\b(?:[A-Za-z0-9-]+\.)+(?:lhr\.life|localhost\.run)\b", re.IGNORECASE
)


def _redact_urls(text):
    """Keep public tunnel URLs and bare generated hostnames out of logs."""
    text = URL_PATTERN.sub("[public tunnel URL]", text)
    return TUNNEL_HOST_PATTERN.sub("[public tunnel host]", text)


def log(message):
    line = "[{}] {}".format(datetime.now().strftime("%Y-%m-%d %H:%M:%S"), _redact_urls(str(message)))
    with LOG_LOCK:
        print(line, flush=True)
        try:
            LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(LOG_FILE), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:
            # The service journal still receives the message if /tmp is unavailable.
            pass


def extract_tunnel_url(line):
    """Return the public URL from localhost.run's "tunneled" status line."""
    if "tunneled" not in line.lower():
        return None

    # The relay may mention its own admin URL on other banner lines. Only parse
    # the explicit tunneled line and ignore the service's generic hostnames.
    for candidate in reversed(URL_PATTERN.findall(line)):
        candidate = candidate.rstrip(".,;:)]}")
        hostname = (urlsplit(candidate).hostname or "").lower()
        if hostname in ("localhost.run", "admin.localhost.run"):
            continue
        if hostname.endswith((".life", ".run")):
            return candidate
    return None


def relay_reports_tunnel_removed(line):
    """Detect localhost.run's explicit notice that a forwarded route was removed."""
    return re.search(r"\btunnel\b.*\bremoved\b", line, re.IGNORECASE) is not None


def _atomic_write(path, content, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(".{}.{}.tmp".format(path.name, os.getpid()))
    fd = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(str(temporary), mode)
        os.replace(str(temporary), str(path))
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def save_current_url(url, path=None):
    _atomic_write(path or URL_FILE, url + "\n")


def clear_current_url(path=None):
    """Invalidate the published URL without exposing a stale link to the watcher."""
    _atomic_write(path or URL_FILE, "")


def _read_state(path=None):
    try:
        data = json.loads(Path(path or STATE_FILE).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _save_state(url, local_ip):
    state = {
        "url": url,
        "local_ip": local_ip,
        "notified_at": datetime.now().isoformat(timespec="seconds"),
    }
    _atomic_write(STATE_FILE, json.dumps(state, sort_keys=True) + "\n")


def read_email_config(path=None):
    """Read KEY=VALUE config without shell evaluation."""
    config = {}
    try:
        lines = Path(path or EMAIL_CONFIG).read_text(encoding="utf-8").splitlines()
    except OSError:
        return config

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        config[key.strip()] = value.strip()

    # Google app passwords are often displayed in groups separated by spaces.
    if "EMAIL_PASSWORD" in config:
        config["EMAIL_PASSWORD"] = "".join(config["EMAIL_PASSWORD"].split())
    return config


def email_config_ready(config):
    """Reject missing, malformed and template credentials without exposing values."""
    address = (config.get("EMAIL_ADDRESS") or "").strip().casefold()
    password = (config.get("EMAIL_PASSWORD") or "").strip().casefold()
    compact_password = "".join(password.split())
    if not address or not password or "@" not in address or "." not in address.rsplit("@", 1)[-1]:
        return False
    if address == "your-address@example.com":
        return False
    placeholders = (
        "changeme", "change_me", "yourapppassword", "yourgoogleapppassword",
        "your16charpassword", "replacewithagoogleapppassword",
    )
    return compact_password not in placeholders and not password.startswith(
        ("your_", "your-", "replace-", "<", "[", "xxxxx")
    )


def error_detail(error):
    """Return a safe exception type and numeric SMTP code, never message data."""
    detail = type(error).__name__
    code = getattr(error, "smtp_code", None)
    if isinstance(code, int):
        detail += ", SMTP {}".format(code)
    return detail


def get_local_ip():
    """Find the IPv4 address used for the default route, with a safe fallback."""
    try:
        result = subprocess.run(
            ["ip", "-4", "route", "get", "1.1.1.1"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=3,
            check=False,
        )
        match = re.search(r"\bsrc\s+(\S+)", result.stdout)
        if match:
            return match.group(1)
    except (OSError, subprocess.SubprocessError):
        pass

    try:
        result = subprocess.run(
            ["hostname", "-I"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=3,
            check=False,
        )
        for candidate in result.stdout.split():
            try:
                address = ipaddress.ip_address(candidate)
                if not address.is_loopback and not address.is_link_local and address.version == 4:
                    return candidate
            except ValueError:
                continue
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"


def _send_email(url, local_ip, reconnected=False):
    config = read_email_config()
    if not email_config_ready(config):
        log("Tunnel is online, but email_config.txt is missing or still has placeholder credentials; no notification sent.")
        return False
    email_address = config["EMAIL_ADDRESS"].strip()
    email_password = "".join(config["EMAIL_PASSWORD"].split())

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    opening = "Tunnel connection re-established.\n\n" if reconnected else ""
    message = MIMEText(
        "{}Public URL:\n{}\n\nLocal network address:\nhttp://{}:{}\n\nTime: {}\n".format(
            opening, url, local_ip, LOCAL_PORT, now
        )
    )
    message["Subject"] = "Smart To-Do tunnel connection restored" if reconnected else "Smart To-Do tunnel is online"
    message["From"] = email_address
    message["To"] = email_address

    log("Sending tunnel URL/IP notification email{}.".format(" (connection restored)" if reconnected else ""))
    for attempt in range(1, 4):
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as server:
                server.login(email_address, email_password)
                server.send_message(message)
            log("Tunnel URL/IP notification email sent{}.".format(" (connection restored)" if reconnected else ""))
            return True
        except Exception as error:
            # Exception text can include account details; log only type and numeric SMTP code.
            log("Email attempt {}/3 failed ({}).".format(attempt, error_detail(error)))
            if attempt < 3 and not STOP_EVENT.wait(attempt * 3):
                continue
            break
    return False


def _publish_url(url, reconnected=False):
    local_ip = get_local_ip()
    previous = _read_state()
    changed = previous.get("url") != url or previous.get("local_ip") != local_ip
    if not reconnected:
        try:
            reconnected = URL_FILE.is_file() and not URL_FILE.read_text(encoding="utf-8").strip()
        except OSError:
            pass

    # Save the latest URL even if email is unavailable, so it can be checked locally.
    save_current_url(url)
    if reconnected:
        log("Tunnel reconnected (connection re-established); publishing the active URL.")
    elif changed:
        log("A new tunnel URL or LAN IP is active; publishing the active URL.")
    if not EMAIL_ENABLED:
        log("Tunnel URL published; the parent watcher handles email notifications.")
        return
    if not changed and not reconnected:
        log("Tunnel URL and LAN IP are unchanged; no duplicate email sent.")
        return

    if _send_email(url, local_ip, reconnected=reconnected):
        _save_state(url, local_ip)


def _resolve_relay():
    try:
        socket.getaddrinfo(SSH_HOST, SSH_PORT, type=socket.SOCK_STREAM)
        return True
    except OSError:
        return False


def wait_for_network(stop_event):
    """Wait for relay DNS; the forwarded local service need not be running."""
    next_status_log = 0
    while not stop_event.is_set():
        if _resolve_relay():
            log("Relay DNS is ready; opening the SSH tunnel.")
            return True

        now = time.monotonic()
        if now >= next_status_log:
            log("Waiting for DNS/network access to {}.".format(SSH_HOST))
            next_status_log = now + 30
        stop_event.wait(5)
    return False


def _ssh_command():
    # Keep the SSH session channel: localhost.run prints the assigned URL there.
    # -T disables a pseudo-terminal without suppressing the relay's status line.
    # An explicit config file lets isolated desktop diagnostics ignore user-added forwards.
    command = ["ssh"]
    ssh_config_file = os.environ.get("SSH_CONFIG_FILE")
    if ssh_config_file:
        command.extend(["-F", ssh_config_file])
    command.extend([
        "-T",
        "-p", str(SSH_PORT),
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout={}".format(SSH_CONNECT_TIMEOUT),
        "-o", "ExitOnForwardFailure=yes",
        "-o", "ServerAliveInterval={}".format(SSH_KEEPALIVE_INTERVAL),
        "-o", "ServerAliveCountMax={}".format(SSH_KEEPALIVE_COUNT),
        "-o", "TCPKeepAlive=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "IPQoS=none",
        "-R", "{}:127.0.0.1:{}".format(REMOTE_PORT, LOCAL_PORT),
        "{}@{}".format(SSH_USER, SSH_HOST),
    ])
    return command


def _ssh_output_reader(stream, output_queue):
    try:
        for raw_line in stream:
            output_queue.put(raw_line.rstrip("\r\n"))
    except OSError as error:
        output_queue.put("[SSH output reader: {}]".format(type(error).__name__))
    finally:
        output_queue.put(None)


def _next_output(output_queue, timeout):
    try:
        line = output_queue.get(timeout=max(0, timeout))
    except queue.Empty:
        return None, False
    if line is None:
        return None, True
    return line, False


def _terminate_ssh(proc, reader):
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                log("SSH process did not exit after SIGKILL.")
    if proc.stdout:
        try:
            proc.stdout.close()
        except OSError:
            pass
    reader.join(timeout=1)


def run_tunnel_session(stop_event, reconnected=False):
    """Run one SSH session; return True if a public URL was established."""
    command = _ssh_command()
    log("Opening reverse SSH tunnel to {}:{} for local port {}.".format(SSH_HOST, SSH_PORT, LOCAL_PORT))
    try:
        proc = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            close_fds=True,
            start_new_session=True,
        )
    except OSError as error:
        log("Could not start SSH ({}); will retry.".format(type(error).__name__))
        return False

    output_queue = queue.Queue()
    reader = threading.Thread(
        target=_ssh_output_reader,
        args=(proc.stdout, output_queue),
        name="ssh-output-reader",
        daemon=True,
    )
    reader.start()

    tunnel_url = None
    relay_removed = False
    deadline = time.monotonic() + URL_WAIT_SECONDS
    while not stop_event.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        line, eof = _next_output(output_queue, min(1, remaining))
        if line is not None:
            log("SSH: {}".format(line))
            if relay_reports_tunnel_removed(line):
                relay_removed = True
                log("Relay removed the tunnel before a URL was assigned.")
                break
            tunnel_url = extract_tunnel_url(line)
            if tunnel_url:
                break
        if eof or (proc.poll() is not None and output_queue.empty()):
            break

    if not tunnel_url:
        if not stop_event.is_set():
            exit_code = proc.poll()
            if relay_removed:
                status = "still running" if exit_code is None else "exited with code {}".format(exit_code)
                log("Relay removed the route; SSH process was {} before manager cleanup.".format(status))
            elif time.monotonic() >= deadline:
                log("Timed out waiting for localhost.run to assign a URL.")
            elif exit_code is None:
                log("SSH output ended while the process was still running; stopping it before retrying.")
            else:
                log("SSH process exited before a tunnel URL was assigned (exit code {}).".format(exit_code))
        _terminate_ssh(proc, reader)
        return False

    _publish_url(tunnel_url, reconnected=reconnected)
    log("Reverse tunnel established; leaving it running until SSH or the network drops.")

    while not stop_event.is_set():
        line, eof = _next_output(output_queue, 1)
        if line is not None:
            log("SSH: {}".format(line))
            if relay_reports_tunnel_removed(line):
                relay_removed = True
                log("Relay removed the route while SSH was connected; reconnecting.")
                break
            new_url = extract_tunnel_url(line)
            if new_url and new_url != tunnel_url:
                tunnel_url = new_url
                _publish_url(tunnel_url, reconnected=False)
        if eof or (proc.poll() is not None and output_queue.empty()):
            break

    if stop_event.is_set():
        log("Stopping SSH tunnel for system shutdown.")
    else:
        exit_code = proc.poll()
        status = "still running" if exit_code is None else "exited with code {}".format(exit_code)
        if relay_removed:
            log("Relay removed the route; SSH process was {} before manager cleanup.".format(status))
        else:
            log("SSH session output ended; process was {} before manager cleanup.".format(status))
    try:
        clear_current_url()
    except OSError as error:
        log("Could not clear the disconnected tunnel URL ({}).".format(type(error).__name__))
    _terminate_ssh(proc, reader)
    return True


def _request_stop(signum, _frame):
    log("Received signal {}; shutting down cleanly.".format(signum))
    STOP_EVENT.set()


def main():
    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)

    log("Tunnel supervisor started. No timer-based tunnel rotation is enabled.")
    retry_delay = RETRY_MIN_SECONDS
    has_connected = False
    while not STOP_EVENT.is_set():
        if not wait_for_network(STOP_EVENT):
            break

        established = run_tunnel_session(STOP_EVENT, reconnected=has_connected)
        if STOP_EVENT.is_set():
            break

        if established:
            has_connected = True
            retry_delay = RETRY_MIN_SECONDS
        else:
            retry_delay = min(max(RETRY_MIN_SECONDS, retry_delay * 2), RETRY_MAX_SECONDS)

        log("Retrying tunnel setup in {} seconds.".format(retry_delay))
        STOP_EVENT.wait(retry_delay)

    log("Tunnel supervisor stopped.")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        log("Unexpected manager error ({}).".format(type(error).__name__))
        raise
