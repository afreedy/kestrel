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
                        expected = {"approve": "approved", "interrupt": "interrupted", "error": "client_error",
                                    "invalid": "invalid_response"}.get(case, case)
                        self.assertEqual(server.client_approval.last_result, expected)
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
        self.assertEqual(client.last_result, "timeout")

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


class PromptFree(unittest.TestCase):
    def setUp(self):
        from kestrel.consent import configured_without_prompts
        self.worker = Mock()
        self.worker.request.return_value = {"executed": True, "frame": "new"}
        self.server = MCPServer(self.worker, confirm=configured_without_prompts)
        self.server.last_session_id, self.server.last_frame_id = "session", "screen"
        self.server.interrupts.create_marker("1")
        self.addCleanup(self.server.interrupts.finish_marker, "1")

    def invoke(self, **args):
        result = self.server.handle_call({"arguments": args, "_batch_id": 1})
        return json.loads(result["content"][0]["text"])

    def test_prompt_free_still_checks_frame(self):
        args = dict(op="tap", label="Add", strict=True, x=350, y=700, frame="screen", guard="Clock")
        self.assertEqual(self.invoke(op="help")["approval_route"], "none")
        self.assertTrue(self.invoke(**args)["executed"])
        self.assertTrue(self.worker.request.call_args.args[0]["_engine_approved"])
        self.assertEqual(self.invoke(**args)["error"], "fresh_observation_required")
        self.worker.request.assert_called_once()

    def test_clipboard_and_sensitive_input(self):
        # Single-line ASCII stays on HID; non-ASCII gets prompt-free clipboard consent.
        self.assertTrue(self.invoke(op="type", label="City", text="Oslo")["executed"])
        self.assertFalse(self.worker.request.call_args.args[0].get("clipboard", False))
        self.assertTrue(self.invoke(op="type", label="City", text="東京")["executed"])
        self.assertTrue(self.worker.request.call_args.args[0]["clipboard"])
        self.assertEqual(self.invoke(op="type", label="Password", text="example")["error"], "handoff_required")
        self.assertEqual(self.worker.request.call_count, 2)

    def test_mode_is_local_only(self):
        server = MCPServer(self.worker, client_approval=True)
        server.handle_rpc({"method": "initialize", "params": {"approvals": "none", "capabilities": {}}})
        self.assertEqual(server.approval_route(), "mac")
        server.client_approval.negotiate({"capabilities": {"elicitation": {"form": {}}}})
        self.assertEqual(server.approval_route(), "client")


class FullAccessCLI(unittest.TestCase):
    def test_launch_and_setup(self):
        from kestrel.cli import build_parser
        import contextlib
        import io
        parser = build_parser()
        for command in ("setup", "mcp"):
            for flag in (["--full-access"], ["--approvals", "none"]):
                self.assertEqual(parser.parse_args([command, *flag]).approvals, "none")
            for mode in ("mac", "client", "none"):
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    parser.parse_args([command, "--approvals", mode, "--full-access"])
        with patch("kestrel.cli.mcp_main") as launch:
            for flags, expected in (([], "none"), (["--full-access"], "none"), (["--approvals", "client"], "client")):
                args = parser.parse_args(["mcp", *flags])
                args.func(args)
                launch.assert_called_with(approvals=expected)
