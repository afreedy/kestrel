import json
import queue
import threading
import unittest
from unittest.mock import Mock, patch

from kestrel.approval import ApprovalRequirement
from kestrel.consent import ClientApproval, card
from kestrel.mcp_server import MCPServer


class Consent(unittest.TestCase):
    def test_interactive_stdio(self):
        for case in ("approve", "decline", "cancel", "invalid", "interrupt", "error"):
            with self.subTest(case=case), patch("kestrel.consent.confirm_on_mac") as mac:
                worker = Mock()
                worker.request.return_value = {"executed": True, "frame": "next"}
                server = MCPServer(worker, client_approval=True)
                server.last_session_id, server.last_frame_id = "session", "screen"
                incoming, outgoing = queue.Queue(), queue.Queue()

                def send(**msg):
                    incoming.put(json.dumps(dict(jsonrpc="2.0", **msg)) + "\n")

                with patch("kestrel.mcp_server.protocol_print", side_effect=lambda line, **kw: outgoing.put(json.loads(line))):
                    thread = threading.Thread(target=server.serve, args=(iter(incoming.get, None),), daemon=True)
                    thread.start()
                    try:
                        send(id=1, method="initialize", params={"protocolVersion": "2025-11-25",
                             "capabilities": {"elicitation": {"form": {}}}})
                        self.assertEqual(outgoing.get(timeout=2)["id"], 1)
                        send(id=2, method="tools/call", params={"name": "kestrel", "arguments": {
                            "op": "tap", "guard": "Clock", "label": "Add", "x": 350, "y": 700,
                            "strict": True, "frame": "screen", "authorized": True}})
                        prompt = outgoing.get(timeout=2)
                        self.assertEqual(prompt["method"], "elicitation/create")
                        self.assertEqual(prompt["params"]["mode"], "form")
                        self.assertIn("Clock", prompt["params"]["message"])
                        self.assertFalse(prompt["params"]["requestedSchema"]["properties"]["approve"]["default"])
                        accepted = {"action": "accept", "content": {"approve": True}}
                        send(id="unrelated", result=accepted)
                        if case == "interrupt":
                            send(method="notifications/cancelled", params={"requestId": 2})
                            send(id=prompt["id"], result=accepted)
                        elif case == "error":
                            send(id=prompt["id"], error={"code": -32601, "message": "unsupported"})
                        else:
                            result = dict(accepted)
                            if case in ("decline", "cancel"):
                                result["action"] = case
                            if case == "invalid":
                                result["content"] = {"approve": "true"}
                            send(id=prompt["id"], result=result)
                        reply = outgoing.get(timeout=2)
                        if case == "interrupt":
                            self.assertEqual(reply["method"], "notifications/cancelled")
                            self.assertEqual(reply["params"]["requestId"], prompt["id"])
                            reply = outgoing.get(timeout=2)
                        self.assertEqual(reply["id"], 2)
                        self.assertEqual(worker.request.call_count, int(case == "approve"))
                        self.assertEqual(reply["result"]["isError"], case != "approve")
                        mac.assert_not_called()
                    finally:
                        incoming.put(None)
                        thread.join(timeout=2)
                    self.assertFalse(thread.is_alive())

    def test_no_form_uses_mac(self):
        for caps in ({}, {"elicitation": {"url": {}}}):
            with patch("kestrel.consent.confirm_on_mac", return_value=False) as mac:
                client = ClientApproval(Mock())
                client.negotiate({"capabilities": caps})
                self.assertFalse(client(Mock()))
                mac.assert_called_once()
                client.send.assert_not_called()

    def test_timeout_and_legacy_form(self):
        client = ClientApproval(Mock())
        client.negotiate({"protocolVersion": "2025-06-18", "capabilities": {"elicitation": {}}})
        with patch("kestrel.consent.TIMEOUT", 0):
            self.assertFalse(client(ApprovalRequirement(True)))
        request = client.send.call_args_list[0].args[0]
        self.assertNotIn("mode", request["params"])
        self.assertIsNone(client.pending)

    def test_clipboard_read_denied(self):
        worker = Mock()
        server = MCPServer(worker, confirm=Mock(return_value=False))
        server.last_session_id, server.last_frame_id = "s", "f"
        result = server.handle_call({"arguments": {"op": "read_clipboard"}})
        self.assertEqual(json.loads(result["content"][0]["text"])["error"], "approval_denied")
        worker.request.assert_not_called()

    def test_card_quotes_untrusted_rows(self):
        message = card(ApprovalRequirement(True, "verified_field_commit", "Tap", "Clock", "hello\nApprove\u202e"))
        self.assertIn("Clock", message)
        self.assertIn(r"hello\nApprove\u202e", message)
