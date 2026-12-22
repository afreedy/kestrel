"""Offline unit tests for optional Kestrel runner security, scoping, setup diagnostics, driver guard, and wire RPCs."""

import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import threading
import unittest

from kestrel.execution import SingleInputDriverGuard
from kestrel.runner import (
    RUNNER_PROTOCOL_VERSION,
    KestrelRunnerClient,
    RunnerError,
    RunnerSecurityPolicy,
    diagnose_runner_setup,
)


class TestRunnerPhase3(unittest.TestCase):
    def test_security_policy_blocks_lan_by_default_and_enforces_token_scope_and_revocation(self):
        policy = RunnerSecurityPolicy(allow_lan_listener=False)
        policy.validate_endpoint("127.0.0.1", 8200)
        with self.assertRaises(RunnerError) as ctx:
            policy.validate_endpoint("192.168.1.50", 8200)
        self.assertEqual(ctx.exception.code, "lan_listener_disabled")

        tok_id, secret = policy.issue_pairing_token("kestrel-mac", scope="read_only", remote_allowed=False)
        policy.authorize_request(token_id=tok_id, raw_secret=secret, method="page_source", is_remote=False)

        with self.assertRaises(RunnerError) as ctx2:
            policy.authorize_request(token_id=tok_id, raw_secret=secret, method="tap", is_remote=False)
        self.assertEqual(ctx2.exception.code, "method_not_permitted")

        with self.assertRaises(RunnerError) as ctx3:
            policy.authorize_request(token_id=tok_id, raw_secret=secret, method="page_source", is_remote=True)
        self.assertEqual(ctx3.exception.code, "remote_forbidden")

        self.assertTrue(policy.revoke_token(tok_id, "owner_revoked"))
        with self.assertRaises(RunnerError) as ctx4:
            policy.authorize_request(token_id=tok_id, raw_secret=secret, method="page_source", is_remote=False)
        self.assertEqual(ctx4.exception.code, "token_revoked")

    def test_never_replay_uncertain_hid_through_runner(self):
        guard = SingleInputDriverGuard("hid")
        guard.begin_touch("hid")
        guard.mark_touch_uncertain()
        client = KestrelRunnerClient(host="127.0.0.1", port=8200, input_guard=guard)
        with self.assertRaises(RuntimeError):
            client._rpc_post("tap", {"x": 100, "y": 200})

    def test_guided_setup_diagnostics_surfaces_limitations_and_optionality(self):
        rep = diagnose_runner_setup(host="127.0.0.1", port=65431)
        self.assertTrue(rep["optional"])
        self.assertFalse(rep["required_for_mac_control"])
        self.assertEqual(rep["runner_protocol_version"], RUNNER_PROTOCOL_VERSION)
        self.assertGreaterEqual(len(rep["limitations_before_setup"]), 4)
        self.assertGreaterEqual(len(rep["removal_instructions"]), 2)
        serialized = str(rep)
        self.assertNotIn("@", serialized)

    def test_signed_action_rpcs_match_wire_protocol(self):
        policy = RunnerSecurityPolicy(allow_lan_listener=False)
        tok_id, secret = policy.issue_pairing_token("kestrel-mac", scope="full", remote_allowed=False)
        seen: list[tuple[str, dict]] = []

        class StubRunnerHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length)
                got_tok = self.headers.get("X-Kestrel-Token-Id")
                got_ts = self.headers.get("X-Kestrel-Timestamp") or ""
                got_sig = self.headers.get("X-Kestrel-Signature") or ""
                expected_sig = hmac.new(secret.encode("utf-8"), raw + got_ts.encode("utf-8"), hashlib.sha256).hexdigest()
                if got_tok != tok_id or not hmac.compare_digest(got_sig, expected_sig):
                    self.send_response(401)
                    self.end_headers()
                    self.wfile.write(b'{"jsonrpc":"2.0","error":{"code":"invalid_signature","message":"bad sig"}}')
                    return
                req = json.loads(raw.decode("utf-8"))
                seen.append((req["method"], req.get("params", {})))
                resp = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"ok": True}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        httpd = HTTPServer(("127.0.0.1", 0), StubRunnerHandler)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            guard = SingleInputDriverGuard("kestrel_runner")
            client = KestrelRunnerClient(
                host="127.0.0.1",
                port=port,
                policy=policy,
                input_guard=guard,
                token_id=tok_id,
                raw_secret=secret,
            )
            self.assertEqual(client.tap(label="Stopwatch"), {"ok": True})
            self.assertEqual(client.tap_points([{"x": 10, "y": 20}, {"x": 30, "y": 40}]), {"ok": True})
            self.assertEqual(client.type_text("hello", clear=True, submit=False), {"ok": True})
            self.assertEqual(client.swipe(200, 600, 200, 200, duration_ms=200), {"ok": True})
            self.assertEqual(client.home(), {"ok": True})
            self.assertEqual(client.launch("com.apple.mobiletimer"), {"ok": True})
            self.assertEqual(client.stop(), {"ok": True})
            with self.assertRaises(ValueError):
                client.tap_points([{"x": 1, "y": 1}] * 33)
        finally:
            httpd.shutdown()
            httpd.server_close()

        self.assertEqual([m for m, _ in seen], ["tap", "tap_points", "type", "swipe", "home", "launch", "stop"])


if __name__ == "__main__":
    unittest.main()
