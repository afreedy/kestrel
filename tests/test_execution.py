"""Offline tests for Phase 1B execution intelligence (Items 19-28)."""

import asyncio
import unittest

from PIL import Image

from kestrel.execution import (
    ActionReceipt,
    CaptureModeManager,
    FastPathPolicy,
    IsolatedAXReader,
    LoopGuard,
    RevalidationCache,
    ScrollTracker,
    SingleInputDriverGuard,
    evaluate_semantic_expect,
    partition_safe_tap_groups,
    plan_text_entry,
    recommend_capture_mode,
    relevant_local_motion,
    verify_text_entry_result,
)
from kestrel.geometry import DEFAULT_GEOMETRY
from kestrel.snapshot import ControlNode, ScreenSnapshot


def _snap(
    obs_seq: int,
    *,
    controls: tuple[ControlNode, ...],
    bundle: str = "com.apple.mobiletimer",
    modal: str = "none",
    input_gen: int = 0,
    keyboard: bool = False,
) -> ScreenSnapshot:
    return ScreenSnapshot(
        observation_id=f"s{obs_seq}",
        observation_seq=obs_seq,
        input_generation=input_gen,
        frame_id=f"f{obs_seq}",
        geometry=DEFAULT_GEOMETRY,
        app={"bundle_id": bundle},
        timestamps={},
        keyboard_visible=keyboard,
        keyboard_bounds=None,
        modal_state=modal,  # type: ignore[arg-type]
        interruptions=(),
        coverage_warnings=(),
        sources_used=("ax", "vision"),
        controls=controls,
        compact_refs=tuple(c.ref for c in controls),
    )


class TestExecutionPhase1B(unittest.TestCase):
    def test_fast_path_policy_and_revalidation_invalidation(self):
        fp = FastPathPolicy(idle_pause_s=10.0)
        self.assertEqual(fp.decide(op="swipe").mode, "skip")
        self.assertEqual(fp.decide(op="tap", bundle_id="com.apple.calculator").mode, "skip")
        self.assertEqual(fp.decide(op="observe", view="elements").mode, "subscribed_dump")
        self.assertEqual(fp.decide(op="observe", view="elements", ax_hint="snapshot").mode, "explicit_snapshot")
        self.assertEqual(fp.decide(op="tap", has_semantic_target=True).mode, "hit_test")

        cache = RevalidationCache()
        c1 = ControlNode(ref="s1:1", role="button", label="Add", visible=True, visible_bounds=(10, 10, 50, 50))
        s1 = _snap(1, controls=(c1,), bundle="com.apple.mobiletimer", modal="none", input_gen=1)
        cache.sync_context(app_bundle="com.apple.mobiletimer", modal_state="none", geometry=DEFAULT_GEOMETRY, input_generation=1)
        cache.put("s1:1", c1, s1)
        self.assertIsNotNone(cache.get_fresh("s1:1", s1))

        # Modal transition drops cache
        cache.sync_context(app_bundle="com.apple.mobiletimer", modal_state="sheet", geometry=DEFAULT_GEOMETRY, input_generation=1)
        self.assertIsNone(cache.get_fresh("s1:1", s1))
        self.assertIn("modal_transition", cache.invalidation_reasons)

        # Manual input drops cache
        cache.put("s1:1", c1, s1)
        cache.note_manual_input()
        self.assertIn("manual_input", cache.invalidation_reasons)

    def test_semantic_wait_and_ignore_status_bar_clock(self):
        sheet_snap = _snap(
            2,
            controls=(ControlNode(ref="s2:1", role="sheet", label="Choose a City", visible=True, visible_bounds=(0, 300, 440, 956)),),
            modal="sheet",
        )
        self.assertTrue(evaluate_semantic_expect({"role": "sheet"}, sheet_snap).met)
        miss = evaluate_semantic_expect({"role": "button", "label": "Missing"}, sheet_snap)
        self.assertFalse(miss.met)
        self.assertIn("unmet_condition", miss.unmet_reason)

        # Change only status bar clock pixels -> ignored when ignore_status_bar=True
        a = Image.new("L", DEFAULT_GEOMETRY.thumb_size, 200)
        b = Image.new("L", DEFAULT_GEOMETRY.thumb_size, 200)
        for x in range(10, 30):
            for y in range(0, 8):
                b.putpixel((x, y), 20)
        self.assertEqual(relevant_local_motion(a, b, geometry=DEFAULT_GEOMETRY, ignore_status_bar=True), 0)

    def test_text_entry_modes_and_partial_verification(self):
        field = ControlNode(
            ref="s1:2",
            role="text_field",
            label="Message",
            value="old draft",
            focused=True,
            visible=True,
            visible_bounds=(50, 500, 350, 540),
        )
        plan = plan_text_entry(
            text="hello 🍜\nline 2",
            mode="replace",
            control=field,
            keyboard_visible=True,
            clipboard_authorized=True,
        )
        self.assertFalse(plan.needs_focus_tap)
        self.assertTrue(plan.needs_select_all_clear)
        self.assertTrue(plan.use_paste)
        self.assertFalse(plan.consequential_warning)

        sub_plan = plan_text_entry(text="go", mode="submit", control=field, keyboard_visible=True)
        self.assertTrue(sub_plan.consequential_warning)

        # Partial input never marked retry_safe!
        partial = verify_text_entry_result(plan, "hello")
        self.assertFalse(partial["verified"])
        self.assertEqual(partial["status"], "partial_input")
        self.assertFalse(partial["retry_safe"])

    def test_scroll_tracker_overlap_recycled_and_end_of_list(self):
        tracker = ScrollTracker(DEFAULT_GEOMETRY)
        p1 = _snap(
            1,
            controls=(
                ControlNode(ref="s1:1", role="text", label="Row A", row_context="row:A", visible=True, visible_bounds=(0, 150, 440, 210)),
                ControlNode(ref="s1:2", role="text", label="Row B", row_context="row:B", visible=True, visible_bounds=(0, 220, 440, 280)),
                ControlNode(ref="s1:3", role="text", label="Row C", row_context="row:C", visible=True, visible_bounds=(0, 290, 440, 350)),
            ),
        )
        p2 = _snap(
            2,
            controls=(
                ControlNode(ref="s2:1", role="text", label="Row C", row_context="row:C", visible=True, visible_bounds=(0, 150, 440, 210)),
                ControlNode(ref="s2:2", role="text", label="Row D", row_context="row:D", visible=True, visible_bounds=(0, 220, 440, 280)),
                ControlNode(ref="s2:3", role="text", label="Row E", row_context="row:E", visible=True, visible_bounds=(0, 290, 440, 350)),
            ),
        )
        r1 = tracker.record_snapshot(p1)
        self.assertTrue(r1.moved)
        r2 = tracker.record_snapshot(p2)
        self.assertTrue(r2.moved)
        self.assertGreater(r2.overlap_ratio, 0.2)
        self.assertIn("row:D", r2.new_items)
        # Same screen again -> end of list detected
        r3 = tracker.record_snapshot(p2)
        self.assertFalse(r3.moved)
        self.assertTrue(r3.end_of_list)

    def test_safe_tap_grouping_and_loop_guard(self):
        steps = [
            {"op": "tap", "label": "1"},
            {"op": "tap", "label": "2"},
            {"op": "tap", "label": "3"},
            {"op": "tap", "label": "4"},
            {"op": "tap", "label": "5"},
            {"op": "type", "label": "Message", "text": "hi"},
            {"op": "tap", "label": "Send"},
        ]
        groups = partition_safe_tap_groups(steps, max_group_size=4, is_stable_keypad=True)
        # First 4 grouped, 5th separate, type separate, Send strictly isolated!
        self.assertEqual(len(groups[0].steps), 4)
        self.assertTrue(groups[0].grouped)
        self.assertEqual(groups[-1].split_reason, "consequential_isolated")

        lg = LoopGuard(max_unchanged_taps=2)
        lg.record_outcome("tap:btn", "scrA", "scrA")
        lg.record_outcome("tap:btn", "scrA", "scrA")
        chk = lg.check_before_action("tap:btn", "scrA")
        self.assertTrue(chk.blocked)
        self.assertEqual(chk.reason, "repeated_tap_unchanged")

        # Uncertain consequential action never replayed
        lg.record_outcome("tap:Send", "scrDraft", "scrDraft", uncertain=True, consequential=True)
        chk2 = lg.check_before_action("tap:Send", "scrDraft", consequential=True)
        self.assertTrue(chk2.blocked)
        self.assertEqual(chk2.reason, "uncertain_consequential_no_replay")

    def test_capture_mode_receipt_and_failure_isolation(self):
        mode, reason = recommend_capture_mode(app="Voice Memos")
        self.assertEqual(mode, "still")
        self.assertEqual(reason, "sensor_workflow_requires_still")

        mgr = CaptureModeManager("video")
        events = []

        async def _switch():
            return await mgr.switch_mode(
                "still",
                release_stream=lambda: asyncio.sleep(0, result=events.append("released")),
                open_mode=lambda m: asyncio.sleep(0, result=m),
                refresh_screen=lambda: asyncio.sleep(0, result="frame1"),
            )

        res = asyncio.run(_switch())
        self.assertTrue(res["switched"])
        self.assertEqual(events, ["released"])

        # Receipt structure
        rec = ActionReceipt(
            op="tap",
            status="verified",
            chosen_source="fused",
            target={"ref": "s1:2"},
            state_before={"observation_id": "s1"},
            state_after={"observation_id": "s2"},
            stage_ms={"revalidation": 71.2, "action": 45.1},
        ).to_dict()
        self.assertTrue(rec["executed"])
        self.assertTrue(rec["verified"])
        self.assertFalse(rec["uncertain"])

        # SingleInputDriverGuard blocks second driver and uncertain replay
        guard = SingleInputDriverGuard("hid")
        guard.begin_touch("hid")
        guard.mark_touch_uncertain()
        with self.assertRaises(RuntimeError):
            guard.begin_touch("hid")
        guard.reconcile_after_observation()
        with self.assertRaises(RuntimeError):
            guard.begin_touch("kestrel_runner")

        # Hung AX reader retires cleanly and falls back without throwing
        reader = IsolatedAXReader(read_timeout_s=0.1)

        class BrokenRsd:
            peer_info = {"Services": {}}

        tree, err = asyncio.run(reader.read_snapshot(BrokenRsd(), transport="wifi"))
        self.assertIsNone(tree)
        self.assertEqual(err, "missing")
        self.assertEqual(reader.fallback_count, 1)


if __name__ == "__main__":
    unittest.main()
