import os
import tempfile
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
