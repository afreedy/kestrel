import argparse
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from kestrel.setup import configure, setup, observe_once, check_host


class Setup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.enterContext(patch.dict(os.environ, HOME=tmp.name, CODEX_HOME=tmp.name))
        self.enterContext(patch("sys.stdout", new=io.StringIO()))
        self.args = argparse.Namespace(client="cursor", approvals="mac", dry_run=False)
        self.path = self.home / ".cursor/mcp.json"
        self.cmd = ["/a path/kestrel", "mcp", "--approvals", "mac"]

    def test_dry_run(self):
        self.args.dry_run = True
        with patch("kestrel.setup.check_host") as check, patch("builtins.input") as ask:
            self.assertEqual(setup(self.args), 0)
            check.assert_not_called()
            ask.assert_not_called()
            self.assertFalse(self.path.exists())

    def test_setup_from_pairing_to_config(self):
        with patch("kestrel.setup.read_device_record", return_value=None), patch("kestrel.setup.yes", return_value=True), \
                patch("kestrel.setup.pair_device", return_value=Mock(ok=True)) as pair, \
                patch("kestrel.setup.check_host", return_value=True), patch("kestrel.setup.observe_once") as capture:
            self.assertEqual(setup(self.args), 0)
            pair.assert_awaited_once()
            capture.assert_called_once()
            entry = json.loads(self.path.read_text())["mcpServers"]["kestrel"]
            self.assertEqual(entry["args"][-3:], ["mcp", "--approvals", "mac"])

    def test_observation_requires_image_and_shutdown(self):
        for success in (True, False):
            with patch("kestrel.mcp_server.MCPServer") as cls:
                server = cls.return_value
                server.handle_call.return_value = {"isError": False, "content": [
                    {"type": "image" if success else "text", "data": "a"}]}
                if success:
                    observe_once()
                else:
                    with self.assertRaises(ValueError):
                        observe_once()
                server.worker.shutdown.assert_called_once()

    def test_missing_usb_blocks_setup(self):
        report = {"ok": True, "checks": [{"name": "usb_device", "status": "warn", "summary": "missing"}]}
        with patch("kestrel.setup.run_doctor", return_value=report):
            self.assertFalse(check_host(False))

    def test_decline_preserves_settings(self):
        with patch("kestrel.setup.yes", return_value=False), patch("subprocess.run") as run:
            for client in ("claude", "cursor", "codex"):
                self.assertFalse(configure(client, self.cmd))
            run.assert_not_called()
            self.assertFalse(self.path.exists())

    def test_cursor_preserves_other_servers_and_refuses_conflict(self):
        self.path.parent.mkdir()
        self.path.write_text('{"mcpServers":{"other":{}},"keep":true}')
        with patch("kestrel.setup.yes", return_value=True):
            self.assertTrue(configure("cursor", self.cmd))
            data = json.loads(self.path.read_text())
            self.assertTrue(data["keep"])
            self.assertIn("other", data["mcpServers"])
            self.assertTrue(configure("cursor", self.cmd))
            with self.assertRaises(ValueError):
                configure("cursor", ["different"])
            self.assertEqual(data, json.loads(self.path.read_text()))

    def test_codex_existing_entry_preserved(self):
        (self.home / "config.toml").write_text('[mcp_servers.kestrel]\ncommand="existing"\n')
        with patch("kestrel.setup.yes", return_value=True), patch("shutil.which", return_value="codex"), \
                patch("subprocess.run") as run, self.assertRaises(ValueError):
            configure("codex", self.cmd)
        run.assert_not_called()
