"""Behavioral offline tests for the Kestrel world-model and goal-execution architecture (P0-P3)."""

from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image

from kestrel.action_router import ActionRouter
from kestrel.approval import classify_action
from kestrel.ax_archive import AXRect, AXTranslationObject
from kestrel.ax_remote import (
    AXAppInfo,
    AXNode,
    AXTreeSnapshot,
    NATIVE_BUNDLE_ID,
    NATIVE_FRAME,
    NATIVE_IDENTIFIER,
    NATIVE_LABEL,
    NATIVE_TRAITS,
    NATIVE_VALUE,
    NATIVE_VISIBLE,
    parse_explicit_snapshot,
)
from kestrel.execution import (
    LiveAXManager,
    LoopGuard,
    SingleInputDriverGuard,
    evaluate_semantic_expect,
    plan_text_entry,
    verify_text_entry_result,
)
from kestrel.geometry import DEFAULT_GEOMETRY
from kestrel.goal_executor import GoalExecutor
from kestrel.guards import PreconditionGuard, check_structural_guard
from kestrel.mcp_server import MCPServer
from kestrel.recovery import RecoveryEngine
from kestrel.route_memory import RouteMemory, compute_screen_key
from kestrel.screen import Line, Screen
from kestrel.session import Refused, Session
from kestrel.snapshot import ControlNode, ScreenSnapshot, build_snapshot
from kestrel.targeting import SemanticQuery
from kestrel.validator import validate
from kestrel.verifier import TypedCondition, VerifyRouter
from kestrel.video import PixelFrame, Video
from kestrel.worker import Worker
from kestrel.world_model import WorldModel


class _FakeFrame:
    def __init__(self, img=None, arrived_ns: int | None = None):
        self.arrived_ns = arrived_ns or time.monotonic_ns()
        self.geometry = DEFAULT_GEOMETRY
        self._img = img or Image.new("RGB", DEFAULT_GEOMETRY.size, (245, 245, 245))
        self.jpeg = b"\xff\xd8\xff\xd9"
        self.thumb = self._img.convert("L").resize(DEFAULT_GEOMETRY.thumb_size)

    def portrait(self):
        return self._img


def _make_screen(lines: tuple[Line, ...] = (), *, color=(245, 245, 245), arrived_ns: int | None = None) -> Screen:
    img = Image.new("RGB", DEFAULT_GEOMETRY.size, color)
    return Screen(_FakeFrame(img, arrived_ns=arrived_ns), lines, 12.0)


def _ax_node(
    node_id: str,
    *,
    role: str,
    label: str | None = None,
    value: str | None = None,
    identifier: str | None = None,
    enabled: bool = True,
    visible: bool = True,
    frame: tuple[float, float, float, float] = (0.0, 0.0, 40.0, 40.0),
    element_data_token: bytes | None = None,
    pid: int = 100,
) -> AXNode:
    return AXNode(
        node_id=node_id,
        key=f"{pid}:{node_id}",
        pid=pid,
        app_pid=pid,
        parent_id="n0",
        children=(),
        depth=1,
        path=(0,),
        role=role,
        label=label,
        value=value,
        identifier=identifier,
        enabled=enabled,
        visible=visible,
        frame=frame,
        element_data_token=element_data_token,
    )


def _alarm_snapshot(
    obs_seq: int,
    alarms: list[tuple[str, str, bool, float]],  # (label, row_id, checked, y)
    *,
    input_gen: int = 0,
    truncated: bool = False,
    unique_tokens: bool = True,
) -> ScreenSnapshot:
    controls: list[ControlNode] = [
        ControlNode(
            ref=f"s{obs_seq}:1",
            role="header",
            label="Alarm",
            visible=True,
            bounds=(16, 70, 200, 108),
            visible_bounds=(16, 70, 200, 108),
            source="ax",
        )
    ]
    for idx, (label, row_id, checked, y) in enumerate(alarms, start=2):
        tok = f"tok:{row_id}".encode() if unique_tokens else None
        ax_n = _ax_node(
            f"n{idx}",
            role="switch",
            label=label,
            value="1" if checked else "0",
            identifier=row_id if unique_tokens else None,
            enabled=True,
            visible=True,
            frame=(340.0, y, 52.0, 32.0),
            element_data_token=tok,
        )
        controls.append(
            ControlNode(
                ref=f"s{obs_seq}:{idx}",
                role="switch",
                label=label,
                value="1" if checked else "0",
                identifier=row_id if unique_tokens else None,
                row_context=row_id if unique_tokens else None,
                enabled=True,
                visible=True,
                bounds=(340.0, y, 392.0, y + 32.0),
                visible_bounds=(340.0, y, 392.0, y + 32.0),
                activation_point=(366.0, y + 16.0),
                source="ax",
                ax_node=ax_n,
            )
        )
    warnings = ("ax_tree_truncated",) if truncated else ()
    return ScreenSnapshot(
        observation_id=f"s{obs_seq}",
        observation_seq=obs_seq,
        input_generation=input_gen,
        frame_id=f"f{obs_seq}",
        geometry=DEFAULT_GEOMETRY,
        app={"bundle_id": "com.apple.mobiletimer"},
        timestamps={"built_ns": time.monotonic_ns()},
        keyboard_visible=False,
        keyboard_bounds=None,
        modal_state="none",
        interruptions=(),
        coverage_warnings=warnings,
        sources_used=("ax", "vision"),
        controls=tuple(controls),
        compact_refs=tuple(c.ref for c in controls),
    )


class TestP0StrictVerificationAndGuards(unittest.TestCase):
    def test_exact_value_verification_rejects_substring_false_positive(self):
        field = ControlNode(
            ref="s1:2",
            role="text_field",
            label="Amount",
            value="100",
            enabled=True,
            visible=True,
            visible_bounds=(40, 200, 300, 240),
            source="ax",
        )
        snap = ScreenSnapshot(
            observation_id="s1",
            observation_seq=1,
            input_generation=0,
            frame_id="f1",
            geometry=DEFAULT_GEOMETRY,
            app={"bundle_id": "com.example.bank"},
            timestamps={},
            keyboard_visible=False,
            keyboard_bounds=None,
            modal_state="none",
            interruptions=(),
            coverage_warnings=(),
            sources_used=("ax",),
            controls=(field,),
            compact_refs=(field.ref,),
        )
        # Bug fix: "10" must NOT match "100"
        self.assertFalse(evaluate_semantic_expect({"role": "text_field", "value": "10"}, snap).met)
        self.assertTrue(evaluate_semantic_expect({"role": "text_field", "value": "100"}, snap).met)
        self.assertTrue(evaluate_semantic_expect({"role": "text_field", "value_contains": "10"}, snap).met)

        wm = WorldModel()
        wm.ingest_snapshot(snap)
        vr = VerifyRouter()
        miss = vr.evaluate({"value_equals": "10"}, wm, target_control=field)
        self.assertFalse(miss.met)
        self.assertEqual(miss.outcome, "failed")

        hit = vr.evaluate({"value_equals": "100"}, wm, target_control=field)
        self.assertTrue(hit.met)
        self.assertEqual(hit.outcome, "verified")
        self.assertEqual(hit.channel, "ax_state")

        # verify_text_entry_result must also not falsely accept "1000" when "100" was typed
        plan = plan_text_entry(text="100", mode="replace", control=None)
        res = verify_text_entry_result(plan, "1000")
        self.assertFalse(res["verified"])
        self.assertEqual(res["status"], "partial_input")
        self.assertFalse(res["retry_safe"])

    def test_unverifiable_canvas_returns_unverifiable_not_failure(self):
        wm = WorldModel()
        blank_screen = _make_screen(lines=())
        wm.ingest_frame(blank_screen, frame_id="f1", ocr_ran=True, rebuild_snapshot=True)
        vr = VerifyRouter()
        res = vr.evaluate({"label": "Score"}, wm)
        self.assertFalse(res.met)
        self.assertTrue(res.unverifiable)
        self.assertEqual(res.channel, "none")

    def test_structural_guard_ignores_status_bar_clock_and_catches_overlay_conflict(self):
        now_ns = time.monotonic_ns()
        wm = WorldModel()
        snap = _alarm_snapshot(1, [("6:00 AM", "alarm.6am", True, 200.0)], input_gen=0)
        wm.ingest_snapshot(snap, screen=_make_screen(arrived_ns=now_ns))

        # Status bar clock tick (y < status_bar_height) does not invalidate structural guard
        ctrl = snap.controls[1]
        ok, reason, matched = check_structural_guard(ctrl, snap)
        self.assertTrue(ok)
        self.assertIsNone(reason)
        self.assertEqual(matched.ref, ctrl.ref)

        # Fresher OCR shows a confirmation sheet ("Confirm") after older AX observation
        send_ctrl = ControlNode(
            ref="s2:1",
            role="button",
            label="Next",
            enabled=True,
            visible=True,
            bounds=(100, 600, 300, 650),
            visible_bounds=(100, 600, 300, 650),
            source="ax",
        )
        old_ax_tree = AXTreeSnapshot(
            mode="explicit_snapshot",
            generation=1,
            input_generation=0,
            requested_ns=now_ns - 500_000_000,
            arrived_ns=now_ns - 500_000_000,
            latency_ms=480.0,
            apps=(AXAppInfo(pid=1, bundle_id="com.example.app"),),
            root_keys=("1:n0",),
            nodes=(
                _ax_node("n1", role="button", label="Next", enabled=True, visible=True, frame=(100, 600, 200, 50)),
            ),
        )
        snap2 = ScreenSnapshot(
            observation_id="s2",
            observation_seq=2,
            input_generation=0,
            frame_id="f2",
            geometry=DEFAULT_GEOMETRY,
            app={"bundle_id": "com.example.app"},
            timestamps={},
            keyboard_visible=False,
            keyboard_bounds=None,
            modal_state="none",
            interruptions=(),
            coverage_warnings=(),
            sources_used=("ax", "vision"),
            controls=(send_ctrl,),
            compact_refs=(send_ctrl.ref,),
        )
        overlay_screen = _make_screen(
            lines=(
                Line("Confirm", (120, 610, 280, 640), 0.99),
                Line("Cancel", (120, 660, 280, 690), 0.99),
            ),
            arrived_ns=now_ns,
        )
        wm.ingest_snapshot(snap2, ax_tree=old_ax_tree, screen=overlay_screen)

        guard = PreconditionGuard()
        dec = guard.check(world=wm, target=send_ctrl, op="tap")
        self.assertTrue(dec.withheld)
        self.assertEqual(dec.reason, "fresher_visual_overlay_contradicts_ax")

    def test_already_satisfied_short_circuits_without_input(self):
        wm = WorldModel()
        snap = _alarm_snapshot(1, [("6:00 AM", "alarm.6am", False, 200.0)], input_gen=0)
        wm.ingest_snapshot(snap, screen=_make_screen())

        guard = PreconditionGuard()
        dec = guard.check(
            world=wm,
            target=SemanticQuery(role="switch", label="6:00 AM"),
            op="tap",
            postcondition={"checked": False},
        )
        self.assertTrue(dec.already_satisfied)
        self.assertEqual(dec.status, "already_satisfied")

    def test_keyboard_keys_filtered_from_compact_controls_by_default(self):
        root = AXTranslationObject(pid=10, object_id=1, is_application=True)
        field = AXTranslationObject(pid=10, object_id=2)
        key_a = AXTranslationObject(pid=10, object_id=3)
        key_b = AXTranslationObject(pid=10, object_id=4)
        native = {
            "UIAccessibilitySnapshotKeyElement": root,
            "UIAccessibilitySnapshotKeyChildrenCount": 3,
            "UIAccessibilitySnapshotKeyAttributes": {
                NATIVE_BUNDLE_ID: "com.openai.chat",
                NATIVE_FRAME: AXRect(0, 0, 440, 956),
                NATIVE_VISIBLE: True,
            },
            "UIAccessibilitySnapshotKeyChildren": [
                {
                    "UIAccessibilitySnapshotKeyElement": field,
                    "UIAccessibilitySnapshotKeyChildrenCount": 0,
                    "UIAccessibilitySnapshotKeyAttributes": {
                        NATIVE_LABEL: "Message",
                        NATIVE_TRAITS: (1 << 18) | (1 << 21),
                        NATIVE_FRAME: AXRect(20, 500, 360, 40),
                        NATIVE_VISIBLE: True,
                    },
                    "UIAccessibilitySnapshotKeyChildren": [],
                },
                {
                    "UIAccessibilitySnapshotKeyElement": key_a,
                    "UIAccessibilitySnapshotKeyChildrenCount": 0,
                    "UIAccessibilitySnapshotKeyAttributes": {
                        NATIVE_LABEL: "a",
                        NATIVE_TRAITS: 1 << 5,
                        NATIVE_FRAME: AXRect(10, 680, 40, 44),
                        NATIVE_VISIBLE: True,
                    },
                    "UIAccessibilitySnapshotKeyChildren": [],
                },
                {
                    "UIAccessibilitySnapshotKeyElement": key_b,
                    "UIAccessibilitySnapshotKeyChildrenCount": 0,
                    "UIAccessibilitySnapshotKeyAttributes": {
                        NATIVE_LABEL: "b",
                        NATIVE_TRAITS: 1 << 5,
                        NATIVE_FRAME: AXRect(60, 680, 40, 44),
                        NATIVE_VISIBLE: True,
                    },
                    "UIAccessibilitySnapshotKeyChildren": [],
                },
            ],
        }
        tree = parse_explicit_snapshot(native, root, generation=1, input_generation=0, requested_ns=1, arrived_ns=2, latency_ms=5.0)
        compact_snap = build_snapshot(observation_seq=1, input_generation=0, frame_id="f1", geometry=DEFAULT_GEOMETRY, ax_tree=tree)
        roles_compact = [c.role for c in compact_snap.compact_controls()]
        self.assertIn("text_field", roles_compact)
        self.assertNotIn("key", roles_compact)

        full_snap = build_snapshot(
            observation_seq=2, input_generation=0, frame_id="f2", geometry=DEFAULT_GEOMETRY, ax_tree=tree, include_keyboard_keys=True
        )
        self.assertIn("key", [c.role for c in full_snap.compact_controls()])


class TestP0RecoveryAndP1ConditionWait(unittest.IsolatedAsyncioTestCase):
    async def test_condition_wait_exits_early_on_ax_update(self):
        wm = WorldModel()
        snap_on = _alarm_snapshot(1, [("6:00 AM", "alarm.6am", True, 200.0)], input_gen=0)
        wm.ingest_snapshot(snap_on, screen=_make_screen())
        target = snap_on.controls[1]
        vr = VerifyRouter()

        async def _push_ax_update():
            await asyncio.sleep(0.03)
            snap_off = _alarm_snapshot(2, [("6:00 AM", "alarm.6am", False, 200.0)], input_gen=wm.input_generation)
            wm.ingest_snapshot(snap_off)

        asyncio.create_task(_push_ax_update())
        res, timed_out, elapsed_ms = await wm.wait_for_condition(
            lambda m: vr.evaluate({"checked": False}, m, target_control=target),
            timeout_s=3.0,
        )
        self.assertTrue(res.met)
        self.assertFalse(timed_out)
        self.assertLess(elapsed_ms, 500.0)

    async def test_recovery_reconciles_uncertain_toggle_without_replaying(self):
        wm = WorldModel()
        snap_on = _alarm_snapshot(1, [("6:00 AM", "alarm.6am", True, 200.0)], input_gen=0)
        wm.ingest_snapshot(snap_on, screen=_make_screen())
        target = snap_on.controls[1]

        input_guard = SingleInputDriverGuard("hid")
        loop_guard = LoopGuard()
        rec_engine = RecoveryEngine(input_guard=input_guard, loop_guard=loop_guard)

        # Case 1: Re-observation proves the switch actually turned off -> reconciled to verified!
        async def _reobserve_turned_off():
            wm.ingest_snapshot(_alarm_snapshot(2, [("6:00 AM", "alarm.6am", False, 200.0)], input_gen=1))

        out1 = await rec_engine.reconcile(
            world=wm,
            reobserve=_reobserve_turned_off,
            postcondition={"checked": False},
            target_control=target,
            is_toggle=True,
        )
        self.assertEqual(out1.outcome, "verified")
        self.assertTrue(out1.reconciled)
        self.assertFalse(input_guard.uncertain_pending)

        # Case 2: Re-observation shows switch is STILL on -> failed, retry_safe=False (never blindly retry toggle!)
        async def _reobserve_still_on():
            wm.ingest_snapshot(_alarm_snapshot(3, [("6:00 AM", "alarm.6am", True, 200.0)], input_gen=2))

        out2 = await rec_engine.reconcile(
            world=wm,
            reobserve=_reobserve_still_on,
            postcondition={"checked": False},
            target_control=target,
            is_toggle=True,
        )
        self.assertEqual(out2.outcome, "failed")
        self.assertFalse(out2.retry_safe)
        self.assertTrue(out2.requires_judgment)

        # Case 3: Consequential Send remains uncertain & blocks replay in LoopGuard when Send did not clear
        async def _reobserve_send_still_present():
            send_btn = ControlNode(
                ref="s4:1",
                role="button",
                label="Send",
                enabled=True,
                visible=True,
                visible_bounds=(340, 700, 420, 740),
                source="ax",
            )
            wm.ingest_snapshot(
                ScreenSnapshot(
                    observation_id="s4",
                    observation_seq=4,
                    input_generation=3,
                    frame_id="f4",
                    geometry=DEFAULT_GEOMETRY,
                    app={"bundle_id": "ph.telegra.Telegraph"},
                    timestamps={},
                    keyboard_visible=True,
                    keyboard_bounds=None,
                    modal_state="none",
                    interruptions=(),
                    coverage_warnings=(),
                    sources_used=("ax",),
                    controls=(send_btn,),
                    compact_refs=(send_btn.ref,),
                )
            )

        out3 = await rec_engine.reconcile(
            world=wm,
            reobserve=_reobserve_send_still_present,
            postcondition={"absent": "Send"},
            consequential=True,
            action_signature="tap:button:Send",
        )
        self.assertEqual(out3.outcome, "uncertain")
        self.assertFalse(out3.retry_safe)
        self.assertTrue(loop_guard.check_before_action("tap:button:Send", "scr1", consequential=True).blocked)


class _FakeAlarmDevice:
    """Simulated iPhone Clock Alarms list across 2 scrollable pages."""

    def __init__(self, *, truncated: bool = False, unique_tokens: bool = True, fail_tap_on: str | None = None):
        self.geometry = DEFAULT_GEOMETRY
        self.interactive_mode = True
        self.before_input = None
        self.phase = "idle"
        self.info = Mock(rsd=None)
        self.keyboard = Mock()
        self.keyboard_ready_at = None
        self.video = Mock()
        self.video.still = False
        self.video.screen = Mock(side_effect=lambda *a, **kw: _make_screen())
        self.pages = [
            [
                ["6:00 AM", "alarm.1", True, 200.0],
                ["6:30 AM", "alarm.2", False, 270.0],
                ["7:00 AM", "alarm.3", True, 340.0],
            ],
            [
                ["7:00 AM", "alarm.3", True, 200.0],
                ["7:30 AM", "alarm.4", True, 270.0],
                ["8:00 AM", "alarm.5", False, 340.0],
                ["8:30 AM", "alarm.6", True, 410.0],
            ],
        ]
        self.page_idx = 0
        self.truncated = truncated
        self.unique_tokens = unique_tokens
        self.fail_tap_on = fail_tap_on
        self.taps: list[tuple[int, int]] = []
        self.swipes: int = 0

    def current_snapshot(self, seq: int, input_gen: int) -> ScreenSnapshot:
        rows = [(lbl, rid, chk, y) for lbl, rid, chk, y in self.pages[self.page_idx]]
        return _alarm_snapshot(seq, rows, input_gen=input_gen, truncated=self.truncated, unique_tokens=self.unique_tokens)

    async def tap_fast(self, x: int, y: int):
        self.taps.append((x, y))
        for page in self.pages:
            pass
        for row in self.pages[self.page_idx]:
            if abs((row[3] + 16.0) - y) <= 22.0:
                if self.fail_tap_on == row[0]:
                    raise TimeoutError("HID tap timed out")
                row[2] = not row[2]
                # Sync shared row across pages
                for other in self.pages:
                    for orow in other:
                        if orow[1] == row[1]:
                            orow[2] = row[2]
                break
        return {"fast": True}

    async def swipe(self, x1, y1, x2, y2, **kwargs):
        self.swipes += 1
        if y2 > y1:
            self.page_idx = max(0, self.page_idx - 1)
        elif self.page_idx < len(self.pages) - 1:
            self.page_idx += 1
        return {"swiped": True}


class TestP1GoalExecutorAndP2P3Features(unittest.IsolatedAsyncioTestCase):
    async def _list_run(self, target, *, page=0, limit=8, direction="up"):
        dev = _FakeAlarmDevice()
        dev.page_idx = page
        wm, vr = WorldModel(), VerifyRouter()
        ex = GoalExecutor(world=wm, guard=PreconditionGuard(vr), router=ActionRouter(device=dev),
                          verifier=vr, recovery=RecoveryEngine(vr))
        seq = 0

        async def refresh(_need_ocr):
            nonlocal seq
            seq += 1
            wm.ingest_snapshot(dev.current_snapshot(seq, wm.input_generation), screen=_make_screen())

        args = dict(op="set_all", target=target, desired={"checked": False},
                    max_scrolls=limit, scroll_direction=direction)
        validate(args)
        return dev, await ex.execute_set_all(args, refresh=refresh)

    def test_set_all_rejects_single_row_selectors(self):
        for key, value in (("ref", "s1:2"), ("index", 0)):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "goal"):
                validate(dict(op="set_all", target={"role": "switch", key: value}, desired={"checked": False}))

    async def test_scan_from_middle_and_reverse_with_role_only(self):
        for page, direction in ((1, "up"), (0, "down")):
            with self.subTest(direction=direction):
                dev, result = await self._list_run({"role": "switch"}, page=page, direction=direction)
                self.assertTrue(result["verified"], result)
                self.assertFalse(any(row[2] for group in dev.pages for row in group))
                self.assertEqual(len(dev.taps), 4)
                self.assertEqual(result["coverage"]["remaining_matching_visible"], 0)

    async def test_no_match_is_not_success(self):
        dev, result = await self._list_run({"role": "checkbox", "checked": True})
        self.assertFalse(result["verified"])
        self.assertEqual(result["error"], "no_matching_controls")
        self.assertFalse(dev.taps)

    async def test_scroll_cap_includes_rewind(self):
        dev, result = await self._list_run({"role": "switch"}, page=1, limit=1)
        self.assertFalse(result["verified"])
        self.assertEqual(result["coverage"]["status"], "partial_limit")
        self.assertEqual(dev.swipes, 1)
        self.assertFalse(dev.taps)

    async def test_visible_only_is_not_whole_list(self):
        dev, result = await self._list_run({"role": "switch"}, limit=0)
        self.assertEqual(result["coverage"]["status"], "visible_only")
        self.assertFalse(result["verified"])
        self.assertEqual(dev.swipes, 0)
        self.assertEqual(result["coverage"]["remaining_matching_visible"], 0)

    async def test_set_all_turns_off_all_alarms_across_pages_with_honest_coverage(self):
        dev = _FakeAlarmDevice()
        wm = WorldModel()
        vr = VerifyRouter()
        ig = SingleInputDriverGuard("hid")
        lg = LoopGuard()
        with tempfile.TemporaryDirectory() as tmp:
            rm = RouteMemory(Path(tmp) / "recipes.sqlite3")
            ex = GoalExecutor(
                world=wm,
                guard=PreconditionGuard(vr),
                router=ActionRouter(device=dev, input_guard=ig),
                verifier=vr,
                recovery=RecoveryEngine(vr, input_guard=ig, loop_guard=lg),
                route_memory=rm,
                loop_guard=lg,
            )
            seq = [0]

            async def _refresh(_need_ocr: bool):
                seq[0] += 1
                wm.ingest_snapshot(dev.current_snapshot(seq[0], wm.input_generation), screen=_make_screen())

            res = await ex.execute_set_all(
                {
                    "op": "set_all",
                    "scope": "Clock.Alarms",
                    "target": {"role": "switch", "checked": True},
                    "desired": {"checked": False},
                    "max_actions": 30,
                    "max_scrolls": 5,
                    "stop_on_ambiguity": True,
                },
                refresh=_refresh,
            )

            self.assertEqual(res["outcome"], "verified")
            self.assertTrue(res["verified"])
            self.assertEqual(res["coverage"]["status"], "complete")
            self.assertTrue(res["coverage"]["reached_end_of_list"])
            self.assertEqual(res["coverage"]["changed_count"], 4)
            self.assertEqual(res["coverage"]["already_satisfied_count"], 2)
            self.assertEqual(res["coverage"]["remaining_matching_visible"], 0)
            self.assertEqual(len(dev.taps), 4)
            # Route memory learned from verified outcomes!
            hint = rm.lookup("com.apple.mobiletimer", "scope:Clock.Alarms")
            self.assertIsNotNone(hint)
            self.assertEqual(hint.act_channel, "hid_ax")
            self.assertEqual(hint.verify_channel, "ax_state")
            self.assertEqual(hint.successes, 4)

    async def test_set_all_keeps_scrolling_past_the_second_page(self):
        dev = _FakeAlarmDevice()
        dev.pages.append(
            [
                ["8:30 AM", "alarm.6", True, 200.0],
                ["9:00 AM", "alarm.7", True, 270.0],
                ["9:30 AM", "alarm.8", True, 340.0],
            ]
        )
        wm = WorldModel()
        vr = VerifyRouter()
        ex = GoalExecutor(
            world=wm,
            guard=PreconditionGuard(vr),
            router=ActionRouter(device=dev),
            verifier=vr,
            recovery=RecoveryEngine(vr),
        )
        seq = [0]

        async def _refresh(_need_ocr: bool):
            seq[0] += 1
            wm.ingest_snapshot(dev.current_snapshot(seq[0], wm.input_generation), screen=_make_screen())

        res = await ex.execute_set_all(
            {
                "op": "set_all",
                "target": {"role": "switch", "checked": True},
                "desired": {"checked": False},
                "max_actions": 30,
                "max_scrolls": 6,
            },
            refresh=_refresh,
        )
        self.assertEqual(dev.page_idx, 2)
        self.assertFalse(any(row[2] for page in dev.pages for row in page))
        self.assertEqual(res["coverage"]["changed_count"], 6)
        self.assertEqual(res["coverage"]["status"], "complete")
        self.assertTrue(res["coverage"]["reached_end_of_list"])

    async def test_set_all_reports_partial_truncated_when_ax_tree_truncated(self):
        dev = _FakeAlarmDevice(truncated=True)
        wm = WorldModel()
        vr = VerifyRouter()
        ex = GoalExecutor(
            world=wm,
            guard=PreconditionGuard(vr),
            router=ActionRouter(device=dev),
            verifier=vr,
            recovery=RecoveryEngine(vr),
        )
        seq = [0]

        async def _refresh(_need_ocr: bool):
            seq[0] += 1
            wm.ingest_snapshot(dev.current_snapshot(seq[0], wm.input_generation), screen=_make_screen())

        res = await ex.execute_set_all(
            {
                "op": "set_all",
                "target": {"role": "switch", "checked": True},
                "desired": {"checked": False},
                "max_actions": 20,
                "max_scrolls": 4,
            },
            refresh=_refresh,
        )
        self.assertEqual(res["coverage"]["status"], "partial_truncated")
        self.assertTrue(res["coverage"]["ax_truncated"])
        self.assertFalse(res["verified"])

    async def test_set_all_stops_on_ambiguity_and_forbids_consequential(self):
        # Consequential targets rejected at schema/validation AND approval boundaries
        bad_goal = {
            "op": "set_all",
            "target": {"role": "button", "label": "Delete"},
            "desired": {"visible": False},
        }
        with self.assertRaises(ValueError):
            validate(bad_goal)
        self.assertEqual(classify_action(bad_goal).reason, "batch_consequential_forbidden")

        # Ambiguous identical switches stop early without guessing
        dev = _FakeAlarmDevice(unique_tokens=False)
        dev.pages = [[["Alarm", "dup", True, 200.0], ["Alarm", "dup", True, 270.0]]]
        wm = WorldModel()
        vr = VerifyRouter()
        ex = GoalExecutor(
            world=wm,
            guard=PreconditionGuard(vr),
            router=ActionRouter(device=dev),
            verifier=vr,
            recovery=RecoveryEngine(vr),
        )

        async def _refresh(_need_ocr: bool):
            wm.ingest_snapshot(dev.current_snapshot(1, wm.input_generation), screen=_make_screen())

        res = await ex.execute_set_all(
            {
                "op": "set_all",
                "target": {"role": "switch", "checked": True},
                "desired": {"checked": False},
                "stop_on_ambiguity": True,
            },
            refresh=_refresh,
        )
        self.assertEqual(res["outcome"], "withheld")
        self.assertEqual(res["stopped_reason"], "ambiguous_target")
        self.assertEqual(len(dev.taps), 0)

    async def _intent_run(self, *, truncated=False, clear_visible=True, absent=False, ax_truncated=False):
        dev = _FakeAlarmDevice(truncated=truncated)
        wm, vr = WorldModel(), VerifyRouter()
        router = ActionRouter(device=dev)
        called = []

        async def handler(payload):
            called.append(payload["scope"])
            if clear_visible:
                for row in dev.pages[0]:
                    row[2] = False
            return {"intent_ok": True}

        router.register_intent("Clock.Alarms", handler)
        ex = GoalExecutor(world=wm, guard=PreconditionGuard(vr), router=router, verifier=vr, recovery=RecoveryEngine(vr))

        async def refresh(_need_ocr):
            wm.ingest_snapshot(dev.current_snapshot(1, wm.input_generation), screen=_make_screen())
            if ax_truncated:
                wm.ingest_ax(AXTreeSnapshot(
                    mode="explicit_snapshot", generation=1, input_generation=wm.input_generation,
                    requested_ns=1, arrived_ns=time.monotonic_ns(), latency_ms=1.0, apps=(), root_keys=(),
                    nodes=(_ax_node("a", role="switch"),), truncated=True,
                ), rebuild_snapshot=False)

        res = await ex.execute_set_all(
            dict(op="set_all", scope="Clock.Alarms", target={"role": "checkbox" if absent else "switch",
                 "checked": True}, desired={"checked": False}), refresh=refresh,
        )
        self.assertTrue(any(row[2] for row in dev.pages[1]))
        self.assertEqual(called, ["Clock.Alarms"])
        self.assertEqual((len(dev.taps), dev.swipes), (0, 0))
        self.assertEqual(res["act_channel"], "intent")
        self.assertEqual(res["outcome"], "uncertain")
        self.assertFalse(res["verified"])
        self.assertFalse(res["actions"][0]["verified"])
        self.assertFalse(res["coverage"]["reached_end_of_list"])
        self.assertIsNone(res["coverage"]["changed_count"])
        return res

    async def test_intent_visible_success_cannot_prove_offscreen_rows(self):
        result = await self._intent_run()
        self.assertEqual(result["coverage"]["status"], "visible_only")
        self.assertEqual(result["coverage"]["visible_satisfied_count"], 3)
        self.assertEqual(result["coverage"]["remaining_matching_visible"], 0)

    async def test_intent_preserves_both_truncation_sources(self):
        for source in ("truncated", "ax_truncated"):
            with self.subTest(source=source):
                result = await self._intent_run(**{source: True})
                self.assertEqual(result["coverage"]["status"], "partial_truncated")
                self.assertTrue(result["coverage"]["ax_truncated"])

    async def test_intent_counts_remaining_and_handles_no_matches(self):
        result = await self._intent_run(clear_visible=False)
        self.assertEqual(result["coverage"]["remaining_matching_visible"], 2)
        missing = await self._intent_run(absent=True)
        self.assertEqual(missing["error"], "no_matching_controls")
        self.assertEqual(missing["coverage"]["status"], "stopped_early")

    async def test_p2_live_ax_subscription_and_in_session_capture_switch(self):
        # LiveAXManager serves fresh subscribed tree without polling, then falls back after input
        wm = WorldModel()
        fake_reader = Mock()
        polled_tree = AXTreeSnapshot(
            mode="explicit_snapshot",
            generation=2,
            input_generation=1,
            requested_ns=1,
            arrived_ns=time.monotonic_ns(),
            latency_ms=40.0,
            apps=(AXAppInfo(pid=1, bundle_id="com.apple.mobiletimer"),),
            root_keys=("1:n0",),
            nodes=(_ax_node("n1", role="button", label="Polled", visible=True, frame=(10, 100, 80, 40)),),
        )
        fake_reader.read_snapshot = AsyncMock(return_value=(polled_tree, None))
        fake_reader.mark_input = Mock()
        fake_reader.retire = AsyncMock()
        mgr = LiveAXManager(fake_reader, stale_subscription_ms=2000.0)
        sub_client = Mock()
        sub_client.subscription_active = True
        sub_client.notification_count = 3
        sub_client.mark_input = Mock()
        sub_client.close = AsyncMock()
        mgr._sub_client = sub_client

        live_tree = AXTreeSnapshot(
            mode="subscribed_full",
            generation=1,
            input_generation=0,
            requested_ns=1,
            arrived_ns=time.monotonic_ns(),
            latency_ms=0.0,
            apps=(AXAppInfo(pid=1, bundle_id="com.apple.mobiletimer"),),
            root_keys=("1:n0",),
            nodes=(_ax_node("n1", role="button", label="Live", visible=True, frame=(10, 100, 80, 40)),),
        )
        wm.ingest_ax(live_tree, mode="live_subscription")
        got, err = await mgr.get_fresh_tree(Mock(), wm)
        self.assertIs(got, live_tree)
        self.assertIsNone(err)
        fake_reader.read_snapshot.assert_not_awaited()

        # After input advances generation, LiveAXManager falls back to polling when no new notification arrived
        wm.advance_input_generation("tap")
        mgr.mark_input()
        got2, _ = await mgr.get_fresh_tree(Mock(), wm)
        self.assertIs(got2, polled_tree)
        fake_reader.read_snapshot.assert_awaited_once()
        await mgr.stop()

        # In-session capture switching (video -> still -> video) without tearing down session
        dev = _FakeAlarmDevice()
        events = []

        async def _release():
            events.append("release")

        async def _open(mode):
            events.append(f"open:{mode}")
            dev.video.still = mode == "still"
            return mode

        dev._release_capture = _release
        dev._open_capture = _open
        sess = Session(dev)
        self.assertEqual(sess.capture_manager.current_mode, "video")

        sw1 = await sess.switch_capture_mode("still")
        self.assertTrue(sw1["switched"])
        self.assertEqual(sw1["mode"], "still")
        self.assertEqual(sess.capture_manager.current_mode, "still")
        self.assertEqual(events, ["release", "open:still"])

        sw2 = await sess.switch_capture_mode("video")
        self.assertTrue(sw2["switched"])
        self.assertEqual(sw2["mode"], "video")
        self.assertEqual(events, ["release", "open:still", "release", "open:video"])

        # Transport without live switcher refuses cleanly
        dev2 = _FakeAlarmDevice()
        sess2 = Session(dev2)
        with self.assertRaises(Refused):
            await sess2.switch_capture_mode("still")

    async def test_p3_route_memory_only_learns_from_verified_and_skips_ax_on_canvas(self):
        with tempfile.TemporaryDirectory() as tmp:
            rm = RouteMemory(Path(tmp) / "recipes.sqlite3")
            # Withheld and unconfirmed uncertain MUST NOT be recorded
            self.assertFalse(
                rm.record_outcome(
                    bundle_id="com.game.krillion",
                    screen_key="none:abc",
                    act_channel="hid_pixel",
                    verify_channel="none",
                    ax_coverage="none",
                    outcome="withheld",
                )
            )
            self.assertFalse(
                rm.record_outcome(
                    bundle_id="com.game.krillion",
                    screen_key="none:abc",
                    act_channel="hid_pixel",
                    verify_channel="none",
                    ax_coverage="none",
                    outcome="uncertain",
                    unverifiable=False,
                )
            )
            self.assertIsNone(rm.lookup("com.game.krillion", "none:abc"))

            # Confirmed unverifiable canvas IS learned
            self.assertTrue(
                rm.record_outcome(
                    bundle_id="com.game.krillion",
                    screen_key="none:abc",
                    act_channel="hid_pixel",
                    verify_channel="none",
                    ax_coverage="none",
                    outcome="uncertain",
                    unverifiable=True,
                )
            )
            hint = rm.lookup("com.game.krillion", "none:abc")
            self.assertIsNotNone(hint)
            self.assertEqual(hint.ax_coverage, "none")

            # Two failures drop the route
            rm.record_outcome(
                bundle_id="com.game.krillion",
                screen_key="none:abc",
                act_channel="hid_pixel",
                verify_channel="none",
                ax_coverage="none",
                outcome="failed",
            )
            self.assertIsNotNone(rm.lookup("com.game.krillion", "none:abc"))
            rm.record_outcome(
                bundle_id="com.game.krillion",
                screen_key="none:abc",
                act_channel="hid_pixel",
                verify_channel="none",
                ax_coverage="none",
                outcome="failed",
            )
            self.assertIsNone(rm.lookup("com.game.krillion", "none:abc"))

    async def test_session_and_mcp_validation_for_goal_and_set_all(self):
        # Validate MCP schema accepts both set_all and goal
        validate(
            {
                "op": "set_all",
                "scope": "Clock.Alarms",
                "target": {"role": "switch", "checked": True},
                "desired": {"checked": False},
                "max_actions": 30,
                "stop_on_ambiguity": True,
            }
        )
        validate(
            {
                "op": "goal",
                "target": {"role": "switch", "label": "6:00 AM"},
                "precondition": {"checked": True},
                "postcondition": {"checked": False},
            }
        )
        validate(
            {
                "op": "goal",
                "goal_action": "type",
                "target": {"role": "text_field", "label": "City"},
                "text": "Tokyo",
                "postcondition": {"value_equals": "Tokyo"},
            }
        )
        # End-to-end Session.run for op="set_all"
        dev = _FakeAlarmDevice()
        sess = Session(dev)
        with tempfile.TemporaryDirectory() as tmp:
            sess.route_memory = RouteMemory(Path(tmp) / "recipes.sqlite3")
            sess.goal_executor.route_memory = sess.route_memory
            seq = [0]

            async def _fake_refresh(_need_ocr: bool = False):
                seq[0] += 1
                sess.world.ingest_snapshot(
                    dev.current_snapshot(seq[0], sess.world.input_generation), screen=_make_screen()
                )

            with patch.object(sess, "_refresh_world", side_effect=_fake_refresh), patch(
                "kestrel.session.unlocked", new=AsyncMock(return_value=True)
            ):
                res = await sess.run(
                    {
                        "op": "set_all",
                        "scope": "Clock.Alarms",
                        "target": {"role": "switch", "checked": True},
                        "desired": {"checked": False},
                        "max_actions": 10,
                    }
                )
            self.assertEqual(res["outcome"], "verified")
            self.assertTrue(res["verified"])
            self.assertEqual(res["coverage"]["changed_count"], 4)
            self.assertIn("frame", res)

            # MCPServer routes set_all cleanly to worker
            worker = Mock()
            worker.request.return_value = {"outcome": "verified", "verified": True, "frame": "f9", "transport": "wifi"}
            server = MCPServer(worker)
            server.interrupts.create_marker("g1")
            self.addCleanup(server.interrupts.finish_marker, "g1")
            reply = server.handle_call(
                {
                    "arguments": {
                        "op": "set_all",
                        "scope": "Clock.Alarms",
                        "target": {"role": "switch", "checked": True},
                        "desired": {"checked": False},
                        "max_actions": 10,
                    },
                    "_batch_id": "g1",
                }
            )
            self.assertFalse(reply["isError"])
            worker.request.assert_called_once()

    async def test_real_video_latest_frame_skips_ocr_and_start_live_ax_is_nonblocking(self):
        video = Video(geometry=DEFAULT_GEOMETRY)
        frame = PixelFrame(time.monotonic_ns(), Image.new("RGB", DEFAULT_GEOMETRY.size, (240, 240, 240)), DEFAULT_GEOMETRY)
        video.publish(frame)
        video.screen = Mock(side_effect=AssertionError("OCR screen() should not be called when AX covers screen"))

        dev = _FakeAlarmDevice()
        dev.video = video
        dev.info = Mock(rsd=Mock())
        sess = Session(dev)
        with tempfile.TemporaryDirectory() as tmp:
            sess.route_memory = RouteMemory(Path(tmp) / "recipes.sqlite3")
            ax_tree = AXTreeSnapshot(
                mode="explicit_snapshot",
                generation=1,
                input_generation=0,
                requested_ns=1,
                arrived_ns=time.monotonic_ns(),
                latency_ms=10.0,
                apps=(AXAppInfo(pid=1, bundle_id="com.apple.mobiletimer"),),
                root_keys=("1:n0",),
                nodes=(
                    _ax_node("n1", role="header", label="Alarm", visible=True, frame=(16, 70, 120, 36)),
                    _ax_node("n2", role="switch", label="6:00 AM", value="1", visible=True, frame=(340, 200, 52, 32)),
                    _ax_node("n3", role="switch", label="6:30 AM", value="0", visible=True, frame=(340, 270, 52, 32)),
                    _ax_node("n4", role="switch", label="7:00 AM", value="1", visible=True, frame=(340, 340, 52, 32)),
                ),
            )
            sess.live_ax.get_fresh_tree = AsyncMock(return_value=(ax_tree, None))
            snap = await sess._refresh_world(need_ocr=False)
            self.assertEqual(snap.app["bundle_id"], "com.apple.mobiletimer")
            self.assertIsNotNone(sess.world.visual_state)
            self.assertFalse(sess.world.visual_state.ocr_ran)
            video.screen.assert_not_called()

            # start_live_ax runs concurrently and aclose cleans up cleanly
            started = asyncio.Event()

            async def _fake_start(*args, **kwargs):
                started.set()
                await asyncio.sleep(5)
                return True

            sess.live_ax.start = AsyncMock(side_effect=_fake_start)
            sess.start_live_ax(transport="wifi")
            await asyncio.wait_for(started.wait(), 1.0)
            await sess.aclose()

    async def test_goal_with_raw_pixelframe_no_ocr_works_for_already_satisfied_and_verified(self):
        """Regression for live smoke test bug: raw PixelFrame has no .lines and must not raise AttributeError."""
        video = Video(geometry=DEFAULT_GEOMETRY)
        img = Image.new("RGB", DEFAULT_GEOMETRY.size, (240, 240, 240))
        frame = PixelFrame(time.monotonic_ns(), img, DEFAULT_GEOMETRY)
        video.publish(frame)
        video.screen = Mock(side_effect=lambda *a, **kw: _make_screen())

        dev = _FakeAlarmDevice()
        dev.video = video
        dev.info = Mock(rsd=Mock())
        selected_tab = ["Alarms"]

        async def _tap_tab(x: int, y: int):
            if x < 130:
                selected_tab[0] = "World Clock"
            elif x > 210:
                selected_tab[0] = "Stopwatch"
            return {"fast": True}

        dev.tap_fast = _tap_tab
        sess = Session(dev)

        def _clock_tabs_tree():
            return AXTreeSnapshot(
                mode="explicit_snapshot",
                generation=1,
                input_generation=sess.world.input_generation,
                requested_ns=1,
                arrived_ns=time.monotonic_ns(),
                latency_ms=10.0,
                apps=(AXAppInfo(pid=1, bundle_id="com.apple.mobiletimer"),),
                root_keys=("1:n0",),
                nodes=(
                    AXNode(
                        node_id="n1", key="1:n1", pid=1, app_pid=1, parent_id="n0", children=(), depth=1, path=(0,),
                        role="header", label=selected_tab[0], enabled=True, visible=True, frame=(20, 120, 180, 40),
                    ),
                    AXNode(
                        node_id="n2", key="1:n2", pid=1, app_pid=1, parent_id="n0", children=(), depth=1, path=(1,),
                        role="tab", label="World Clock", enabled=True, selected=(selected_tab[0] == "World Clock"),
                        visible=True, frame=(25, 877, 104, 54), element_data_token=b"tab.wc",
                    ),
                    AXNode(
                        node_id="n3", key="1:n3", pid=1, app_pid=1, parent_id="n0", children=(), depth=1, path=(2,),
                        role="tab", label="Alarms", enabled=True, selected=(selected_tab[0] == "Alarms"),
                        visible=True, frame=(120, 877, 104, 54), element_data_token=b"tab.alarms",
                    ),
                    AXNode(
                        node_id="n4", key="1:n4", pid=1, app_pid=1, parent_id="n0", children=(), depth=1, path=(3,),
                        role="tab", label="Stopwatch", enabled=True, selected=(selected_tab[0] == "Stopwatch"),
                        visible=True, frame=(215, 877, 104, 54), element_data_token=b"tab.sw",
                    ),
                ),
            )

        with tempfile.TemporaryDirectory() as tmp:
            sess.route_memory = RouteMemory(Path(tmp) / "recipes.sqlite3")
            sess.goal_executor.route_memory = sess.route_memory
            sess.live_ax.get_fresh_tree = AsyncMock(side_effect=lambda *a, **kw: (_clock_tabs_tree(), None))
            with patch("kestrel.session.unlocked", new=AsyncMock(return_value=True)):
                # 1. Already-satisfied goal on Alarms tab
                res_already = await sess.run(
                    {
                        "op": "goal",
                        "target": {"role": "tab", "exact_label": "Alarms"},
                        "goal_action": "tap",
                        "postcondition": {"selected": True},
                    }
                )
                self.assertEqual(res_already["outcome"], "already_satisfied")
                self.assertFalse(res_already["executed"])
                self.assertTrue(res_already["verified"])

                # 2. Active tab transition goal to World Clock
                res_wc = await sess.run(
                    {
                        "op": "goal",
                        "scope": "Clock",
                        "target": {"role": "tab", "exact_label": "World Clock"},
                        "goal_action": "tap",
                        "precondition": {"selected": False},
                        "postcondition": {"selected": True},
                    }
                )
                self.assertEqual(res_wc["outcome"], "verified")
                self.assertTrue(res_wc["executed"])
                self.assertTrue(res_wc["verified"])
                self.assertEqual(selected_tab[0], "World Clock")
                self.assertTrue(res_wc["verification"]["evidence"].get("selected"))
                self.assertNotIn("checked", res_wc["verification"]["evidence"])
                self.assertEqual(sess._input_generation, sess.world.input_generation)

    def test_worker_keeps_live_session_for_in_session_capture_switch_and_status_bar_not_banner(self):
        # 1. Worker keeps open proc on capture switch instead of killing it first
        w = Worker()
        fake_proc = Mock()
        fake_proc.poll.return_value = None
        w.proc = fake_proc
        w.mode = "video"
        w.close = Mock()
        w._request = Mock(return_value={"capture": "still", "capture_switched": {"switched": True}, "frame": "f1"})
        res = w.request({"op": "observe", "capture": "still"})
        w.close.assert_not_called()
        self.assertEqual(w.mode, "still")
        self.assertTrue(res["capture_switched"]["switched"])

        # Fallback: if legacy transport refuses live switch, Worker closes and retries cleanly
        w2 = Worker()
        w2.proc = fake_proc
        w2.mode = "video"
        w2.close = Mock()
        w2._request = Mock(
            side_effect=[
                {"error": "Close the current capture session before switching modes"},
                {"capture": "still", "frame": "f2"},
            ]
        )
        res2 = w2.request({"op": "observe", "capture": "still"})
        w2.close.assert_called_once()
        self.assertEqual(res2["capture"], "still")

        # 2. Status-bar back breadcrumb + 5G indicator must NOT flag modal_state="banner"
        status_only_screen = _make_screen(
            lines=(
                Line("8:25", (50, 18, 90, 34), 0.99),
                Line("◀ Dispatch", (10, 36, 95, 52), 0.99),
                Line("•I 5G 72", (330, 24, 410, 42), 0.99),
            )
        )
        snap = build_snapshot(
            observation_seq=1, input_generation=0, frame_id="f1", geometry=DEFAULT_GEOMETRY, screen=status_only_screen
        )
        self.assertEqual(snap.modal_state, "none")

        # Real notification banner below status_bar_height still triggers banner detection
        banner_screen = _make_screen(
            lines=(
                Line("Messages", (20, 72, 160, 92), 0.99),
                Line("New message from Alex", (20, 96, 300, 118), 0.99),
            )
        )
        snap_banner = build_snapshot(
            observation_seq=2, input_generation=0, frame_id="f2", geometry=DEFAULT_GEOMETRY, screen=banner_screen
        )
        self.assertEqual(snap_banner.modal_state, "banner")


if __name__ == "__main__":
    unittest.main()
