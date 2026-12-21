import json
import unittest
from unittest.mock import Mock

from kestrel.consent import configured_without_prompts, confirm_on_mac
from kestrel.mcp_server import MCPServer


class Guidance(unittest.TestCase):
    def test_every_route_gets_the_same_navigation_advice(self):
        for confirm, client, caps, route, phrase in [
            (confirm_on_mac, False, {}, "mac", "on the Mac"),
            (None, True, {}, "mac", "on the Mac"),
            (None, True, {"elicitation": {"form": {}}}, "client", "client collects"),
            (configured_without_prompts, False, {}, "none", "prompts are off"),
        ]:
            with self.subTest(route=route):
                worker = Mock()
                server = MCPServer(worker, confirm=confirm, client_approval=client)
                init = server.handle_rpc({"method": "initialize", "id": 1, "params": {"capabilities": caps}})
                short = init["result"]["instructions"]
                tool = server.tools_list()[0]
                data = json.loads(server.handle_call({"arguments": {"op": "help"}})["content"][0]["text"])
                self.assertEqual(data["approval_route"], route)
                self.assertEqual(data["guide"], tool["description"])
                self.assertTrue(data["guide"].startswith(short))
                for term in ("op=batch", "type(label,text)", "close=true", phrase):
                    self.assertIn(term, short)
                self.assertIn("checkpoint", data["guide"])
                self.assertIn("check_playback", data["examples"])
                worker.request.assert_not_called()

    def test_wifi_failure_includes_finder_steps(self):
        worker = Mock()
        worker.request.return_value = {"error": "wifi_unavailable", "executed": False}
        server = MCPServer(worker)
        result = server.handle_call({"arguments": {"op": "observe"}})
        data = json.loads(result["content"][0]["text"])
        self.assertTrue(data["owner_action_required"])
        for term in ("Finder", "Show this iPhone when on Wi-Fi", "Apply", "unplug USB", "transport=wifi"):
            self.assertIn(term, data["recovery"])
