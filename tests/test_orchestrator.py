from __future__ import annotations

import socket
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchestrator import DareplaneClient, SessionOrchestrator


class DareplaneClientTests(unittest.TestCase):
    def test_commands_are_semicolon_delimited(self):
        server, client_socket = socket.socketpair()
        client = DareplaneClient("test", "127.0.0.1", 0)
        client.socket = client_socket
        try:
            client.send("LOAD MODEL")
            self.assertEqual(server.recv(128), b"LOAD MODEL;")
        finally:
            client.close()
            server.close()


class ConfigurationTests(unittest.TestCase):
    def test_shipped_configuration_is_valid_for_dry_run(self):
        root = Path(__file__).resolve().parents[1]
        session = SessionOrchestrator(
            root / "configs" / "session.toml", dry_run=True, skip_fit=False
        )
        session.validate()
        self.assertEqual(session.path("unity_exe").suffix.lower(), ".exe")
        self.assertEqual(session.cfg["streams"]["eeg"], "obci_eeg1")

    def test_runtime_config_redirects_model_outputs(self):
        root = Path(__file__).resolve().parents[1]
        session = SessionOrchestrator(
            root / "configs" / "session.toml", dry_run=True, skip_fit=False
        )
        session._prepare_runtime_decoder_config()
        runtime_cfg = session.runtime_decoder_config.read_text(encoding="utf-8")
        self.assertIn("cvep-orchestrator", runtime_cfg)
        self.assertIn("runtime", runtime_cfg)

    def test_eeg_timestamps_must_advance(self):
        self.assertFalse(SessionOrchestrator._timestamps_are_advancing([]))
        self.assertFalse(SessionOrchestrator._timestamps_are_advancing([1.0] * 20))
        self.assertTrue(
            SessionOrchestrator._timestamps_are_advancing(
                [1.0 + index / 250.0 for index in range(30)]
            )
        )


if __name__ == "__main__":
    unittest.main()
