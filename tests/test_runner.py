"""Offline unit tests for optional Kestrel runner security, scoping, setup diagnostics, and driver guard."""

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


if __name__ == "__main__":
    unittest.main()
