"""Offline tests for Phase 1A (Items 09-18) and First Milestone Telegram draft fixture."""

import unittest

from PIL import Image

from kestrel.ax_archive import AXRect, AXTranslationObject
from kestrel.ax_remote import (
    NATIVE_BUNDLE_ID,
    NATIVE_FRAME,
    NATIVE_IDENTIFIER,
    NATIVE_LABEL,
    NATIVE_TRAITS,
    NATIVE_VALUE,
    NATIVE_VISIBLE,
    parse_explicit_snapshot,
)
from kestrel.geometry import DEFAULT_GEOMETRY
from kestrel.screen import Line, Screen
from kestrel.snapshot import (
    RefRegistry,
    StaleReferenceError,
    build_snapshot,
    crop_control_jpeg,
    diff_snapshots,
    format_snapshot_view,
    provider_disclosure,
)
from kestrel.targeting import SemanticMatch, SemanticMiss, SemanticQuery, resolve_semantic_target
from kestrel.validator import validate


class _FakeFrame:
    def __init__(self, img=None):
        self.arrived_ns = 1_000_000_000
        self.geometry = DEFAULT_GEOMETRY
        self._img = img or Image.new("RGB", DEFAULT_GEOMETRY.size, (245, 245, 245))

    def portrait(self):
        return self._img


def _telegram_draft_tree(
    *,
    draft_value: str | None = "See you at 7pm 🍜",
    placeholder: str = "Message",
    send_enabled: bool = True,
    keyboard: bool = True,
):
    root = AXTranslationObject(pid=700, object_id=1, is_application=True)
    composer = AXTranslationObject(pid=700, object_id=2)
    field = AXTranslationObject(pid=700, object_id=3)
    send = AXTranslationObject(pid=700, object_id=4)
    attach = AXTranslationObject(pid=700, object_id=5)
    send_child_label = AXTranslationObject(pid=700, object_id=6)

    send_traits = (1 << 0) | (0 if send_enabled else (1 << 8))
    field_traits = (1 << 18) | (1 << 21)

    children = [
        {
            "UIAccessibilitySnapshotKeyElement": composer,
            "UIAccessibilitySnapshotKeyChildrenCount": 3,
            "UIAccessibilitySnapshotKeyAttributes": {
                NATIVE_IDENTIFIER: "telegram.composer",
                NATIVE_FRAME: AXRect(0, 500, 440, 56),
                NATIVE_VISIBLE: True,
            },
            "UIAccessibilitySnapshotKeyChildren": [
                {
                    "UIAccessibilitySnapshotKeyElement": attach,
                    "UIAccessibilitySnapshotKeyChildrenCount": 0,
                    "UIAccessibilitySnapshotKeyAttributes": {
                        NATIVE_LABEL: "Attach",
                        NATIVE_IDENTIFIER: "composer.attach",
                        NATIVE_TRAITS: 1 << 0,
                        NATIVE_FRAME: AXRect(8, 508, 40, 40),
                        NATIVE_VISIBLE: True,
                    },
                    "UIAccessibilitySnapshotKeyChildren": [],
                },
                {
                    "UIAccessibilitySnapshotKeyElement": field,
                    "UIAccessibilitySnapshotKeyChildrenCount": 0,
                    "UIAccessibilitySnapshotKeyAttributes": {
                        NATIVE_LABEL: placeholder,
                        NATIVE_VALUE: draft_value if draft_value is not None else placeholder,
                        NATIVE_IDENTIFIER: "composer.input",
                        NATIVE_TRAITS: field_traits,
                        NATIVE_FRAME: AXRect(56, 508, 320, 40),
                        NATIVE_VISIBLE: True,
                    },
                    "UIAccessibilitySnapshotKeyChildren": [],
                },
                {
                    "UIAccessibilitySnapshotKeyElement": send,
                    "UIAccessibilitySnapshotKeyChildrenCount": 1,
                    "UIAccessibilitySnapshotKeyAttributes": {
                        NATIVE_LABEL: "Send",
                        NATIVE_IDENTIFIER: "composer.send",
                        NATIVE_TRAITS: send_traits,
                        NATIVE_FRAME: AXRect(384, 508, 44, 40),
                        NATIVE_VISIBLE: True,
                    },
                    "UIAccessibilitySnapshotKeyChildren": [
                        {
                            "UIAccessibilitySnapshotKeyElement": send_child_label,
                            "UIAccessibilitySnapshotKeyChildrenCount": 0,
                            "UIAccessibilitySnapshotKeyAttributes": {
                                NATIVE_LABEL: "Send",
                                NATIVE_TRAITS: 1 << 6,
                                NATIVE_FRAME: AXRect(388, 514, 36, 28),
                                NATIVE_VISIBLE: True,
                            },
                            "UIAccessibilitySnapshotKeyChildren": [],
                        }
                    ],
                },
            ],
        }
    ]
    if keyboard:
        for i, ch in enumerate("qwertyui"):
            k_tok = AXTranslationObject(pid=700, object_id=100 + i)
            children.append(
                {
                    "UIAccessibilitySnapshotKeyElement": k_tok,
                    "UIAccessibilitySnapshotKeyChildrenCount": 0,
                    "UIAccessibilitySnapshotKeyAttributes": {
                        NATIVE_LABEL: ch,
                        NATIVE_TRAITS: 1 << 5,
                        NATIVE_FRAME: AXRect(10 + i * 48, 620, 42, 44),
                        NATIVE_VISIBLE: True,
                    },
                    "UIAccessibilitySnapshotKeyChildren": [],
                }
            )

    raw = {
        "UIAccessibilitySnapshotKeyElement": root,
        "UIAccessibilitySnapshotKeyChildrenCount": len(children),
        "UIAccessibilitySnapshotKeyAttributes": {
            NATIVE_LABEL: "Telegram",
            NATIVE_BUNDLE_ID: "ph.telegra.Telegraph",
            NATIVE_FRAME: AXRect(0, 0, 440, 956),
        },
        "UIAccessibilitySnapshotKeyChildren": children,
    }
    return parse_explicit_snapshot(raw, root)


class TestSnapshotAndTargeting(unittest.TestCase):
    def test_first_milestone_telegram_draft_composer_and_send_without_pressing(self):
        ax_tree = _telegram_draft_tree(draft_value="See you at 7pm 🍜", send_enabled=True)
        vis_screen = Screen(
            _FakeFrame(),
            (
                Line("Sam", (170, 60, 260, 86), 0.99),
                Line("See you at 7pm", (60, 516, 280, 540), 0.96),
                Line("Send", (386, 514, 426, 542), 0.97),
            ),
            ocr_ms=42.0,
            geometry=DEFAULT_GEOMETRY,
        )
        reg = RefRegistry()
        snap = reg.record(
            build_snapshot(
                observation_seq=reg.next_seq(),
                input_generation=1,
                frame_id="f1",
                geometry=DEFAULT_GEOMETRY,
                ax_tree=ax_tree,
                screen=vis_screen,
            )
        )
        self.assertEqual(snap.app["bundle_id"], "ph.telegra.Telegraph")
        self.assertTrue(snap.keyboard_visible)
        self.assertIn("ax", snap.sources_used)
        self.assertIn("vision", snap.sources_used)

        # Duplicate child "Send" static text suppressed from compact list while actionable parent kept
        compact = snap.compact_controls()
        send_in_compact = [c for c in compact if c.label == "Send"]
        self.assertEqual(len(send_in_compact), 1)
        self.assertEqual(send_in_compact[0].role, "button")

        # Locate composer field & verify value is distinguished from placeholder
        field_match = resolve_semantic_target(
            SemanticQuery(role="text_field", within="composer"), snap, registry=reg
        )
        self.assertIsInstance(field_match, SemanticMatch)
        self.assertEqual(field_match.control.value, "See you at 7pm 🍜")
        self.assertTrue(field_match.control.focused)
        self.assertFalse(field_match.control.value_matches_placeholder)

        # Locate enabled Send control without pressing, verifying evidence
        send_match = resolve_semantic_target(
            SemanticQuery(role="button", exact_label="Send", state={"enabled": True}, within="composer"),
            snap,
            registry=reg,
        )
        self.assertIsInstance(send_match, SemanticMatch)
        self.assertEqual(send_match.control.identifier, "composer.send")
        self.assertTrue(any("source=fused" in e for e in send_match.evidence))

        # Child-label-to-actionable-ancestor promotion when querying static child ref directly
        child_send = next(c for c in snap.controls if c.role == "text" and c.label == "Send")
        promoted = resolve_semantic_target(SemanticQuery(ref=child_send.ref), snap, registry=reg)
        self.assertIsInstance(promoted, SemanticMatch)
        self.assertEqual(promoted.control.role, "button")
        self.assertEqual(promoted.promoted_from, child_send.ref)

    def test_vision_fallback_and_disagreement_flagging(self):
        # Sparse AX tree with only root -> Vision OCR supplies fallback controls
        root = AXTranslationObject(pid=99, object_id=1, is_application=True)
        sparse_raw = {
            "UIAccessibilitySnapshotKeyElement": root,
            "UIAccessibilitySnapshotKeyChildrenCount": 0,
            "UIAccessibilitySnapshotKeyAttributes": {
                NATIVE_LABEL: "CanvasApp",
                NATIVE_FRAME: AXRect(0, 0, 440, 956),
            },
            "UIAccessibilitySnapshotKeyChildren": [],
        }
        ax_tree = parse_explicit_snapshot(sparse_raw, root)
        vis_screen = Screen(
            _FakeFrame(),
            (
                Line("Play", (180, 400, 260, 440), 0.99),
                Line("Settings", (180, 480, 280, 520), 0.98),
                Line("Help", (180, 560, 250, 600), 0.97),
            ),
            geometry=DEFAULT_GEOMETRY,
        )
        snap = build_snapshot(observation_seq=1, input_generation=0, ax_tree=ax_tree, screen=vis_screen)
        self.assertIn("sparse_ax_tree_vision_fallback", snap.coverage_warnings)
        self.assertTrue(any(c.source == "vision" and c.label == "Play" for c in snap.controls))

        # Disagreement between AX label and Vision OCR text on leaf button blocks silent tap
        btn = AXTranslationObject(pid=99, object_id=2)
        conflict_raw = {
            "UIAccessibilitySnapshotKeyElement": root,
            "UIAccessibilitySnapshotKeyChildrenCount": 1,
            "UIAccessibilitySnapshotKeyAttributes": {NATIVE_LABEL: "App", NATIVE_FRAME: AXRect(0, 0, 440, 956)},
            "UIAccessibilitySnapshotKeyChildren": [
                {
                    "UIAccessibilitySnapshotKeyElement": btn,
                    "UIAccessibilitySnapshotKeyChildrenCount": 0,
                    "UIAccessibilitySnapshotKeyAttributes": {
                        NATIVE_LABEL: "Cancel",
                        NATIVE_TRAITS: 1 << 0,
                        NATIVE_FRAME: AXRect(100, 400, 120, 44),
                        NATIVE_VISIBLE: True,
                    },
                    "UIAccessibilitySnapshotKeyChildren": [],
                }
            ],
        }
        conflict_snap = build_snapshot(
            observation_seq=2,
            input_generation=0,
            ax_tree=parse_explicit_snapshot(conflict_raw, root),
            screen=Screen(_FakeFrame(), (Line("Delete Account", (105, 410, 215, 435), 0.99),), geometry=DEFAULT_GEOMETRY),
        )
        btn_ctrl = next(c for c in conflict_snap.controls if c.role == "button")
        self.assertEqual(btn_ctrl.disagreement, "ax_vision_text_mismatch")
        miss = resolve_semantic_target(SemanticQuery(ref=btn_ctrl.ref), conflict_snap)
        self.assertIsInstance(miss, SemanticMiss)
        self.assertEqual(miss.reason, "source_disagreement")

    def test_short_refs_never_reuse_across_screens_and_changes_since_delta(self):
        reg = RefRegistry()
        s1 = reg.record(
            build_snapshot(
                observation_seq=reg.next_seq(),
                input_generation=1,
                ax_tree=_telegram_draft_tree(draft_value="Hello"),
            )
        )
        s2 = reg.record(
            build_snapshot(
                observation_seq=reg.next_seq(),
                input_generation=2,
                ax_tree=_telegram_draft_tree(draft_value="Hello world"),
            )
        )
        attach_s1 = next(c for c in s1.controls if c.label == "Attach")
        re_ctrl, re_resolved = reg.resolve_ref(attach_s1.ref, s2)
        self.assertTrue(re_resolved)
        self.assertEqual(re_ctrl.identifier, "composer.attach")

        # Consequential Send ref MUST NOT silently re-resolve across screens!
        send_s1 = next(c for c in s1.controls if c.role == "button" and c.label == "Send")
        with self.assertRaises(StaleReferenceError):
            reg.resolve_ref(send_s1.ref, s2)

        delta = diff_snapshots(s1, s2)
        self.assertFalse(delta["full_resend"])
        self.assertEqual(len(delta["changed"]), 1)
        self.assertEqual(delta["changed"][0]["value"], "Hello world")

        view = format_snapshot_view(s2, view="changes_since", previous=s1)
        self.assertEqual(view["view"], "changes_since")
        self.assertIn("delta", view)

    def test_secure_field_redaction_crop_block_and_provider_disclosure(self):
        root = AXTranslationObject(pid=10, object_id=1, is_application=True)
        pw = AXTranslationObject(pid=10, object_id=2)
        raw = {
            "UIAccessibilitySnapshotKeyElement": root,
            "UIAccessibilitySnapshotKeyChildrenCount": 1,
            "UIAccessibilitySnapshotKeyAttributes": {NATIVE_LABEL: "Login", NATIVE_FRAME: AXRect(0, 0, 440, 956)},
            "UIAccessibilitySnapshotKeyChildren": [
                {
                    "UIAccessibilitySnapshotKeyElement": pw,
                    "UIAccessibilitySnapshotKeyChildrenCount": 0,
                    "UIAccessibilitySnapshotKeyAttributes": {
                        NATIVE_LABEL: "Password",
                        NATIVE_VALUE: "super-secret-value",
                        NATIVE_TRAITS: (1 << 18) | (1 << 24),
                        NATIVE_FRAME: AXRect(20, 300, 400, 44),
                        NATIVE_VISIBLE: True,
                    },
                    "UIAccessibilitySnapshotKeyChildren": [],
                }
            ],
        }
        scr = Screen(_FakeFrame(), (Line("Password", (25, 310, 120, 330), 0.99),), geometry=DEFAULT_GEOMETRY)
        snap = build_snapshot(observation_seq=1, input_generation=0, ax_tree=parse_explicit_snapshot(raw, root), screen=scr)
        pw_ctrl = snap.controls[1]
        self.assertTrue(pw_ctrl.redacted)
        self.assertIsNone(pw_ctrl.value)
        self.assertEqual(snap.redactions_applied, 1)
        self.assertNotIn("super-secret-value", str(pw_ctrl.to_compact_dict()))
        self.assertNotIn("super-secret-value", snap.render_summary_text())
        # Crop strictly blocked for secure field
        crop, err = crop_control_jpeg(scr, pw_ctrl)
        self.assertIsNone(crop)
        self.assertEqual(err, "secure_field_crop_blocked")

        disc = provider_disclosure("anthropic", sends_screenshots=True, sends_text=True)
        self.assertTrue(disc["requires_consent"])
        self.assertEqual(disc["off_device_data"], ["screenshots", "screen_text"])

    def test_sheet_local_coordinates_and_interruptions_and_validator(self):
        root = AXTranslationObject(pid=11, object_id=1, is_application=True)
        sheet = AXTranslationObject(pid=11, object_id=2)
        btn = AXTranslationObject(pid=11, object_id=3)
        # Sheet starts at y=400, child has sheet-local y=20 -> normalized to y=420!
        from kestrel.ax_remote import AXAppInfo, AXNode, AXTreeSnapshot

        tree = AXTreeSnapshot(
            mode="explicit_snapshot",
            generation=1,
            input_generation=0,
            requested_ns=0,
            arrived_ns=1,
            latency_ms=10.0,
            apps=(AXAppInfo(pid=11, name="Clock", bundle_id="com.apple.mobiletimer"),),
            root_keys=(root.key,),
            nodes=(
                AXNode("n0", root.key, 11, 11, None, ("n1",), 0, (), is_application=True, role="application", frame=(0, 0, 440, 956)),
                AXNode("n1", sheet.key, 11, 11, "n0", ("n2",), 1, (0,), role="sheet", label="Choose a City", frame=(0, 400, 440, 556), visible=True),
                AXNode("n2", btn.key, 11, 11, "n1", (), 2, (0, 0), role="button", label="Cancel", frame=(16, 20, 80, 40), visible=True),
            ),
        )
        snap = build_snapshot(observation_seq=1, input_generation=0, ax_tree=tree)
        self.assertIn("normalized_sheet_local_coordinates", snap.coverage_warnings)
        cancel_ctrl = snap.controls[2]
        self.assertEqual(cancel_ctrl.bounds, (16.0, 420.0, 96.0, 460.0))
        self.assertEqual(snap.modal_state, "sheet")

        # Reject unsupported display rotation
        with self.assertRaises(ValueError):
            build_snapshot(observation_seq=1, input_generation=0, display_orientation="rot90")

        # Auth prompt detected as interruption
        auth_scr = Screen(_FakeFrame(), (Line("Enter Passcode", (120, 200, 300, 240), 0.99),), geometry=DEFAULT_GEOMETRY)
        auth_snap = build_snapshot(observation_seq=2, input_generation=0, screen=auth_scr)
        self.assertEqual(auth_snap.modal_state, "auth")
        self.assertIn("authentication_prompt", auth_snap.interruptions)

        # Validator accepts new opt-in structured MCP payloads
        validate({"op": "observe", "view": "elements", "ax": "snapshot"})
        validate({"op": "tap", "ref": "s42:8", "expect": {"role": "sheet"}})
        validate({"op": "inspect", "ref": "s42:8", "subtree": True, "crop_ref": "s42:8"})
        validate({"op": "type", "ref": "s42:6", "text": "Line 1\nLine 2", "mode": "replace", "multiline": True})


if __name__ == "__main__":
    unittest.main()
