import threading
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import on_demand_tunnel


class OnDemandRequestTests(unittest.TestCase):
    def make_request(self, sender="todo@example.com", subject=None, token="one-time-token"):
        message = EmailMessage()
        message["From"] = sender
        message["To"] = "todo@example.com"
        message["Subject"] = subject or on_demand_tunnel.REQUEST_SUBJECT
        message.set_content("Please start a tunnel.\nTUNNEL_REQUEST_TOKEN={}\n".format(token))
        return message.as_bytes()

    def test_accepts_matching_sender_subject_and_token(self):
        raw = self.make_request()
        self.assertTrue(
            on_demand_tunnel.is_authorized_request(raw, "todo@example.com", "one-time-token")
        )

    def test_rejects_wrong_sender(self):
        raw = self.make_request(sender="other@example.com")
        self.assertFalse(
            on_demand_tunnel.is_authorized_request(raw, "todo@example.com", "one-time-token")
        )

    def test_rejects_wrong_subject_or_token(self):
        wrong_subject = self.make_request(subject="Hello", token="one-time-token")
        wrong_token = self.make_request(token="not-the-token")
        self.assertFalse(
            on_demand_tunnel.is_authorized_request(
                wrong_subject, "todo@example.com", "one-time-token"
            )
        )
        self.assertFalse(
            on_demand_tunnel.is_authorized_request(
                wrong_token, "todo@example.com", "one-time-token"
            )
        )

    def test_mailto_button_contains_address_subject_and_request_token(self):
        link = on_demand_tunnel.request_mailto("todo@example.com", "secret-token")
        parsed = urlsplit(link)
        query = parse_qs(parsed.query)
        self.assertEqual(parsed.scheme, "mailto")
        self.assertEqual(parsed.path, "todo@example.com")
        self.assertEqual(query["subject"], [on_demand_tunnel.REQUEST_SUBJECT])
        self.assertIn("TUNNEL_REQUEST_TOKEN=secret-token", query["body"][0])

    def test_uid_values_ignores_empty_and_non_numeric_items(self):
        self.assertEqual(on_demand_tunnel._uid_values([b"1 20 nope 305"]), [1, 20, 305])

    def test_poll_mailbox_processes_only_new_authorized_message(self):
        request = self.make_request()
        irrelevant = self.make_request(subject="A different subject")

        class FakeMailbox:
            fetch_items = []

            def login(self, _address, _password):
                return "OK", [b"Logged in"]

            def select(self, _folder):
                return "OK", [b"2"]

            def uid(self, command, *args):
                if command == "SEARCH":
                    return "OK", [b"6 7"]
                if command == "FETCH":
                    self.fetch_items.append(args)
                    if args[0] == "6":
                        return "OK", [(b"6 (BODY[])", request)]
                    if args[0] == "7":
                        return "OK", [(b"7 (BODY[])", irrelevant)]
                raise AssertionError((command, args))

            def logout(self):
                return "BYE", [b"Logged out"]

        config = {
            "EMAIL_ADDRESS": "todo@example.com",
            "EMAIL_PASSWORD": "not-a-real-password",
            "REQUESTER_EMAIL": "todo@example.com",
        }
        with mock.patch.object(on_demand_tunnel.imaplib, "IMAP4_SSL", return_value=FakeMailbox()):
            high_water, requests = on_demand_tunnel.poll_mailbox(
                config, last_uid=5, request_token="one-time-token"
            )
        self.assertEqual(high_water, 7)
        self.assertEqual(requests, [6])
        self.assertTrue(all(args[1] == "(BODY.PEEK[])" for args in FakeMailbox.fetch_items))

    def test_status_email_targets_watcher_mailbox_and_authorizes_configured_requester(self):
        captured = {}

        class FakeSMTP:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def login(self, *_args):
                return None

            def send_message(self, message, to_addrs=None):
                captured["message"] = message
                captured["to_addrs"] = to_addrs

        config = {
            "EMAIL_ADDRESS": "todo@example.com",
            "EMAIL_PASSWORD": "not-a-real-password",
            "REQUESTER_EMAIL": "phone@example.net",
        }
        with mock.patch.object(on_demand_tunnel.smtplib, "SMTP_SSL", return_value=FakeSMTP()):
            self.assertTrue(
                on_demand_tunnel.send_notice(
                    config, "one-time-token", "192.0.2.9", "Watcher online."
                )
            )

        message = captured["message"]
        plain_body = message.get_payload()[0].get_payload(decode=True).decode("utf-8")
        self.assertEqual(message["To"], "todo@example.com")
        self.assertEqual(message["Cc"], "phone@example.net")
        self.assertEqual(captured["to_addrs"], ["todo@example.com", "phone@example.net"])
        self.assertIn("mailto:todo@example.com?", plain_body)
        self.assertNotIn("mailto:phone@example.net?", plain_body)
        authorized_request = self.make_request(sender="phone@example.net")
        self.assertTrue(
            on_demand_tunnel.is_authorized_request(
                authorized_request, "phone@example.net", "one-time-token"
            )
        )

    def test_controller_starts_with_no_tunnel_active(self):
        controller = on_demand_tunnel.OnDemandController(
            {"EMAIL_ADDRESS": "todo@example.com", "EMAIL_PASSWORD": "not-a-real-password"}
        )
        self.assertFalse(controller.session.snapshot()[0])

    def test_controller_sends_url_and_rotates_request_token_after_acceptance(self):
        config = {
            "EMAIL_ADDRESS": "todo@example.com",
            "EMAIL_PASSWORD": "not-a-real-password",
            "REQUESTER_EMAIL": "todo@example.com",
        }
        controller = on_demand_tunnel.OnDemandController(config)
        old_token = controller._current_token()
        notices = []
        start_session = mock.Mock(return_value=True)
        with mock.patch.object(controller, "_notify", side_effect=lambda *args: notices.append(args) or True):
            controller.session.snapshot = lambda: (False, "", None)
            controller.session.start = start_session
            controller._handle_request()
            controller.session.snapshot = lambda: (True, "https://example-tunnel.invalid", 900)
            controller._handle_request()
        start_session.assert_called_once_with()
        self.assertNotEqual(controller._current_token(), old_token)
        self.assertTrue(any("https://example-tunnel.invalid" in str(notice) for notice in notices))


class TunnelSessionTests(unittest.TestCase):
    def test_session_retries_url_email_after_a_failed_send(self):
        attempts = []

        class FakeProcess:
            def __init__(self, _command, cwd, env):
                self.return_code = None
                Path(env["URL_FILE"]).write_text("https://example-tunnel.invalid\n", encoding="utf-8")

            def poll(self):
                return self.return_code

            def terminate(self):
                self.return_code = 0

            def wait(self, timeout=None):
                return self.return_code

            def kill(self):
                self.return_code = -9

        def notify(*args):
            attempts.append(args)
            return len(attempts) > 1

        session = on_demand_tunnel.TunnelSession(
            app_dir=Path(on_demand_tunnel.__file__).resolve().parent,
            notify=notify,
            duration_seconds=1.5,
            setup_timeout_seconds=1,
            stop_event=threading.Event(),
        )
        with mock.patch.object(on_demand_tunnel.subprocess, "Popen", FakeProcess), mock.patch.object(
            on_demand_tunnel, "MAIL_POLL_SECONDS", 0.01
        ):
            self.assertTrue(session.start())
            session.join(timeout=4)

        ready_notices = [notice for notice in attempts if "ready" in notice[0]]
        self.assertGreaterEqual(len(ready_notices), 2)
        self.assertFalse(session.snapshot()[0])

    def test_session_emails_url_and_stops_after_configured_short_limit(self):
        notices = []
        stop_event = threading.Event()

        processes = []

        class FakeProcess:
            def __init__(self, _command, cwd, env):
                self.return_code = None
                self.terminated = False
                processes.append(self)
                Path(env["URL_FILE"]).write_text("https://example-tunnel.invalid\n", encoding="utf-8")

            def poll(self):
                return self.return_code

            def terminate(self):
                self.terminated = True
                self.return_code = 0

            def wait(self, timeout=None):
                return self.return_code

            def kill(self):
                self.return_code = -9

        session = on_demand_tunnel.TunnelSession(
            app_dir=Path(on_demand_tunnel.__file__).resolve().parent,
            notify=lambda *args: notices.append(args) or True,
            duration_seconds=0.05,
            setup_timeout_seconds=1,
            stop_event=stop_event,
        )
        with mock.patch.object(on_demand_tunnel.subprocess, "Popen", FakeProcess):
            self.assertTrue(session.start())
            session.join(timeout=3)

        self.assertTrue(any("https://example-tunnel.invalid" in str(notice) for notice in notices))
        self.assertTrue(any("has closed" in notice[0] for notice in notices))
        self.assertTrue(processes[0].terminated)
        self.assertFalse(session.snapshot()[0])


if __name__ == "__main__":
    unittest.main()
