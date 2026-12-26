#!/usr/bin/env python3
"""Watch a Gmail inbox and open one temporary localhost.run tunnel on request."""

import email
import email.header
import email.utils
import html
import imaplib
import os
import re
import secrets
import signal
import smtplib
import subprocess
import sys
import tempfile
import threading
import time
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from urllib.parse import quote, urlencode

import tunnel as tunnel_manager


BASE_DIR = Path(__file__).resolve().parent
APP_DIR = Path(os.environ.get("APP_DIR", str(BASE_DIR))).expanduser().resolve()
EMAIL_CONFIG = Path(
    os.environ.get("EMAIL_CONFIG", str(APP_DIR / "email_config.txt"))
).expanduser()
IMAP_HOST = os.environ.get("IMAP_HOST", "imap.gmail.com")


def _positive_int_env(name, default):
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError:
        raise SystemExit("{} must be a positive integer".format(name))
    if value < 1:
        raise SystemExit("{} must be a positive integer".format(name))
    return value


IMAP_PORT = _positive_int_env("IMAP_PORT", 993)
MAIL_POLL_SECONDS = _positive_int_env("MAIL_POLL_SECONDS", 30)
TUNNEL_DURATION_SECONDS = _positive_int_env("TUNNEL_DURATION_SECONDS", 20 * 60)
TUNNEL_SETUP_TIMEOUT_SECONDS = _positive_int_env("TUNNEL_SETUP_TIMEOUT_SECONDS", 180)

INITIAL_NOTICE = "The on-demand To-Do watcher is online."
RESTORED_NOTICE = "Internet/email connection restored; the To-Do app is available on the LAN."
LAN_CHANGED_NOTICE = "The To-Do LAN address changed."
TUNNEL_READY_NOTICE = "Temporary To-Do tunnel is ready."
TUNNEL_RESTORED_NOTICE = "Temporary To-Do tunnel connection restored; the tunnel is ready again."
TUNNEL_URL_CHANGED_NOTICE = "Temporary To-Do tunnel URL changed; the tunnel is ready."

REQUEST_SUBJECT = "Request Smart To-Do tunnel"
REQUEST_TOKEN_PATTERN = re.compile(
    r"(?im)^\s*TUNNEL_REQUEST_TOKEN\s*=\s*([A-Za-z0-9_-]+)\s*$"
)
STOP_EVENT = threading.Event()


def request_mailto(recipient, token):
    """Build the mailto link used by the one-tap email button."""
    body = "Please start a temporary Smart To-Do tunnel.\nTUNNEL_REQUEST_TOKEN={}\n".format(token)
    query = urlencode({"subject": REQUEST_SUBJECT, "body": body}, quote_via=quote)
    address = quote(recipient, safe="@.+-_")
    return "mailto:{}?{}".format(address, query)


def _decoded_header(value):
    if not value:
        return ""
    try:
        return str(email.header.make_header(email.header.decode_header(value)))
    except (TypeError, ValueError):
        return str(value)


def _part_text(part):
    payload = part.get_payload(decode=True)
    if payload is None:
        value = part.get_payload()
        return value if isinstance(value, str) else ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def _message_text(message):
    if message.is_multipart():
        parts = message.walk()
    else:
        parts = [message]
    for part in parts:
        if part.get_content_type() == "text/plain" and part.get_filename() is None:
            text = _part_text(part)
            if text:
                return text
    return ""


def is_authorized_request(raw_message, requester_email, expected_token):
    """Return True only for a matching request from the configured sender."""
    try:
        message = email.message_from_bytes(raw_message)
    except (TypeError, ValueError):
        return False

    sender = email.utils.parseaddr(_decoded_header(message.get("From", "")))[1].strip().lower()
    if sender != requester_email.strip().lower():
        return False
    if _decoded_header(message.get("Subject", "")).strip().casefold() != REQUEST_SUBJECT.casefold():
        return False

    match = REQUEST_TOKEN_PATTERN.search(_message_text(message))
    return bool(match and secrets.compare_digest(match.group(1), expected_token))


def _uid_values(data):
    if not data or data[0] is None:
        return []
    return [int(value) for value in data[0].split() if value.isdigit()]


def poll_mailbox(config, last_uid, request_token):
    """Check Gmail INBOX for new request messages; return (high-water UID, requests)."""
    address = config["EMAIL_ADDRESS"].strip()
    password = "".join(config["EMAIL_PASSWORD"].split())
    requester = (config.get("REQUESTER_EMAIL") or "").strip() or address
    host = config.get("IMAP_HOST", IMAP_HOST).strip()
    try:
        port = int(config.get("IMAP_PORT", IMAP_PORT))
    except (ValueError, TypeError):
        raise ValueError("IMAP_PORT must be an integer")

    client = imaplib.IMAP4_SSL(host, port, timeout=20)
    try:
        status, _ = client.login(address, password)
        if status != "OK":
            raise imaplib.IMAP4.error("mailbox login failed")
        status, _ = client.select("INBOX")
        if status != "OK":
            raise imaplib.IMAP4.error("could not open INBOX")

        if last_uid is None:
            status, data = client.uid("SEARCH", None, "ALL")
        else:
            status, data = client.uid("SEARCH", None, "UID", "{}:*".format(last_uid + 1))
        if status != "OK":
            raise imaplib.IMAP4.error("mailbox search failed")

        uids = sorted(uid for uid in _uid_values(data) if last_uid is None or uid > last_uid)
        high_water = max([last_uid or 0] + uids)
        if last_uid is None:
            return high_water, []

        requests = []
        for uid in uids:
            status, fetched = client.uid("FETCH", str(uid), "(BODY.PEEK[])")
            if status != "OK":
                raise imaplib.IMAP4.error("could not fetch a new inbox message")
            raw_message = next(
                (item[1] for item in fetched if isinstance(item, tuple) and isinstance(item[1], bytes)),
                None,
            )
            if raw_message and is_authorized_request(raw_message, requester, request_token):
                requests.append(uid)
        return high_water, requests
    finally:
        try:
            client.logout()
        except Exception:
            pass


def send_notice(config, request_token, local_ip, reason, tunnel_url=None, seconds_remaining=None):
    """Send a local-IP/status email with a mailto button; include URL when active."""
    address = (config.get("EMAIL_ADDRESS") or "").strip()
    password = "".join((config.get("EMAIL_PASSWORD") or "").split())
    requester = (config.get("REQUESTER_EMAIL") or address).strip() or address
    if not tunnel_manager.email_config_ready(config):
        tunnel_manager.log("Email config is missing or still has placeholder credentials; no on-demand notification sent.")
        return False

    local_url = "http://{}:{}".format(local_ip, tunnel_manager.LOCAL_PORT)
    subject = "Smart To-Do temporary tunnel is ready" if tunnel_url else "Smart To-Do access status"
    reason_text = reason.casefold()
    if any(word in reason_text for word in ("connection restored", "re-established", "reconnected")):
        subject = "Smart To-Do temporary tunnel connection restored" if tunnel_url else "Smart To-Do connection restored"
    elif reason == TUNNEL_URL_CHANGED_NOTICE:
        subject = "Smart To-Do temporary tunnel URL changed"
    # Requests must land in the mailbox this watcher polls; REQUESTER_EMAIL is
    # only the sender address authorized by is_authorized_request().
    button_url = request_mailto(address, request_token)

    lines = [reason, "", "Home/LAN app: {}".format(local_url)]
    if tunnel_url:
        lines.extend(["", "Temporary public tunnel:", tunnel_url])
        if seconds_remaining is not None:
            lines.append("It closes in about {} minute(s).".format(max(1, (seconds_remaining + 59) // 60)))
    lines.extend(["", "Request a fresh tunnel:", button_url])
    plain = "\n".join(lines) + "\n"

    html_parts = ["<p>{}</p>".format(html.escape(reason)), "<p>Home/LAN app: <a href=\"{}\">{}</a></p>".format(
        html.escape(local_url, quote=True), html.escape(local_url)
    )]
    if tunnel_url:
        html_parts.append(
            "<p>Temporary public tunnel: <a href=\"{}\">{}</a></p>".format(
                html.escape(tunnel_url, quote=True), html.escape(tunnel_url)
            )
        )
        if seconds_remaining is not None:
            html_parts.append(
                "<p>It closes in about {} minute(s).</p>".format(max(1, (seconds_remaining + 59) // 60))
            )
    html_parts.append(
        "<p><a style=\"display:inline-block;padding:12px 18px;background:#2563eb;"
        "color:#fff;text-decoration:none;border-radius:6px;font-weight:bold\" href=\"{}\">"
        "Request a temporary tunnel</a></p>".format(html.escape(button_url, quote=True))
    )

    message = MIMEMultipart("alternative")
    message["Subject"] = subject
    message["From"] = address
    message["To"] = address
    recipients = [address]
    if requester.casefold() != address.casefold():
        message["Cc"] = requester
        recipients.append(requester)
    message.attach(MIMEText(plain, "plain", "utf-8"))
    message.attach(MIMEText("\n".join(html_parts), "html", "utf-8"))

    tunnel_manager.log("Sending on-demand email: {}".format(reason))
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15) as server:
            server.login(address, password)
            server.send_message(message, to_addrs=recipients)
        tunnel_manager.log("On-demand email sent: {}".format(reason))
        return True
    except Exception as error:
        tunnel_manager.log("On-demand email failed ({}): {}".format(tunnel_manager.error_detail(error), reason))
        return False


def _read_url(path):
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _stop_child(process):
    if process is None or process.poll() is not None:
        return
    try:
        process.terminate()
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=12)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except ProcessLookupError:
            return
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            tunnel_manager.log("Tunnel manager child did not exit after kill.")


class TunnelSession:
    """Run the existing localhost.run reconnect manager for at most 20 minutes."""

    def __init__(self, app_dir, notify, duration_seconds=TUNNEL_DURATION_SECONDS,
                 setup_timeout_seconds=TUNNEL_SETUP_TIMEOUT_SECONDS, stop_event=None):
        self.app_dir = Path(app_dir).resolve()
        self.notify = notify
        self.duration_seconds = duration_seconds
        self.setup_timeout_seconds = setup_timeout_seconds
        self.stop_event = stop_event or STOP_EVENT
        self.lock = threading.Lock()
        self.active = False
        self.current_url = ""
        self.expires_at = None
        self.thread = None

    def snapshot(self):
        with self.lock:
            remaining = None
            if self.expires_at is not None:
                remaining = max(0, int(self.expires_at - time.monotonic()))
            return self.active, self.current_url, remaining

    def start(self):
        with self.lock:
            if self.active:
                return False
            self.active = True
            self.current_url = ""
            self.expires_at = None
            self.thread = threading.Thread(target=self._run, name="requested-tunnel", daemon=True)
            self.thread.start()
        return True

    def join(self, timeout=None):
        thread = self.thread
        if thread is not None:
            thread.join(timeout)

    def _set_url(self, url, first_url):
        with self.lock:
            self.current_url = url
            if first_url:
                self.expires_at = time.monotonic() + self.duration_seconds
            remaining = max(0, int(self.expires_at - time.monotonic())) if self.expires_at else None
        return remaining

    def _clear_url(self):
        with self.lock:
            self.current_url = ""

    def _run(self):
        process = None
        ready = False
        expires_at = None
        last_url = ""
        connection_lost = False
        url_notice_sent = False
        url_notice_reason = ""
        last_url_notice_at = None
        try:
            manager_path = self.app_dir / "tunnel.py"
            if not manager_path.is_file():
                raise FileNotFoundError("tunnel.py not found in {}".format(self.app_dir))

            with tempfile.TemporaryDirectory(prefix="todo-requested-tunnel-") as runtime_dir:
                runtime = Path(runtime_dir)
                url_file = runtime / "current_url.txt"
                environment = os.environ.copy()
                environment.update({
                    "APP_DIR": str(self.app_dir),
                    "EMAIL_CONFIG": os.devnull,
                    "TUNNEL_EMAIL_ENABLED": "0",
                    "LOCAL_PORT": str(tunnel_manager.LOCAL_PORT),
                    "URL_FILE": str(url_file),
                    "STATE_FILE": str(runtime / "tunnel_state.json"),
                    "LOG_FILE": str(tunnel_manager.LOG_FILE),
                })
                tunnel_manager.log("Starting a fresh localhost.run session for the email request.")
                process = subprocess.Popen(
                    [sys.executable, str(manager_path)],
                    cwd=str(self.app_dir),
                    env=environment,
                )
                setup_deadline = time.monotonic() + self.setup_timeout_seconds

                while not self.stop_event.is_set():
                    exit_code = process.poll()
                    if exit_code is not None:
                        if not ready:
                            tunnel_manager.log("Tunnel manager exited before it created a URL (exit code {}).".format(exit_code))
                            self.notify("Tunnel manager exited before it created a URL.", "", None)
                        else:
                            tunnel_manager.log("Tunnel manager exited after a URL was assigned (exit code {}); closing the requested session.".format(exit_code))
                            self._clear_url()
                        break

                    url = _read_url(url_file)
                    if not url and ready and not connection_lost:
                        connection_lost = True
                        self._clear_url()
                        tunnel_manager.log("Requested tunnel connection lost; waiting for SSH to reconnect.")
                    elif url and (not ready or connection_lost or url != last_url):
                        if not ready:
                            reason = TUNNEL_READY_NOTICE
                        elif connection_lost:
                            reason = TUNNEL_RESTORED_NOTICE
                            tunnel_manager.log("Requested tunnel connection restored; sending the active URL{}.".format(
                                " (changed)" if url != last_url else " (same URL)"
                            ))
                        else:
                            reason = TUNNEL_URL_CHANGED_NOTICE
                            tunnel_manager.log("Requested tunnel URL changed; sending the new URL.")

                        remaining = self._set_url(url, not ready)
                        if not ready:
                            ready = True
                            with self.lock:
                                expires_at = self.expires_at
                            tunnel_manager.log(
                                "Requested tunnel is active; its configured {}-second timer has started.".format(
                                    self.duration_seconds
                                )
                            )
                        last_url = url
                        connection_lost = False
                        url_notice_reason = reason
                        url_notice_sent = bool(self.notify(reason, url, remaining))
                        last_url_notice_at = time.monotonic()

                    now = time.monotonic()
                    if ready and expires_at is not None and now >= expires_at:
                        tunnel_manager.log("Requested tunnel reached its configured time limit.")
                        break
                    if not ready and now >= setup_deadline:
                        tunnel_manager.log("No localhost.run URL arrived before the setup timeout.")
                        self.notify("The tunnel did not start in time. You can request another one.", "", None)
                        break
                    if (
                        ready
                        and not connection_lost
                        and not url_notice_sent
                        and last_url_notice_at is not None
                        and now - last_url_notice_at >= MAIL_POLL_SECONDS
                    ):
                        _, current_url, remaining = self.snapshot()
                        if current_url:
                            tunnel_manager.log("Retrying requested tunnel URL email.")
                            url_notice_sent = bool(self.notify(url_notice_reason, current_url, remaining))
                            last_url_notice_at = time.monotonic()
                    self.stop_event.wait(1)

                if ready and not self.stop_event.is_set():
                    self.notify("The temporary tunnel has closed. Request another when needed.", "", None)
        except Exception as error:
            tunnel_manager.log("Could not run requested tunnel ({}).".format(type(error).__name__))
            if not self.stop_event.is_set():
                self.notify("The tunnel could not be started. Check the service log and request again.", "", None)
        finally:
            try:
                _stop_child(process)
            except Exception as error:
                tunnel_manager.log("Could not stop tunnel manager child ({}).".format(type(error).__name__))
            with self.lock:
                self.active = False
                self.current_url = ""
                self.expires_at = None
                self.thread = None


class OnDemandController:
    def __init__(self, config):
        self.config = config
        self.request_token = secrets.token_urlsafe(32)
        self.token_lock = threading.Lock()
        self.request_lock = threading.Lock()
        self.session = TunnelSession(APP_DIR, self._notify)
        self.last_notified_ip = None
        self.mailbox_was_online = False
        self.mailbox_failed = False
        self.last_error_log = None

    def _current_token(self):
        with self.token_lock:
            return self.request_token

    def _notify(self, reason, tunnel_url="", seconds_remaining=None):
        return send_notice(
            self.config,
            self._current_token(),
            tunnel_manager.get_local_ip(),
            reason,
            tunnel_url=tunnel_url or None,
            seconds_remaining=seconds_remaining,
        )

    def _handle_request(self):
        with self.request_lock:
            active, url, remaining = self.session.snapshot()
            if active:
                if url:
                    reason = "A temporary tunnel is already active. Use its current URL below."
                elif remaining is not None:
                    reason = "The temporary tunnel is reconnecting; its link will be emailed when it is ready."
                else:
                    reason = "A temporary tunnel is already starting; its link will be emailed when it is ready."
                self._notify(reason, url, remaining)
                return

            with self.token_lock:
                self.request_token = secrets.token_urlsafe(32)
            self._notify("Tunnel request received. Starting a fresh localhost.run tunnel now.")
            if not self.session.start():
                active, url, remaining = self.session.snapshot()
                self._notify("A temporary tunnel is already starting or active.", url, remaining)

    def run(self):
        last_uid = None
        pending_reason = INITIAL_NOTICE
        ip_change_pending = False
        while not STOP_EVENT.is_set():
            try:
                latest_uid, requests = poll_mailbox(
                    self.config,
                    last_uid,
                    self._current_token(),
                )
            except Exception as error:
                if self.mailbox_was_online:
                    tunnel_manager.log("Mailbox connection lost ({}); will retry.".format(type(error).__name__))
                self.mailbox_was_online = False
                self.mailbox_failed = True
                now = time.monotonic()
                if self.last_error_log is None or now - self.last_error_log >= 300:
                    tunnel_manager.log(
                        "IMAP poll failed ({}). Check Gmail IMAP access and the local email_config.txt.".format(
                            type(error).__name__
                        )
                    )
                    self.last_error_log = now
            else:
                if self.mailbox_failed:
                    tunnel_manager.log("Mailbox connection restored; sending a re-established-connection status email.")
                    pending_reason = RESTORED_NOTICE
                    self.mailbox_failed = False
                self.mailbox_was_online = True
                last_uid = latest_uid

                local_ip = tunnel_manager.get_local_ip()
                if local_ip != "unknown" and self.last_notified_ip is not None:
                    if local_ip != self.last_notified_ip:
                        if not ip_change_pending:
                            tunnel_manager.log("The To-Do LAN address changed.")
                        ip_change_pending = True
                    else:
                        ip_change_pending = False

                reason = pending_reason
                if ip_change_pending:
                    reason = "{} {}".format(reason, LAN_CHANGED_NOTICE) if reason else LAN_CHANGED_NOTICE
                if reason and self._notify(reason):
                    self.last_notified_ip = local_ip
                    pending_reason = None
                    ip_change_pending = False

                for _uid in requests:
                    tunnel_manager.log("Received an authorized on-demand tunnel request.")
                    self._handle_request()

            STOP_EVENT.wait(MAIL_POLL_SECONDS)

        self.session.join(timeout=15)


def _request_stop(signum, _frame):
    tunnel_manager.log("Received signal {}; stopping the on-demand watcher.".format(signum))
    STOP_EVENT.set()


def main():
    config = tunnel_manager.read_email_config(EMAIL_CONFIG)
    if not tunnel_manager.email_config_ready(config):
        raise SystemExit(
            "Set EMAIL_ADDRESS and EMAIL_PASSWORD in {} to your Gmail address and App Password (file mode 600).".format(EMAIL_CONFIG)
        )
    if not (APP_DIR / "tunnel.py").is_file():
        raise SystemExit("tunnel.py was not found in APP_DIR {}.".format(APP_DIR))
    if not shutil_which("ssh"):
        raise SystemExit("ssh is required to open the localhost.run reverse tunnel.")

    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)
    tunnel_manager.log(
        "On-demand tunnel watcher started; no public tunnel is open until an email request arrives."
    )
    OnDemandController(config).run()
    tunnel_manager.log("On-demand tunnel watcher stopped.")


def shutil_which(command):
    """Tiny wrapper to keep the module's dependencies in the standard library."""
    from shutil import which
    return which(command)


if __name__ == "__main__":
    main()
