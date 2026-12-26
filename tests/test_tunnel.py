import io
import os
import smtplib
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import tunnel


class TunnelHelpersTests(unittest.TestCase):
    def test_extracts_localhost_run_url_from_tunneled_line(self):
        line = "abc123.lhr.life tunneled with tls termination, https://abc123.lhr.life"
        self.assertEqual(tunnel.extract_tunnel_url(line), "https://abc123.lhr.life")

    def test_extracts_multi_label_generated_host(self):
        line = "abc123.app.lhr.life tunneled with tls termination, https://abc123.app.lhr.life"
        self.assertEqual(tunnel.extract_tunnel_url(line), "https://abc123.app.lhr.life")

    def test_ignores_unrelated_banner_url(self):
        line = "See https://admin.localhost.run for help"
        self.assertIsNone(tunnel.extract_tunnel_url(line))

    def test_log_redacts_bare_generated_hostnames(self):
        line = "abc123.app.lhr.life tunneled with tls termination"
        self.assertNotIn("abc123", tunnel._redact_urls(line))

    def test_detects_explicit_relay_removal_message(self):
        self.assertTrue(tunnel.relay_reports_tunnel_removed("tunnel abc.app.lhr.life removed"))
        self.assertFalse(tunnel.relay_reports_tunnel_removed("tunnel abc.app.lhr.life tunneled"))

    def test_rejects_bare_localhost_run_even_on_a_tunneled_line(self):
        line = "localhost.run tunneled with tls termination, https://localhost.run"
        self.assertIsNone(tunnel.extract_tunnel_url(line))

    def test_requires_tunnel_status_line(self):
        line = "Tunnel URL: https://abc123.lhr.life"
        self.assertIsNone(tunnel.extract_tunnel_url(line))

    def test_saves_current_url_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "current_url.txt"
            tunnel.save_current_url("https://abc123.lhr.life", path)
            self.assertEqual(path.read_text(encoding="utf-8"), "https://abc123.lhr.life\n")
            self.assertEqual(sorted(item.name for item in Path(directory).iterdir()), ["current_url.txt"])

    def test_clears_current_url_without_leaving_a_stale_link(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "current_url.txt"
            tunnel.save_current_url("https://abc123.lhr.life", path)
            tunnel.clear_current_url(path)
            self.assertEqual(path.read_text(encoding="utf-8"), "")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(sorted(item.name for item in Path(directory).iterdir()), ["current_url.txt"])

    def test_reconnect_sends_again_for_same_url_but_duplicate_publication_does_not(self):
        url = "https://abc123.lhr.life"
        with tempfile.TemporaryDirectory() as directory:
            url_file = Path(directory) / "current_url.txt"
            state_file = Path(directory) / "tunnel_state.json"
            with mock.patch.object(tunnel, "URL_FILE", url_file), mock.patch.object(
                tunnel, "STATE_FILE", state_file
            ), mock.patch.object(tunnel, "EMAIL_ENABLED", True), mock.patch.object(
                tunnel, "get_local_ip", return_value="192.0.2.9"
            ), mock.patch.object(tunnel, "_send_email", return_value=True) as send, mock.patch.object(
                tunnel, "log"
            ) as log:
                tunnel._publish_url(url)
                tunnel._publish_url(url)
                tunnel._publish_url(url, reconnected=True)
                tunnel._publish_url(url, reconnected=True)
                tunnel.clear_current_url()
                tunnel._publish_url(url)
            self.assertEqual(send.call_args_list, [
                mock.call(url, "192.0.2.9", reconnected=False),
                mock.call(url, "192.0.2.9", reconnected=True),
                mock.call(url, "192.0.2.9", reconnected=True),
                mock.call(url, "192.0.2.9", reconnected=True),
            ])
            self.assertTrue(any("re-established" in call.args[0] for call in log.call_args_list))
            self.assertEqual(url_file.read_text(encoding="utf-8").strip(), url)

    def test_supervisor_keeps_reconnect_state_after_a_failed_retry(self):
        class StopAfterRetries:
            def __init__(self):
                self.stopped = False
                self.waits = 0

            def is_set(self):
                return self.stopped

            def wait(self, _seconds):
                self.waits += 1
                if self.waits == 3:
                    self.stopped = True
                return self.stopped

        stop = StopAfterRetries()
        with mock.patch.object(tunnel, "STOP_EVENT", stop), mock.patch.object(
            tunnel.signal, "signal"
        ), mock.patch.object(tunnel, "wait_for_network", return_value=True), mock.patch.object(
            tunnel, "run_tunnel_session", side_effect=[True, False, True]
        ) as run, mock.patch.object(tunnel, "log"):
            tunnel.main()
        self.assertEqual(run.call_args_list, [
            mock.call(stop, reconnected=False),
            mock.call(stop, reconnected=True),
            mock.call(stop, reconnected=True),
        ])

    def test_child_publication_does_not_send_a_duplicate_email(self):
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(tunnel, "URL_FILE", Path(directory) / "current_url.txt"), mock.patch.object(
                tunnel, "STATE_FILE", Path(directory) / "tunnel_state.json"
            ), mock.patch.object(tunnel, "EMAIL_ENABLED", False), mock.patch.object(
                tunnel, "get_local_ip", return_value="192.0.2.9"
            ), mock.patch.object(tunnel, "_send_email") as send, mock.patch.object(tunnel, "log"):
                tunnel._publish_url("https://abc123.lhr.life", reconnected=True)
            send.assert_not_called()

    def test_relay_removal_invalidates_the_published_url(self):
        url = "https://abc123.lhr.life"

        class FakeProcess:
            stdout = io.StringIO("")

            def poll(self):
                return None

        with tempfile.TemporaryDirectory() as directory:
            url_file = Path(directory) / "current_url.txt"
            outputs = iter([
                ("abc123.lhr.life tunneled with tls termination, {}".format(url), False),
                ("tunnel abc123.lhr.life removed", False),
            ])

            def next_output(_queue, _timeout):
                if url_file.exists():
                    self.assertEqual(url_file.read_text(encoding="utf-8").strip(), url)
                return next(outputs)

            with mock.patch.object(tunnel, "URL_FILE", url_file), mock.patch.object(
                tunnel, "STATE_FILE", Path(directory) / "tunnel_state.json"
            ), mock.patch.object(tunnel, "EMAIL_ENABLED", False), mock.patch.object(
                tunnel, "get_local_ip", return_value="192.0.2.9"
            ), mock.patch.object(tunnel.subprocess, "Popen", return_value=FakeProcess()), mock.patch.object(
                tunnel, "_next_output", side_effect=next_output
            ), mock.patch.object(tunnel, "_terminate_ssh") as terminate, mock.patch.object(tunnel, "log") as log:
                self.assertTrue(tunnel.run_tunnel_session(threading.Event()))
            self.assertEqual(url_file.read_text(encoding="utf-8"), "")
            terminate.assert_called_once()
            self.assertTrue(any("Relay removed" in call.args[0] for call in log.call_args_list))

    def test_reconnect_email_subject_and_body_identify_restoration(self):
        captured = []

        class FakeSMTP:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def login(self, *_args):
                pass

            def send_message(self, message):
                captured.append(message)

        config = {"EMAIL_ADDRESS": "todo@example.com", "EMAIL_PASSWORD": "not-a-real-password"}
        with mock.patch.object(tunnel, "read_email_config", return_value=config), mock.patch.object(
            tunnel.smtplib, "SMTP_SSL", return_value=FakeSMTP()
        ), mock.patch.object(tunnel, "log"):
            self.assertTrue(tunnel._send_email("https://abc123.lhr.life", "192.0.2.9", reconnected=True))
        self.assertEqual(captured[0]["Subject"], "Smart To-Do tunnel connection restored")
        self.assertIn("Tunnel connection re-established.", captured[0].get_payload(decode=True).decode())
        self.assertIn("https://abc123.lhr.life", captured[0].get_payload(decode=True).decode())

    def test_smtp_failure_logs_only_type_and_numeric_code(self):
        stop = mock.Mock()
        stop.wait.return_value = True
        with mock.patch.object(tunnel, "read_email_config", return_value={
            "EMAIL_ADDRESS": "todo@example.com", "EMAIL_PASSWORD": "not-a-real-password"
        }), mock.patch.object(tunnel, "STOP_EVENT", stop), mock.patch.object(
            tunnel.smtplib, "SMTP_SSL", side_effect=smtplib.SMTPAuthenticationError(535, b"private-account-data")
        ), mock.patch.object(tunnel, "log") as log:
            self.assertFalse(tunnel._send_email("https://abc123.lhr.life", "192.0.2.9"))
        log_text = " ".join(call.args[0] for call in log.call_args_list)
        self.assertIn("SMTPAuthenticationError, SMTP 535", log_text)
        self.assertNotIn("private-account-data", log_text)

    def test_email_config_rejects_placeholders_but_accepts_configured_values(self):
        example = tunnel.read_email_config(Path(tunnel.__file__).resolve().parent / "email_config.example.txt")
        self.assertFalse(tunnel.email_config_ready(example))
        self.assertFalse(tunnel.email_config_ready({"EMAIL_ADDRESS": "your_gmail", "EMAIL_PASSWORD": "your_16_char_password"}))
        self.assertFalse(tunnel.email_config_ready({"EMAIL_ADDRESS": "todo@example.com", "EMAIL_PASSWORD": None}))
        self.assertTrue(tunnel.email_config_ready({"EMAIL_ADDRESS": "todo@example.com", "EMAIL_PASSWORD": "not-a-real-password"}))

    def test_ssh_command_keeps_the_expected_reverse_forward_and_short_keepalive(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("SSH_CONFIG_FILE", None)
            command = tunnel._ssh_command()
        self.assertIn("80:127.0.0.1:5000", command)
        self.assertIn("ServerAliveCountMax=3", command)
        self.assertNotIn("ServerAliveCountMax=9999", command)
        # localhost.run reports the assigned URL through the SSH session channel.
        self.assertIn("-T", command)
        self.assertNotIn("-N", command)
        self.assertNotIn("-F", command)

    def test_ssh_command_can_ignore_user_config_for_isolated_pc_diagnostic(self):
        with mock.patch.dict(os.environ, {"SSH_CONFIG_FILE": "/dev/null"}):
            command = tunnel._ssh_command()
        self.assertEqual(command[1:3], ["-F", "/dev/null"])

    def test_reads_email_config_without_shell_evaluation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "email_config.txt"
            path.write_text(
                "# local-only settings\nEMAIL_ADDRESS=todo@example.com\n"
                "EMAIL_PASSWORD=abcd efgh ijkl mnop\n",
                encoding="utf-8",
            )
            config = tunnel.read_email_config(path)
        self.assertEqual(config["EMAIL_ADDRESS"], "todo@example.com")
        self.assertEqual(config["EMAIL_PASSWORD"], "abcdefghijklmnop")


if __name__ == "__main__":
    unittest.main()
