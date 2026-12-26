import smtplib
import threading
import time
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import on_demand_tunnel


class StepEvent:
    """Stop after the scripted loop iterations, without a real timer or network."""

    def __init__(self, actions):
        self.actions = list(actions)
        self.index = 0
        self.stopped = False

    def is_set(self):
        return self.stopped

    def wait(self, _timeout):
        if self.index >= len(self.actions):
            self.stopped = True
            return True
        action = self.actions[self.index]
        self.index += 1
        if action:
            action()
        if self.index == len(self.actions):
            self.stopped = True
        return self.stopped


class ControlledProcess:
    def __init__(self, _command, cwd, env):
        self.env = env
        self.url_file = Path(env["URL_FILE"])
        self.return_code = None
        self.terminated = False

    def poll(self):
        return self.return_code

    def terminate(self):
        self.terminated = True
        self.return_code = 0

    def wait(self, timeout=None):
        return self.return_code

    def kill(self):
        self.return_code = -9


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

    def test_controller_retries_restoration_without_duplicate_after_success(self):
        controller = on_demand_tunnel.OnDemandController({})
        stop = StepEvent([lambda: None] * 5)
        notices = []

        def notify(reason):
            notices.append(reason)
            return len(notices) != 2

        with mock.patch.object(on_demand_tunnel, "STOP_EVENT", stop), mock.patch.object(
            on_demand_tunnel, "poll_mailbox", side_effect=[
                (10, []), OSError("private-account-data"), (11, []), (11, []), (11, [])
            ]
        ), mock.patch.object(on_demand_tunnel.tunnel_manager, "get_local_ip", return_value="192.0.2.9"), mock.patch.object(
            controller, "_notify", side_effect=notify
        ), mock.patch.object(on_demand_tunnel.tunnel_manager, "log") as log:
            controller.run()
        self.assertEqual(notices, [on_demand_tunnel.INITIAL_NOTICE, on_demand_tunnel.RESTORED_NOTICE, on_demand_tunnel.RESTORED_NOTICE])
        log_text = " ".join(call.args[0] for call in log.call_args_list)
        self.assertIn("Mailbox connection lost", log_text)
        self.assertIn("Mailbox connection restored", log_text)
        self.assertNotIn("private-account-data", log_text)

    def test_first_success_after_startup_failure_is_reported_as_restored(self):
        controller = on_demand_tunnel.OnDemandController({})
        stop = StepEvent([lambda: None] * 3)
        with mock.patch.object(on_demand_tunnel, "STOP_EVENT", stop), mock.patch.object(
            on_demand_tunnel, "poll_mailbox", side_effect=[OSError("offline"), (0, []), (0, [])]
        ) as poll, mock.patch.object(on_demand_tunnel.tunnel_manager, "get_local_ip", return_value="192.0.2.9"), mock.patch.object(
            controller, "_notify", return_value=True
        ) as notify, mock.patch.object(on_demand_tunnel.tunnel_manager, "log"):
            controller.run()
        notify.assert_called_once_with(on_demand_tunnel.RESTORED_NOTICE)
        self.assertEqual([call.args[1] for call in poll.call_args_list], [None, None, 0])

    def test_ip_change_during_restoration_is_included_and_retried(self):
        controller = on_demand_tunnel.OnDemandController({})
        stop = StepEvent([lambda: None] * 5)
        notices = []

        def notify(reason):
            notices.append(reason)
            return len(notices) != 2

        with mock.patch.object(on_demand_tunnel, "STOP_EVENT", stop), mock.patch.object(
            on_demand_tunnel, "poll_mailbox", side_effect=[(10, []), OSError("offline"), (11, []), (11, []), (11, [])]
        ), mock.patch.object(on_demand_tunnel.tunnel_manager, "get_local_ip", side_effect=[
            "192.0.2.9", "192.0.2.10", "192.0.2.10", "192.0.2.10"
        ]), mock.patch.object(controller, "_notify", side_effect=notify), mock.patch.object(
            on_demand_tunnel.tunnel_manager, "log"
        ):
            controller.run()
        combined = "{} {}".format(on_demand_tunnel.RESTORED_NOTICE, on_demand_tunnel.LAN_CHANGED_NOTICE)
        self.assertEqual(notices, [on_demand_tunnel.INITIAL_NOTICE, combined, combined])
        self.assertEqual(controller.last_notified_ip, "192.0.2.10")

    def test_active_request_does_not_advertise_a_stale_url(self):
        controller = on_demand_tunnel.OnDemandController({})
        with mock.patch.object(controller, "_notify") as notify:
            controller.session.snapshot = lambda: (True, "", 500)
            controller._handle_request()
            controller.session.snapshot = lambda: (True, "", None)
            controller._handle_request()
        self.assertIn("reconnecting", notify.call_args_list[0].args[0])
        self.assertIn("starting", notify.call_args_list[1].args[0])
        self.assertTrue(all(not call.args[1] for call in notify.call_args_list))

    def test_restoration_email_subject_identifies_the_event(self):
        captured = []

        class FakeSMTP:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def login(self, *_args):
                pass

            def send_message(self, message, to_addrs=None):
                captured.append(message)

        config = {"EMAIL_ADDRESS": "todo@example.com", "EMAIL_PASSWORD": "not-a-real-password"}
        with mock.patch.object(on_demand_tunnel.smtplib, "SMTP_SSL", return_value=FakeSMTP()), mock.patch.object(
            on_demand_tunnel.tunnel_manager, "log"
        ):
            self.assertTrue(on_demand_tunnel.send_notice(config, "token", "192.0.2.9", on_demand_tunnel.RESTORED_NOTICE))
            self.assertTrue(on_demand_tunnel.send_notice(config, "token", "192.0.2.9", on_demand_tunnel.TUNNEL_RESTORED_NOTICE, "https://abc123.lhr.life", 900))
        self.assertEqual(captured[0]["Subject"], "Smart To-Do connection restored")
        self.assertEqual(captured[1]["Subject"], "Smart To-Do temporary tunnel connection restored")
        self.assertIn("https://abc123.lhr.life", captured[1].get_payload()[0].get_payload(decode=True).decode())

    def test_on_demand_smtp_failure_logs_safe_details(self):
        config = {"EMAIL_ADDRESS": "todo@example.com", "EMAIL_PASSWORD": "not-a-real-password"}
        with mock.patch.object(on_demand_tunnel.smtplib, "SMTP_SSL", side_effect=smtplib.SMTPAuthenticationError(535, b"private-account-data")), mock.patch.object(
            on_demand_tunnel.tunnel_manager, "log"
        ) as log:
            self.assertFalse(on_demand_tunnel.send_notice(config, "token", "192.0.2.9", on_demand_tunnel.RESTORED_NOTICE))
        log_text = " ".join(call.args[0] for call in log.call_args_list)
        self.assertIn("SMTPAuthenticationError, SMTP 535", log_text)
        self.assertIn(on_demand_tunnel.RESTORED_NOTICE, log_text)
        self.assertNotIn("private-account-data", log_text)
        self.assertNotIn(config["EMAIL_ADDRESS"], log_text)

    def test_placeholder_config_does_not_attempt_smtp(self):
        config = {"EMAIL_ADDRESS": "your-address@example.com", "EMAIL_PASSWORD": "replace-with-a-google-app-password"}
        with mock.patch.object(on_demand_tunnel.smtplib, "SMTP_SSL") as smtp, mock.patch.object(
            on_demand_tunnel.tunnel_manager, "log"
        ):
            self.assertFalse(on_demand_tunnel.send_notice(config, "token", "192.0.2.9", on_demand_tunnel.INITIAL_NOTICE))
        smtp.assert_not_called()


class TunnelSessionTests(unittest.TestCase):
    def test_same_url_reconnect_notifies_again_without_resetting_expiry(self):
        url = "https://abc123.lhr.life"
        processes = []
        notices = []
        expiries = []
        snapshots = []

        def popen(command, cwd, env):
            process = ControlledProcess(command, cwd, env)
            process.url_file.write_text(url + "\n", encoding="utf-8")
            processes.append(process)
            return process

        def after_initial():
            expiries.append(session.expires_at)
            snapshots.append(session.snapshot())

        def clear_after_healthy_poll():
            processes[0].url_file.write_text("", encoding="utf-8")

        def after_loss():
            snapshots.append(session.snapshot())
            processes[0].url_file.write_text(url + "\n", encoding="utf-8")

        def after_restore():
            expiries.append(session.expires_at)
            snapshots.append(session.snapshot())

        stop = StepEvent([after_initial, clear_after_healthy_poll, after_loss, after_restore])
        session = on_demand_tunnel.TunnelSession(
            Path(on_demand_tunnel.__file__).resolve().parent,
            lambda *args: notices.append(args) or True,
            duration_seconds=60,
            setup_timeout_seconds=1,
            stop_event=stop,
        )
        session.active = True
        with mock.patch.object(on_demand_tunnel.subprocess, "Popen", side_effect=popen), mock.patch.object(
            on_demand_tunnel.tunnel_manager, "log"
        ) as log:
            session._run()

        self.assertEqual([notice[0] for notice in notices], [
            on_demand_tunnel.TUNNEL_READY_NOTICE, on_demand_tunnel.TUNNEL_RESTORED_NOTICE
        ])
        self.assertEqual([notice[1] for notice in notices], [url, url])
        self.assertEqual([snapshot[1] for snapshot in snapshots], [url, "", url])
        self.assertEqual(expiries[0], expiries[1])
        self.assertEqual(processes[0].env["TUNNEL_EMAIL_ENABLED"], "0")
        self.assertEqual(processes[0].env["LOG_FILE"], str(on_demand_tunnel.tunnel_manager.LOG_FILE))
        self.assertTrue(processes[0].terminated)
        log_text = " ".join(call.args[0] for call in log.call_args_list)
        self.assertIn("connection lost", log_text)
        self.assertIn("connection restored", log_text)
        self.assertIn("same URL", log_text)

    def test_reconnect_email_retries_same_reason_and_never_sends_stale_url(self):
        url = "https://abc123.lhr.life"
        processes = []
        notices = []

        def popen(command, cwd, env):
            process = ControlledProcess(command, cwd, env)
            process.url_file.write_text(url + "\n", encoding="utf-8")
            processes.append(process)
            return process

        def notify(reason, current_url, remaining):
            notices.append((reason, current_url, remaining))
            return reason == on_demand_tunnel.TUNNEL_RESTORED_NOTICE and len(notices) >= 3

        def clear_url():
            processes[0].url_file.write_text("", encoding="utf-8")
            time.sleep(0.1)

        def restore_url():
            self.assertEqual(session.snapshot()[1], "")
            processes[0].url_file.write_text(url + "\n", encoding="utf-8")

        def wait_for_retry():
            time.sleep(0.1)

        stop = StepEvent([clear_url, lambda: None, restore_url, wait_for_retry, lambda: None])
        session = on_demand_tunnel.TunnelSession(
            Path(on_demand_tunnel.__file__).resolve().parent,
            notify,
            duration_seconds=60,
            setup_timeout_seconds=1,
            stop_event=stop,
        )
        session.active = True
        with mock.patch.object(on_demand_tunnel.subprocess, "Popen", side_effect=popen), mock.patch.object(
            on_demand_tunnel, "MAIL_POLL_SECONDS", 0.05
        ), mock.patch.object(on_demand_tunnel.tunnel_manager, "log"):
            session._run()

        self.assertEqual([notice[0] for notice in notices], [
            on_demand_tunnel.TUNNEL_READY_NOTICE,
            on_demand_tunnel.TUNNEL_RESTORED_NOTICE,
            on_demand_tunnel.TUNNEL_RESTORED_NOTICE,
        ])
        self.assertEqual([notice[1] for notice in notices], [url, url, url])

    def test_changed_url_notifies_without_a_disconnect(self):
        first = "https://first.lhr.life"
        second = "https://second.lhr.life"
        processes = []
        notices = []

        def popen(command, cwd, env):
            process = ControlledProcess(command, cwd, env)
            process.url_file.write_text(first + "\n", encoding="utf-8")
            processes.append(process)
            return process

        def change_url():
            processes[0].url_file.write_text(second + "\n", encoding="utf-8")

        stop = StepEvent([change_url, lambda: None])
        session = on_demand_tunnel.TunnelSession(
            Path(on_demand_tunnel.__file__).resolve().parent,
            lambda *args: notices.append(args) or True,
            duration_seconds=60,
            setup_timeout_seconds=1,
            stop_event=stop,
        )
        session.active = True
        with mock.patch.object(on_demand_tunnel.subprocess, "Popen", side_effect=popen), mock.patch.object(
            on_demand_tunnel.tunnel_manager, "log"
        ):
            session._run()
        self.assertEqual([notice[0] for notice in notices], [
            on_demand_tunnel.TUNNEL_READY_NOTICE, on_demand_tunnel.TUNNEL_URL_CHANGED_NOTICE
        ])
        self.assertEqual([notice[1] for notice in notices], [first, second])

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
