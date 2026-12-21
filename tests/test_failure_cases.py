"""Deterministic failure-case verification suite (recycled rows, scoping, readback, diffs, corrections)."""

import unittest

from kestrel.agent_loop import ActionStreamParser, SpeechSpeculator, VoiceCorrectionController
from kestrel.approval import ApprovalManager
from kestrel.execution import plan_text_entry, verify_text_entry_result
from kestrel.geometry import DEFAULT_GEOMETRY
from kestrel.interrupt import InterruptController
from kestrel.snapshot import ControlNode, RefRegistry, ScreenSnapshot, StaleReferenceError, diff_snapshots
from kestrel.targeting import SemanticMatch, SemanticMiss, SemanticQuery, resolve_semantic_target


def _mk_snap(obs_seq: int, controls: tuple[ControlNode, ...], *, bundle: str = "com.example.app") -> ScreenSnapshot:
    return ScreenSnapshot(
        observation_id=f"s{obs_seq}",
        observation_seq=obs_seq,
        input_generation=obs_seq,
        frame_id=f"f{obs_seq}",
        geometry=DEFAULT_GEOMETRY,
        app={"bundle_id": bundle},
        timestamps={},
        keyboard_visible=False,
        keyboard_bounds=None,
        modal_state="none",
        interruptions=(),
        coverage_warnings=(),
        sources_used=("ax", "vision"),
        controls=controls,
        compact_refs=tuple(c.ref for c in controls),
    )


class TestFailureCases(unittest.TestCase):
    def test_parent_child_duplicate_in_two_sections_scoped_vs_ambiguous(self):
        c1 = ControlNode(
            ref="s1:1", role="button", label="Follow", section_context="Suggested",
            visible=True, visible_bounds=(300, 200, 410, 240), enabled=True, source="ax",
        )
        c2 = ControlNode(
            ref="s1:2", role="button", label="Follow", section_context="Recent",
            visible=True, visible_bounds=(300, 400, 410, 440), enabled=True, source="ax",
        )
        snap = _mk_snap(1, (c1, c2))
        # Unscoped query reports ambiguity with ranked alternatives
        ambig = resolve_semantic_target(SemanticQuery(role="button", exact_label="Follow"), snap)
        self.assertIsInstance(ambig, SemanticMiss)
        self.assertEqual(ambig.reason, "ambiguous_target")
        self.assertEqual(len(ambig.alternatives), 2)
        # Scoped query finds the exact single candidate
        scoped = resolve_semantic_target(
            SemanticQuery(role="button", exact_label="Follow", within="Suggested"), snap
        )
        self.assertIsInstance(scoped, SemanticMatch)
        self.assertEqual(scoped.control.ref, "s1:1")

    def test_recycled_row_same_frame_and_label_refuses_old_reference(self):
        reg = RefRegistry()
        s1 = reg.record(
            _mk_snap(
                1,
                (
                    ControlNode(
                        ref="s1:1", role="button", label="Details", row_context="row:Listing Alpha",
                        visible=True, visible_bounds=(20, 220, 400, 280), enabled=True,
                    ),
                ),
            )
        )
        s2 = reg.record(
            _mk_snap(
                2,
                (
                    ControlNode(
                        ref="s2:1", role="button", label="Details", row_context="row:Listing Beta",
                        visible=True, visible_bounds=(20, 220, 400, 280), enabled=True,
                    ),
                    ControlNode(
                        ref="s2:2", role="button", label="Details", row_context="row:Listing Gamma",
                        visible=True, visible_bounds=(20, 300, 400, 360), enabled=True,
                    ),
                ),
            )
        )
        with self.assertRaises(StaleReferenceError) as ctx:
            reg.resolve_ref("s1:1", s2)
        self.assertEqual(ctx.exception.code, "stale_reference")

    def test_ocr_misses_text_that_native_readback_confirms_no_retry(self):
        field = ControlNode(
            ref="s1:3", role="text_field", label="Message", value="",
            focused=True, visible=True, visible_bounds=(40, 500, 360, 540),
        )
        plan = plan_text_entry(text="Oslo", mode="replace", control=field, keyboard_visible=True)
        # OCR returned empty string, native AX readback confirmed "Oslo"
        ver = verify_text_entry_result(plan, observed_value="Oslo", ocr_text="")
        self.assertTrue(ver["verified"])
        self.assertFalse(ver["retry_safe"])

    def test_same_label_enabled_state_change_emits_meaningful_diff(self):
        s1 = _mk_snap(
            1,
            (
                ControlNode(
                    ref="s1:7", role="button", label="Send", identifier="composer.send",
                    enabled=False, visible=True, visible_bounds=(380, 508, 424, 548),
                ),
            ),
        )
        s2 = _mk_snap(
            2,
            (
                ControlNode(
                    ref="s2:7", role="button", label="Send", identifier="composer.send",
                    enabled=True, visible=True, visible_bounds=(380, 508, 424, 548),
                ),
            ),
        )
        delta = diff_snapshots(s1, s2)
        self.assertFalse(delta["full_resend"])
        self.assertEqual(len(delta["changed"]), 1)
        self.assertTrue(delta["changed"][0]["enabled"])

    def test_speech_changes_recipient_drops_late_stream_and_invalidates_approval(self):
        ic = InterruptController()
        am = ApprovalManager()
        rec = am.request_approval("sess1", "f1", {"op": "tap", "exact_label": "Send", "recipient": "Alice"})
        vc = VoiceCorrectionController(
            interrupts=ic,
            approvals=am,
            speculator=SpeechSpeculator([("Messages", "com.apple.MobileSMS")]),
        )
        parser = ActionStreamParser(interrupts=ic, expected_observation_id="s1")
        vc.active_parser = parser

        # User corrects recipient mid-flight
        res = vc.handle_transcript("wait actually send to Bob instead", is_final=True)
        self.assertTrue(res["interrupted_prior_plan"])
        self.assertEqual(am.get(rec.approval_id).status, "invalidated")
        # Delayed action line from old stream is dropped
        self.assertEqual(parser.feed('{"op":"tap","label":"Send"}\n'), [])


if __name__ == "__main__":
    unittest.main()
