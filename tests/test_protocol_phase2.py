"""Offline tests for Phase 2 engine protocol extensions, handoff coordinator, and unified approvals."""

import os

os.environ.setdefault("KESTREL_ADOPTION_LOG", "0")  # serve() must not write to the owner's adoption log

import io
import json
import unittest

from kestrel.approval import ApprovalError, ApprovalManager
from kestrel.handoff import HandoffCoordinator, HandoffError
from kestrel.protocol import EngineServer


def _run_server(commands: list[dict], executor=None) -> list[dict]:
    out = io.StringIO()
    srv = EngineServer(
        executor=executor or (lambda action, _scope: {"executed": True, "verified": True, "op": action["op"]}),
        out=out,
    )
    lines = [json.dumps({"protocol_version": "1.0", **c}) for c in commands]
    srv.serve(lines)
    return [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]


class TestProtocolPhase2AndHandoff(unittest.TestCase):
    def test_hello_capabilities_pause_stream_voice_and_handoff(self):
        executed = []

        def fake_exec(action, _scope):
            executed.append(action)
            return {"executed": True, "verified": True, "op": action["op"]}

        events = _run_server(
            [
                {"type": "hello", "request_id": "r1"},
                {"type": "task.pause", "request_id": "r2"},
                {"type": "task.resume", "request_id": "r3"},
                {"type": "stream.delta", "request_id": "r4", "turn_id": "t1", "delta": '{"op":"tap","label":"World Clock"}\n'},
                {"type": "stream.finish", "request_id": "r5", "turn_id": "t1"},
                {"type": "voice.transcript", "request_id": "r6", "text": "please stop!", "is_final": True},
                {"type": "handoff.request", "request_id": "r7", "target_owner": "phone", "fresh_observation_id": "s10"},
            ],
            executor=fake_exec,
        )
        types = [e["type"] for e in events]
        self.assertIn("engine.ready", types)
        ready = next(e for e in events if e["type"] == "engine.ready")
        self.assertTrue(ready["capabilities"]["streaming_actions"])
        self.assertTrue(ready["capabilities"]["handoff"])
        self.assertIn("task.paused", types)
        self.assertIn("task.resumed", types)
        self.assertIn("stream.parsed", types)
        self.assertIn("voice.update", types)
        voice_ev = next(e for e in events if e["type"] == "voice.update")
        self.assertTrue(voice_ev["handled_locally"])
        self.assertEqual(voice_ev["command"], "stop")
        handoff_ev = next(e for e in events if e["type"] == "handoff.state")
        self.assertEqual(handoff_ev["owner"], "phone")
        self.assertFalse(handoff_ev["mac_required"])

    def test_handoff_mutual_exclusion_and_manual_takeover_no_silent_resume(self):
        hc = HandoffCoordinator()
        hc.assert_owner("mac")
        with self.assertRaises(HandoffError) as ctx:
            hc.assert_owner("phone")
        self.assertEqual(ctx.exception.code, "concurrent_control_blocked")

        # Require fresh observation for handoff
        with self.assertRaises(HandoffError) as ctx2:
            hc.transfer("phone", fresh_observation_id=None)
        self.assertEqual(ctx2.exception.code, "fresh_observation_required")

        st = hc.transfer("phone", fresh_observation_id="s1")
        self.assertEqual(st.owner, "phone")

        # Manual takeover blocks silent resume until explicit handback + fresh obs
        hc.mark_manual_takeover()
        with self.assertRaises(HandoffError) as ctx3:
            hc.assert_owner("phone")
        self.assertEqual(ctx3.exception.code, "manual_takeover_active")
        with self.assertRaises(HandoffError) as ctx4:
            hc.transfer("phone", fresh_observation_id="s2", explicit_handback=False)
        self.assertEqual(ctx4.exception.code, "manual_takeover_requires_handback")

        st2 = hc.transfer("mac", fresh_observation_id="s2", explicit_handback=True)
        self.assertEqual(st2.owner, "mac")
        self.assertFalse(st2.manual_takeover)

    def test_approval_countdown_never_replaces_affirmative_decision(self):
        am = ApprovalManager()
        rec = am.request_approval(
            session_id="sess1",
            frame_id="f1",
            action={"op": "tap", "exact_label": "Send", "recipient": "Sam", "text": "Hi"},
            countdown_ms=3000,
        )
        ev = rec.to_event()
        self.assertTrue(ev["requires_affirmative"])
        self.assertEqual(ev["countdown_ms"], 3000)
        self.assertEqual(ev["recipient"], "Sam")
        # Pending approval with countdown cannot be consumed without explicit host "approve"
        with self.assertRaises(ApprovalError) as ctx:
            am.verify_and_consume(
                rec.approval_id,
                session_id="sess1",
                frame_id="f1",
                action={"op": "tap", "exact_label": "Send", "recipient": "Sam", "text": "Hi"},
                current_screen=None,
            )
        self.assertEqual(ctx.exception.code, "approval_pending")


if __name__ == "__main__":
    unittest.main()
