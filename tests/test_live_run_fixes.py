"""Regressions from the real-prompt iPhone run on build 04f3a7addbaf (Notes, Reminders, Settings, Camera)."""

from __future__ import annotations

import time
import unittest
from unittest.mock import AsyncMock, Mock

from kestrel.ax_archive import AXRect, AXTranslationObject
from kestrel.ax_remote import AXAppInfo, AXTreeSnapshot, parse_explicit_snapshot
from kestrel.bridge import Bridge
from kestrel.execution import LiveAXManager, SingleInputDriverGuard, plan_text_entry
from kestrel.geometry import DEFAULT_GEOMETRY
from kestrel.guards import PreconditionGuard
from kestrel.keyboard_hid import hid_typeable, pasteable
from kestrel.mcp_server import MCPServer
from kestrel.screen import Line, Screen
from kestrel.snapshot import build_snapshot
from kestrel.targeting import SemanticQuery
from kestrel.verifier import VerifyRouter
from kestrel.world_model import WorldModel

from test_snapshot_targeting import NATIVE_FRAME, NATIVE_LABEL, NATIVE_TRAITS, NATIVE_VISIBLE, _FakeFrame
from test_world_model_architecture import _ax_node

NOTE = "Weather Check\nSingapore\nCurrent: 27°C, drizzle\nHigh: 31°C\nLow: 25°C"


class MultilineTyping(unittest.TestCase):
    def test_paste_carries_line_breaks_but_hid_does_not(self):
        self.assertTrue(pasteable(NOTE))
        self.assertFalse(pasteable("x" * 1001 + "\n"))
        self.assertFalse(pasteable("tab\there"))
        self.assertFalse(hid_typeable("a\nb"))
        self.assertTrue(hid_typeable("Packing Test"))

    def test_bridge_paste_entry_accepts_a_multiline_note(self):
        fake = Mock(info=Mock(rsd=None), hid=Mock(), keyboard=Mock())
        self.assertTrue(callable(Bridge._entry(fake, NOTE, paste=True)))
        with self.assertRaises(ValueError):
            Bridge._entry(fake, "a\nb", paste=False)

    def test_plan_refuses_before_input_when_method_cannot_carry_text(self):
        self.assertEqual(plan_text_entry(text=NOTE).entry_refusal, "clipboard_permission_required")
        self.assertIsNone(plan_text_entry(text=NOTE, clipboard_authorized=True).entry_refusal)
        self.assertTrue(plan_text_entry(text=NOTE, clipboard_authorized=True).use_paste)
        long_note = "line\n" * 250
        self.assertEqual(
            plan_text_entry(text=long_note, clipboard_authorized=True).entry_refusal, "text_entry_unsupported"
        )

    def test_mcp_refuses_multiline_without_a_paste_route(self):
        no_prompts = MCPServer(Mock(), confirm=None)
        step = {"op": "type", "label": "Note", "text": "line one\nline two", "multiline": True}
        self.assertEqual(no_prompts._authorize_typing(dict(step)), "clipboard_permission_required")
        self.assertEqual(
            no_prompts._authorize_typing(dict(step, clipboard=False)), "clipboard_permission_required"
        )
        approving = MCPServer(Mock(), confirm=lambda _req: True)
        granted = dict(step)
        self.assertIsNone(approving._authorize_typing(granted))
        self.assertTrue(granted["clipboard"])

    def test_mcp_returns_recovery_without_reaching_the_worker(self):
        worker = Mock()
        server = MCPServer(worker, confirm=None)
        out = server.handle_call(
            {"arguments": {"op": "type", "label": "Note", "text": "a\nb", "multiline": True}}
        )
        text = out["content"][0]["text"]
        self.assertIn("clipboard_permission_required", text)
        self.assertIn("Nothing was typed", text)
        worker.request.assert_not_called()


class PlaceholderFusion(unittest.TestCase):
    def _field_snapshot(self, ocr_text):
        root = AXTranslationObject(pid=99, object_id=1, is_application=True)
        field = AXTranslationObject(pid=99, object_id=2)
        raw = {
            "UIAccessibilitySnapshotKeyElement": root,
            "UIAccessibilitySnapshotKeyChildrenCount": 1,
            "UIAccessibilitySnapshotKeyAttributes": {NATIVE_LABEL: "Reminders", NATIVE_FRAME: AXRect(0, 0, 440, 956)},
            "UIAccessibilitySnapshotKeyChildren": [
                {
                    "UIAccessibilitySnapshotKeyElement": field,
                    "UIAccessibilitySnapshotKeyChildrenCount": 0,
                    "UIAccessibilitySnapshotKeyAttributes": {
                        NATIVE_LABEL: "Name",
                        NATIVE_TRAITS: 1 << 18,
                        NATIVE_FRAME: AXRect(36, 281, 368, 57),
                        NATIVE_VISIBLE: True,
                    },
                    "UIAccessibilitySnapshotKeyChildren": [],
                }
            ],
        }
        screen = Screen(_FakeFrame(), (Line(ocr_text, (60, 295, 200, 325), 0.99),), geometry=DEFAULT_GEOMETRY)
        return build_snapshot(
            observation_seq=1, input_generation=0, ax_tree=parse_explicit_snapshot(raw, root), screen=screen
        )

    def test_unrelated_ocr_text_still_flags_disagreement(self):
        snap = self._field_snapshot("Shopping Groceries")
        ctrl = next(c for c in snap.controls if c.label == "Name")
        self.assertEqual(ctrl.disagreement, "ax_vision_text_mismatch")


class GoalGuardRefreshesOnDisagreement(unittest.TestCase):
    def test_disagreement_asks_for_refresh_instead_of_withholding(self):
        snap = PlaceholderFusion()._field_snapshot("Shopping Groceries")
        wm = WorldModel()
        wm.ingest_snapshot(snap)
        ctrl = next(c for c in snap.controls if c.label == "Name")
        decision = PreconditionGuard(VerifyRouter()).check(
            world=wm,
            target=SemanticQuery(ref=ctrl.ref),
            op="type",
            require_fresh_generation=False,
        )
        self.assertEqual(decision.status, "refresh_required")
        self.assertEqual(decision.reason, "source_disagreement")


class LiveAXCache(unittest.IsolatedAsyncioTestCase):
    def _manager(self, polled):
        reader = Mock()
        reader.read_snapshot = AsyncMock(return_value=(polled, None))
        reader.mark_input = Mock()
        reader.retire = AsyncMock()
        mgr = LiveAXManager(reader, stale_subscription_ms=5000.0, post_input_settle_ms=300.0)
        client = Mock(subscription_active=True, notification_count=1, unsolicited_count=0, last_notification_ns=0)
        client.close = AsyncMock()
        mgr._sub_client = client
        return mgr, reader

    def _tree(self, mode, label, arrived_ns):
        return AXTreeSnapshot(
            mode=mode,
            generation=1,
            input_generation=0,
            requested_ns=1,
            arrived_ns=arrived_ns,
            latency_ms=0.0,
            apps=(AXAppInfo(pid=1, bundle_id="com.apple.reminders"),),
            root_keys=("1:n0",),
            nodes=(_ax_node("n1", role="button", label=label, visible=True, frame=(10, 100, 80, 40)),),
        )

    async def test_push_that_lands_right_after_input_is_not_trusted(self):
        polled = self._tree("explicit_snapshot", "Polled", time.monotonic_ns())
        mgr, reader = self._manager(polled)
        wm = WorldModel()
        wm.advance_input_generation("tap")
        mgr.mark_input()
        # A dump from just before the tap arrives just after it and gets stamped with the new generation.
        wm.ingest_ax(self._tree("subscribed_full", "Before tap", time.monotonic_ns()), mode="live_subscription")
        got, _ = await mgr.get_fresh_tree(Mock(), wm)
        self.assertIs(got, polled)
        self.assertEqual(mgr.last_decision, "poll:tree_within_input_settle")

    async def test_quiet_subscribed_screen_is_served_across_an_agent_turn_gap(self):
        polled = self._tree("explicit_snapshot", "Polled", time.monotonic_ns())
        mgr, reader = self._manager(polled)
        wm = WorldModel()
        # Pushed 3.5 s ago, a typical gap between agent calls, with no input since.
        live = self._tree("subscribed_full", "Live", time.monotonic_ns() - int(3.5e9))
        wm.ingest_ax(live, mode="live_subscription")
        got, _ = await mgr.get_fresh_tree(Mock(), wm)
        self.assertIs(got, live)
        reader.read_snapshot.assert_not_awaited()
        tele = mgr.telemetry()
        self.assertEqual(tele["served_from_subscription"], 1)
        self.assertEqual(tele["last_decision"], "subscription")

    async def test_polled_tree_is_never_served_as_a_live_push(self):
        polled = self._tree("explicit_snapshot", "Polled", time.monotonic_ns())
        mgr, reader = self._manager(polled)
        wm = WorldModel()
        wm.ingest_ax(self._tree("explicit_snapshot", "Old poll", time.monotonic_ns()), mode="polling:snapshot")
        await mgr.get_fresh_tree(Mock(), wm)
        reader.read_snapshot.assert_awaited_once()
        self.assertEqual(mgr.last_decision, "poll:not_subscribed_tree")


class UncertainTouch(unittest.TestCase):
    def test_guard_exposes_pending_uncertain_touch(self):
        guard = SingleInputDriverGuard("hid")
        self.assertFalse(guard.uncertain_touch_pending)
        guard.mark_touch_uncertain()
        self.assertTrue(guard.uncertain_touch_pending)
        guard.reconcile_after_observation()
        self.assertFalse(guard.uncertain_touch_pending)


if __name__ == "__main__":
    unittest.main()
