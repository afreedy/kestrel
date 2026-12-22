import json
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

from kestrel.bridge import GuardMiss
from kestrel.keyboard_hid import type_reports
from kestrel.mcp_server import MCPServer
from kestrel.session import check_typing_target


class ClipboardConsent(unittest.TestCase):
    def setUp(self):
        self.confirm = Mock(return_value=True)
        self.worker = Mock()
        self.worker.request.return_value = {"steps": [], "frame": "f"}
        self.server = MCPServer(self.worker, confirm=self.confirm)
        self.server.interrupts.create_marker("1")
        self.addCleanup(self.server.interrupts.finish_marker, "1")

    def invoke(self, *steps):
        args = dict(op="batch", steps=list(steps)) if len(steps) > 1 else steps[0]
        result = self.server.handle_call({"_batch_id": 1, "arguments": args})
        return json.loads(result["content"][0]["text"])

    def test_one_consent_for_mixed_batch(self):
        result = self.invoke(dict(op="type", label="Search", text="mount batur"),
                             dict(op="type", label="City", text="東京"),
                             dict(op="type", label="Quantity", text="12"))
        self.assertNotIn("error", result)
        self.confirm.assert_called_once()
        # Single-line ASCII stays on HID (never triggers iOS clipboard paste popup); only non-ASCII requests consent.
        self.assertNotIn("mount batur", self.confirm.call_args.args[0].content)
        self.assertIn("東京", self.confirm.call_args.args[0].content)
        steps = self.worker.request.call_args.args[0]["steps"]
        self.assertEqual([s.get("clipboard", False) for s in steps], [False, True, False])

    def test_denial_blocks_entire_batch_even_with_flag(self):
        self.confirm.return_value = False
        result = self.invoke(dict(op="launch", app="Pinterest"),
                             dict(op="type", label="Search", text="mount batur", clipboard=True))
        self.assertEqual(result["error"], "approval_denied")
        self.worker.request.assert_not_called()

    def test_opt_out(self):
        self.invoke(dict(op="type", label="Search", text="mount batur", clipboard=False))
        self.confirm.assert_not_called()
        self.assertFalse(self.worker.request.call_args.args[0].get("clipboard"))

    def test_no_host_no_unicode_paste(self):
        self.server.confirm = None
        result = self.invoke(dict(op="type", label="Search", text="東京"))
        self.assertEqual(result["error"], "clipboard_permission_required")
        self.worker.request.assert_not_called()

    def test_sensitive_field(self):
        for label in ("Password", "One-time code", "OTP", "PIN", "Card number"):
            self.assertEqual(self.invoke(dict(op="type", label=label, text="1234"))["error"],
                             "handoff_required")
        self.worker.request.assert_not_called()
        self.confirm.assert_not_called()

    def test_live_sensitive_label(self):
        with patch("kestrel.session.workflow.visible_state", return_value=[]):
            with self.assertRaisesRegex(GuardMiss, "handoff_required"):
                check_typing_target(Mock(lines=[Mock(text="Password", box=(40, 50, 150, 90))]), (60, 70))


class Pacing(unittest.IsolatedAsyncioTestCase):
    async def test_interval_between_complete_keys(self):
        hid = AsyncMock()
        with patch("kestrel.keyboard_hid.asyncio.sleep", new=AsyncMock()) as sleep:
            await type_reports(hid, 1, [(4,), (5,)], interval=0.025)
        sleep.assert_awaited_once_with(0.025)
        self.assertEqual(hid.send_keyboard.await_args_list,
                         [call(1, (4,)), call(1, ()), call(1, (5,)), call(1, ())])
