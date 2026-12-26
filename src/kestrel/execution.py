"""Execution intelligence, speed, verification, safety guards, and structured receipts.

Implements Items 19-28 of the Kestrel upgrade plan:
  19. FastPathPolicy: skip native trees on obvious visual nav/scroll/games/keypads;
      speculative prefetch and idle pause.
  20. RevalidationCache: cheap per-element revalidation with strict invalidation on
      manual input, disconnect, display change, app switch, or modal transition.
  21. SemanticWaitCondition: verify control/value/destination changes, ignore status
      clocks/blinking cursors/unrelated video, cap waits and report unmet condition.
  22. TextEntryPlan: distinct replace/append/clear/submit modes, focus/value checks,
      Unicode/emoji/multiline verification, Return flagged consequential.
  23. ScrollTracker: scroll container selection, visible row identity tracking,
      overlap, no-movement, end-of-list, and recycled cell detection.
  24. SafeTapGrouper: bounded safe keypad grouping, split on nav/overlay/layout/
      consequential controls, never combine Send with typing.
  25. LoopGuard: stop repeated taps on unchanged controls, navigation ping-pong,
      and duplicate scroll pages; never repeat uncertain send/submit/purchase.
  26. CaptureModeManager: select still before camera/mic/call tasks; release stream,
      verify mode, and refresh screen when switching capture modes.
  27. ActionReceipt: chosen source, target, before/after summary, stage timings,
      withheld/dispatched/verified/uncertain status, reason, and recovery.
  28. IsolatedAXReader: bound slow reads, retire hung channel without stalling Stop
      or Mirror, Vision fallback on read failure, never resend timed-out touch.
"""

from __future__ import annotations

import asyncio
import os
from collections import deque
from dataclasses import dataclass, field
import re
import time
from typing import Any, Literal

from .ax_remote import AXNode, AXTreeSnapshot, RemoteAXClient, RemoteAXError
from .geometry import DEFAULT_GEOMETRY, ScreenGeometry
from .keyboard_hid import hid_typeable, pasteable
from .screen import region_p90_diff
from .snapshot import ControlNode, ScreenSnapshot

ReceiptStatus = Literal["withheld", "dispatched", "verified", "uncertain"]
TextEntryMode = Literal["replace", "append", "clear", "submit"]

_SENSOR_APP_RE = re.compile(
    r"\b(?:camera|voice\s*memos|facetime|phone|record(?:er|ing)?|video\s*call|microphone|shazam|dictaphone)\b",
    re.I,
)
_SENSOR_BUNDLE_PREFIXES = (
    "com.apple.camera",
    "com.apple.VoiceMemos",
    "com.apple.facetime",
    "com.apple.mobilephone",
)
_GAME_OR_KEYPAD_BUNDLES = frozenset({"com.apple.calculator"})


# ---------------------------------------------------------------------------
# Item 19: Fast-path scheduling
# ---------------------------------------------------------------------------

@dataclass
class FastPathDecision:
    read_ax: bool
    mode: Literal["skip", "hit_test", "explicit_snapshot", "subscribed_dump"]
    reason: str


class FastPathPolicy:
    """Decides when native AX adds value vs when Mirror+Vision is faster (Item 19)."""

    def __init__(self, *, idle_pause_s: float = 15.0):
        self.idle_pause_s = idle_pause_s
        self.last_activity_at = time.monotonic()
        self.consecutive_keypads = 0
        self.consecutive_swipes = 0

    def touch(self) -> None:
        self.last_activity_at = time.monotonic()

    @property
    def is_idle(self) -> bool:
        return (time.monotonic() - self.last_activity_at) >= self.idle_pause_s

    def decide(
        self,
        *,
        op: str,
        view: str | None = None,
        ax_hint: str | None = None,
        bundle_id: str | None = None,
        has_semantic_target: bool = False,
        is_keypad_tap: bool = False,
        screen_moving: bool = False,
    ) -> FastPathDecision:
        self.touch()
        if ax_hint == "off":
            return FastPathDecision(False, "skip", "caller_disabled_ax")
        if ax_hint == "snapshot":
            return FastPathDecision(True, "explicit_snapshot", "caller_requested_snapshot")
        if ax_hint == "dump":
            return FastPathDecision(True, "subscribed_dump", "caller_requested_dump")
        if view in ("elements", "combined", "changes_since"):
            return FastPathDecision(True, "subscribed_dump", f"structured_view:{view}")
        if op == "swipe":
            self.consecutive_swipes += 1
            return FastPathDecision(False, "skip", "scroll_uses_fast_vision")
        self.consecutive_swipes = 0
        if is_keypad_tap or (bundle_id in _GAME_OR_KEYPAD_BUNDLES and op == "tap" and not has_semantic_target):
            self.consecutive_keypads += 1
            return FastPathDecision(False, "skip", "keypad_fast_path")
        self.consecutive_keypads = 0
        if screen_moving:
            return FastPathDecision(False, "skip", "moving_screen_uses_mirror")
        if has_semantic_target:
            return FastPathDecision(True, "hit_test", "semantic_target_revalidation")
        return FastPathDecision(False, "skip", "legacy_fast_vision_path")


# ---------------------------------------------------------------------------
# Item 20: Revalidation cache with strict invalidation
# ---------------------------------------------------------------------------

@dataclass
class CachedTarget:
    ref: str
    node: ControlNode
    app_bundle: str | None
    modal_state: str
    geometry_key: tuple[int, int, int]
    input_generation: int
    validated_at: float


class RevalidationCache:
    """Caches validated controls and drops them immediately on any state transition (Item 20)."""

    def __init__(self, *, max_age_s: float = 15.0):
        self.max_age_s = max_age_s
        self._entries: dict[str, CachedTarget] = {}
        self._last_app: str | None = None
        self._last_modal: str = "none"
        self._last_geometry: tuple[int, int, int] | None = None
        self._input_generation: int = 0
        self.invalidation_reasons: list[str] = []

    def invalidate(self, reason: str) -> None:
        if self._entries:
            self._entries.clear()
        self.invalidation_reasons.append(reason)
        if len(self.invalidation_reasons) > 32:
            self.invalidation_reasons.pop(0)

    def note_manual_input(self) -> None:
        self._input_generation += 1
        self.invalidate("manual_input")

    def note_disconnect(self) -> None:
        self._input_generation += 1
        self.invalidate("disconnect")

    def sync_context(
        self,
        *,
        app_bundle: str | None,
        modal_state: str,
        geometry: ScreenGeometry,
        input_generation: int,
    ) -> None:
        gkey = (geometry.width, geometry.height, geometry.point_scale)
        if self._last_geometry is not None and gkey != self._last_geometry:
            self.invalidate("display_changed")
        if self._last_app is not None and app_bundle is not None and app_bundle != self._last_app:
            self.invalidate("app_switched")
        if modal_state != self._last_modal:
            self.invalidate("modal_transition")
        if input_generation != self._input_generation:
            self.invalidate("input_generation_advanced")
        self._last_geometry = gkey
        if app_bundle is not None:
            self._last_app = app_bundle
        self._last_modal = modal_state
        self._input_generation = input_generation

    def put(self, ref: str, node: ControlNode, snapshot: ScreenSnapshot) -> None:
        self._entries[ref] = CachedTarget(
            ref=ref,
            node=node,
            app_bundle=snapshot.app.get("bundle_id"),
            modal_state=snapshot.modal_state,
            geometry_key=(snapshot.geometry.width, snapshot.geometry.height, snapshot.geometry.point_scale),
            input_generation=snapshot.input_generation,
            validated_at=time.monotonic(),
        )

    def get_fresh(self, ref: str, snapshot: ScreenSnapshot) -> ControlNode | None:
        entry = self._entries.get(ref)
        if entry is None:
            return None
        gkey = (snapshot.geometry.width, snapshot.geometry.height, snapshot.geometry.point_scale)
        if (
            (time.monotonic() - entry.validated_at) > self.max_age_s
            or entry.input_generation != snapshot.input_generation
            or entry.geometry_key != gkey
            or entry.modal_state != snapshot.modal_state
            or (entry.app_bundle is not None and snapshot.app.get("bundle_id") != entry.app_bundle)
        ):
            self._entries.pop(ref, None)
            return None
        return entry.node


# ---------------------------------------------------------------------------
# Item 21: Wait for relevant changes (ignoring clocks/cursors/unrelated video)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class WaitEvaluation:
    met: bool
    unmet_reason: str | None = None
    matched_ref: str | None = None
    local_diff_p90: int | None = None


def evaluate_semantic_expect(
    expect: str | dict[str, Any] | None,
    snapshot: ScreenSnapshot | None,
    *,
    screen: Any | None = None,
) -> WaitEvaluation:
    """Evaluate a string or structured semantic expectation against snapshot/screen (Item 21)."""
    if expect is None:
        return WaitEvaluation(True)
    if isinstance(expect, str):
        needle = expect.strip().casefold()
        if snapshot is not None:
            for c in snapshot.controls:
                if c.visible is False:
                    continue
                for txt in (c.label, c.value, c.placeholder):
                    if txt and needle in txt.casefold():
                        return WaitEvaluation(True, matched_ref=c.ref)
        if screen is not None and hasattr(screen, "text"):
            if needle in screen.text().casefold():
                return WaitEvaluation(True)
        return WaitEvaluation(False, f"expected_text_not_visible:{expect}")

    if not isinstance(expect, dict):
        return WaitEvaluation(False, "invalid_expectation")
    if snapshot is None:
        return WaitEvaluation(False, "snapshot_unavailable_for_semantic_expect")

    want_role = expect.get("role")
    want_label = expect.get("label")
    want_label_equals = expect.get("label_equals")
    want_value = expect.get("value")
    want_value_equals = expect.get("value_equals")
    want_value_contains = expect.get("value_contains")
    want_checked = expect.get("checked")
    want_enabled = expect.get("enabled")
    want_selected = expect.get("selected")
    want_focused = expect.get("focused")
    want_ref = expect.get("ref")
    want_absent = expect.get("absent")
    want_modal = expect.get("modal_state")
    want_bundle = expect.get("bundle_id")

    if want_bundle is not None and snapshot.app.get("bundle_id") != want_bundle:
        return WaitEvaluation(False, f"bundle_mismatch:{want_bundle}")
    if want_modal is not None and snapshot.modal_state != want_modal:
        return WaitEvaluation(False, f"modal_state_mismatch:{want_modal}")

    if want_absent:
        if not any(c.visible is not False for c in snapshot.controls):
            return WaitEvaluation(False, "no_visible_controls")
        ab = want_absent.strip().casefold()
        for c in snapshot.controls:
            if c.visible is False:
                continue
            if c.role.casefold() == ab or (c.label and ab in c.label.casefold()):
                return WaitEvaluation(False, f"expected_absent_still_present:{want_absent}")
        if not any(
            k in expect
            for k in (
                "role",
                "label",
                "label_equals",
                "value",
                "value_equals",
                "value_contains",
                "checked",
                "enabled",
                "selected",
                "focused",
                "ref",
            )
        ):
            return WaitEvaluation(True)

    control_keys = (
        "role",
        "label",
        "label_equals",
        "value",
        "value_equals",
        "value_contains",
        "checked",
        "enabled",
        "selected",
        "focused",
        "ref",
    )
    if (want_bundle is not None or want_modal is not None) and not any(k in expect for k in control_keys):
        return WaitEvaluation(True)

    if want_role == "sheet" and snapshot.modal_state == "sheet":
        if not want_label and not want_label_equals and want_value is None and want_value_equals is None:
            return WaitEvaluation(True)

    exact_value = want_value_equals if want_value_equals is not None else (
        str(want_value) if want_value is not None else None
    )

    for c in snapshot.controls:
        if c.visible is False:
            continue
        if want_ref and c.ref != want_ref:
            continue
        if want_role and c.role.casefold() != want_role.casefold():
            continue
        if want_label_equals is not None and (not c.label or c.label.strip().casefold() != str(want_label_equals).strip().casefold()):
            continue
        if want_label and (not c.label or want_label.casefold() not in c.label.casefold()):
            continue
        # Strict exact equality for value/value_equals ("10" must NEVER match "100").
        if exact_value is not None and (c.value is None or c.value != str(exact_value)):
            continue
        if want_value_contains is not None and (c.value is None or str(want_value_contains) not in c.value):
            continue
        if want_checked is not None:
            raw_v = (c.value or "").strip().casefold()
            if raw_v in ("1", "on", "true", "yes", "enabled", "checked"):
                actual_checked: bool | None = True
            elif raw_v in ("0", "off", "false", "no", "disabled", "unchecked"):
                actual_checked = False
            elif c.role in ("checkbox", "radio", "tab"):
                actual_checked = c.selected
            else:
                actual_checked = None
            if actual_checked is not bool(want_checked):
                continue
        if want_enabled is not None and c.enabled is not bool(want_enabled):
            continue
        if want_selected is not None and c.selected is not bool(want_selected):
            continue
        if want_focused is not None and c.focused is not bool(want_focused):
            continue
        return WaitEvaluation(True, matched_ref=c.ref)

    desc = ",".join(f"{k}={v}" for k, v in expect.items())
    return WaitEvaluation(False, f"unmet_condition:{desc}")


def relevant_local_motion(
    thumb_a,
    thumb_b,
    *,
    target_regions: list[tuple[float, float, float, float]] | None = None,
    geometry: ScreenGeometry = DEFAULT_GEOMETRY,
    ignore_status_bar: bool = True,
    ignore_regions: list[tuple[float, float, float, float]] | None = None,
) -> int:
    """Measure local p90 pixel delta while ignoring status-bar clock and unrelated video bands (Item 21)."""
    if target_regions:
        regions = list(target_regions)
    else:
        y0 = geometry.status_bar_height + 4 if ignore_status_bar else 0
        regions = [(0, y0, geometry.width, geometry.height)]
    if ignore_regions:
        filtered = []
        for reg in regions:
            overlaps_ignored = any(
                not (reg[2] <= ig[0] or reg[0] >= ig[2] or reg[3] <= ig[1] or reg[1] >= ig[3])
                for ig in ignore_regions
            )
            if not overlaps_ignored:
                filtered.append(reg)
        if filtered:
            regions = filtered
    return region_p90_diff(thumb_a, thumb_b, regions, geometry=geometry)


# ---------------------------------------------------------------------------
# Item 22: Improved text entry planning and verification
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TextEntryPlan:
    mode: TextEntryMode
    text: str
    needs_focus_tap: bool
    needs_select_all_clear: bool
    use_paste: bool
    submit_return: bool
    existing_value: str | None
    expected_final_value: str | None
    warnings: tuple[str, ...] = ()
    # Set when the chosen input method cannot carry this text. Callers withhold before any input.
    entry_refusal: str | None = None


def plan_text_entry(
    *,
    text: str,
    mode: TextEntryMode = "replace",
    control: ControlNode | None = None,
    keyboard_visible: bool = False,
    clipboard_authorized: bool = False,
    context_label: str | None = None,
) -> TextEntryPlan:
    """Plan focus, clear/replace/append/submit, and HID vs paste cleanly (Item 22)."""
    warnings: list[str] = []
    if control is not None and control.secure:
        raise ValueError("handoff_required")

    existing = None
    if control is not None and not control.value_matches_placeholder:
        existing = control.value

    already_focused = bool(control is not None and control.focused is True and keyboard_visible)
    needs_focus = not already_focused
    needs_clear = mode in ("replace", "clear") and bool(existing)

    has_non_ascii = any(ord(ch) > 127 for ch in text)
    has_newline = "\n" in text
    use_paste = bool(clipboard_authorized)
    if has_non_ascii and not clipboard_authorized:
        warnings.append("unicode_requires_clipboard_consent")

    submit_return = mode == "submit"
    if submit_return:
        warnings.append("return_treated_as_potentially_consequential")

    entry_refusal = None
    if text and mode != "clear":
        if use_paste:
            entry_refusal = None if pasteable(text) else "text_entry_unsupported"
        elif not hid_typeable(text):
            entry_refusal = "clipboard_permission_required"

    if mode == "clear":
        expected = ""
    elif mode == "append":
        expected = (existing or "") + text
    else:
        expected = text

    return TextEntryPlan(
        mode=mode,
        text=text,
        needs_focus_tap=needs_focus,
        needs_select_all_clear=needs_clear,
        use_paste=use_paste,
        submit_return=submit_return,
        existing_value=existing,
        expected_final_value=expected,
        warnings=tuple(warnings),
        entry_refusal=entry_refusal,
    )


def verify_text_entry_result(
    plan: TextEntryPlan,
    observed_value: str | None,
    *,
    ocr_text: str | None = None,
    allow_contained: bool = False,
) -> dict[str, Any]:
    """Verify exact Unicode, emoji, multiline, or partial input before any retry (Item 22)."""
    expected = plan.expected_final_value or ""
    actual = observed_value if observed_value is not None else (ocr_text or "")
    if plan.mode == "clear":
        ok = actual.strip() == ""
        return {"verified": ok, "status": "cleared" if ok else "not_cleared", "retry_safe": False}
    if actual == expected:
        return {"verified": True, "status": "exact_match", "retry_safe": False}
    if allow_contained and expected and expected in actual:
        return {"verified": True, "status": "contained_match", "retry_safe": False}
    # Partial input detection: NEVER blindly retype when partial characters landed!
    if expected and actual and (expected.startswith(actual) or actual.startswith(expected[: min(4, len(expected))])):
        return {
            "verified": False,
            "status": "partial_input",
            "retry_safe": False,
            "recovery": "Partial text landed. Inspect the field and append or replace explicitly; do not retype blindly.",
        }
    untouched = (plan.existing_value or "") == actual
    return {
        "verified": False,
        "status": "untouched" if untouched else "mismatch",
        "retry_safe": untouched,
    }


# ---------------------------------------------------------------------------
# Item 23: Scroll container selection and row identity tracking
# ---------------------------------------------------------------------------

@dataclass
class ScrollStepReport:
    moved: bool
    end_of_list: bool
    recycled_cells_detected: bool
    overlap_ratio: float
    new_items: tuple[str, ...]
    container_bounds: tuple[float, float, float, float]


class ScrollTracker:
    """Tracks scroll container, visible row identities, overlap, end-of-list, and recycled cells (Item 23)."""

    def __init__(self, geometry: ScreenGeometry = DEFAULT_GEOMETRY):
        self.geometry = geometry
        self._seen_pages: list[tuple[str, ...]] = []
        self._last_rows: list[tuple[str, float]] = []
        self._stalled_streak = 0

    def select_container(self, snapshot: ScreenSnapshot | None) -> tuple[float, float, float, float]:
        if snapshot is not None:
            scrolls = [
                c for c in snapshot.controls
                if c.role == "scroll_area" and c.visible_bounds is not None
            ]
            if scrolls:
                best = max(
                    scrolls,
                    key=lambda c: (c.visible_bounds[2] - c.visible_bounds[0])
                    * (c.visible_bounds[3] - c.visible_bounds[1]),
                )
                return best.visible_bounds
        return (
            0.0,
            float(self.geometry.status_bar_height + 44),
            float(self.geometry.width),
            float(self.geometry.height - 90),
        )

    @staticmethod
    def _row_identities(snapshot: ScreenSnapshot, container: tuple[float, float, float, float]) -> list[tuple[str, float]]:
        rows: list[tuple[str, float]] = []
        seen: set[str] = set()
        for c in snapshot.controls_in_region(container):
            if c.role == "application" or not c.display_text:
                continue
            ident = c.row_context or c.identifier or f"{c.role}:{c.display_text[:48]}"
            if ident in seen:
                continue
            seen.add(ident)
            cy = c.center[1] if c.center else 0.0
            rows.append((ident, cy))
        rows.sort(key=lambda item: item[1])
        return rows

    def record_snapshot(self, snapshot: ScreenSnapshot) -> ScrollStepReport:
        container = self.select_container(snapshot)
        cur = self._row_identities(snapshot, container)
        cur_ids = [r[0] for r in cur]
        prev_ids = [r[0] for r in self._last_rows]

        if not prev_ids:
            self._last_rows = cur
            self._seen_pages.append(tuple(cur_ids))
            return ScrollStepReport(
                moved=True,
                end_of_list=False,
                recycled_cells_detected=False,
                overlap_ratio=0.0,
                new_items=tuple(cur_ids),
                container_bounds=container,
            )

        prev_set = set(prev_ids)
        cur_set = set(cur_ids)
        shared = prev_set & cur_set
        overlap = len(shared) / max(1, min(len(prev_set), len(cur_set)))
        new_items = tuple(i for i in cur_ids if i not in prev_set)

        # Check if y positions actually shifted even for shared rows
        prev_y = dict(self._last_rows)
        y_deltas = [abs(cy - prev_y[ident]) for ident, cy in cur if ident in prev_y]
        median_shift = sorted(y_deltas)[len(y_deltas) // 2] if y_deltas else 0.0

        moved = bool(new_items) or median_shift >= 12.0
        # Detect recycled cells: same positions/count but different identities
        recycled = bool(not shared and len(cur) == len(self._last_rows) and len(cur) >= 3)

        if not moved:
            self._stalled_streak += 1
        else:
            self._stalled_streak = 0

        end_of_list = (not moved) and (self._stalled_streak >= 1)
        self._last_rows = cur
        self._seen_pages.append(tuple(cur_ids))
        return ScrollStepReport(
            moved=moved,
            end_of_list=end_of_list,
            recycled_cells_detected=recycled,
            overlap_ratio=round(overlap, 3),
            new_items=new_items,
            container_bounds=container,
        )


# ---------------------------------------------------------------------------
# Item 24: Safe tap grouping (bounded events, never combine Send + typing)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TapGroup:
    steps: tuple[dict[str, Any], ...]
    grouped: bool
    split_reason: str | None = None


def partition_safe_tap_groups(
    steps: list[dict[str, Any]],
    *,
    max_group_size: int = 4,
    is_stable_keypad: bool = False,
) -> list[TapGroup]:
    """Group only harmless, non-navigating keypad taps; split on any risk (Item 24)."""
    groups: list[TapGroup] = []
    buf: list[dict[str, Any]] = []

    def flush(reason: str | None = None) -> None:
        if buf:
            groups.append(TapGroup(tuple(buf), grouped=(len(buf) > 1), split_reason=reason))
            buf.clear()

    for step in steps:
        op = step.get("op")
        is_conseq = bool(
            step.get("strict")
            or step.get("authorized")
            or step.get("approval_id")
            or step.get("field_box")
            or (op == "type" and step.get("mode") == "submit")
        )
        causes_transition = bool(
            op != "tap"
            or is_conseq
            or step.get("expect")
            or step.get("navigation")
            or step.get("when")
            or step.get("changed")
        )
        safe_keypad_tap = (
            op == "tap"
            and not causes_transition
            and (is_stable_keypad or step.get("role") == "key")
        )
        if not safe_keypad_tap:
            flush("boundary_before_non_groupable_step")
            groups.append(
                TapGroup(
                    (step,),
                    grouped=False,
                    split_reason="consequential_isolated" if is_conseq else "non_keypad_step",
                )
            )
            continue
        buf.append(step)
        if len(buf) >= max_group_size:
            flush("bounded_stop_chunk")
    flush()
    return groups


# ---------------------------------------------------------------------------
# Item 25: Loop prevention
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class LoopCheck:
    blocked: bool
    reason: str | None = None
    next_choice: str | None = None


class LoopGuard:
    """Stops repeated taps on unchanged controls, nav bounces, and duplicate scrolls (Item 25)."""

    def __init__(self, *, max_unchanged_taps: int = 2, max_duplicate_scrolls: int = 2):
        self.max_unchanged_taps = max_unchanged_taps
        self.max_duplicate_scrolls = max_duplicate_scrolls
        self._history: deque[tuple[str, str, str]] = deque(maxlen=16)  # (action_sig, before_sig, after_sig)
        self._uncertain_consequential: set[str] = set()

    def record_uncertain_consequential(self, fingerprint: str) -> None:
        self._uncertain_consequential.add(fingerprint)

    def check_before_action(self, action_sig: str, screen_sig: str, *, consequential: bool = False) -> LoopCheck:
        if consequential and action_sig in self._uncertain_consequential:
            return LoopCheck(
                blocked=True,
                reason="uncertain_consequential_no_replay",
                next_choice="Observe the screen and confirm with the owner before taking any further action.",
            )

        # Repeated tap on an unchanged control
        unchanged_hits = 0
        for act, before, after in reversed(self._history):
            if act == action_sig and before == after == screen_sig:
                unchanged_hits += 1
            else:
                break
        if unchanged_hits >= self.max_unchanged_taps:
            return LoopCheck(
                blocked=True,
                reason="repeated_tap_unchanged",
                next_choice="Control did not respond. Inspect obstructions, scroll, or pick another control.",
            )

        # Repeated A -> B -> A -> B navigation bounce
        if len(self._history) >= 3:
            last3 = list(self._history)[-3:]
            if (
                last3[0][1] == last3[1][2] == last3[2][1] == screen_sig
                and last3[0][2] == last3[1][1] == last3[2][2]
                and last3[0][1] != last3[0][2]
            ):
                return LoopCheck(
                    blocked=True,
                    reason="navigation_bounce_detected",
                    next_choice="Navigation is oscillating between two screens. Inspect current state and pick a different path.",
                )

        # Duplicate scroll pages
        if action_sig.startswith("swipe:"):
            dup_scrolls = 0
            for act, before, after in reversed(self._history):
                if act == action_sig and before == after:
                    dup_scrolls += 1
                else:
                    break
            if dup_scrolls >= self.max_duplicate_scrolls:
                return LoopCheck(
                    blocked=True,
                    reason="duplicate_scroll_page",
                    next_choice="Scroll reached end of list or stalled. Try searching or reversing direction.",
                )

        return LoopCheck(blocked=False)

    def record_outcome(self, action_sig: str, before_sig: str, after_sig: str, *, uncertain: bool = False, consequential: bool = False) -> None:
        self._history.append((action_sig, before_sig, after_sig))
        if uncertain and consequential:
            self._uncertain_consequential.add(action_sig)


# ---------------------------------------------------------------------------
# Item 26: Capture mode selection and safe switching
# ---------------------------------------------------------------------------

def recommend_capture_mode(*, app: str | None = None, bundle: str | None = None, goal: str | None = None) -> tuple[Literal["video", "still"], str]:
    """Select still capture before camera, recording, and call workflows (Item 26)."""
    if bundle and any(bundle.startswith(p) for p in _SENSOR_BUNDLE_PREFIXES):
        return "still", "sensor_bundle_requires_still"
    for text in (app, goal):
        if text and _SENSOR_APP_RE.search(text):
            return "still", "sensor_workflow_requires_still"
    return "video", "default_mirror_video"


class CaptureModeManager:
    """Manages safe capture mode transitions (release stream -> verify mode -> refresh screen)."""

    def __init__(self, current_mode: Literal["video", "still"] = "video"):
        self.current_mode = current_mode
        self.transitions: list[dict[str, Any]] = []

    async def switch_mode(
        self,
        target_mode: Literal["video", "still"],
        *,
        release_stream,
        open_mode,
        refresh_screen,
    ) -> dict[str, Any]:
        if target_mode == self.current_mode:
            return {"switched": False, "mode": self.current_mode, "sensor_ready": target_mode == "still"}
        t0 = time.monotonic()
        await release_stream()
        verified_mode = await open_mode(target_mode)
        if verified_mode != target_mode:
            raise RuntimeError(f"Capture mode switch failed: expected {target_mode}, got {verified_mode}")
        refreshed = await refresh_screen()
        self.current_mode = target_mode
        rec = {
            "switched": True,
            "mode": target_mode,
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
            "refreshed": refreshed is not None,
            "sensor_note": (
                "Still mode active; verify real photo/audio artifact separately from preview appearance."
                if target_mode == "still"
                else "Mirror video active; camera and microphone are withheld by iOS."
            ),
        }
        self.transitions.append(rec)
        return rec


# ---------------------------------------------------------------------------
# Item 27: Rich privacy-clean receipts
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ActionReceipt:
    op: str
    status: ReceiptStatus
    chosen_source: Literal["ax", "vision", "fused", "none"]
    target: dict[str, Any]
    state_before: dict[str, Any]
    state_after: dict[str, Any]
    stage_ms: dict[str, float]
    reason: str | None = None
    recovery: str | None = None
    outcome: Literal["already_satisfied", "verified", "withheld", "failed", "uncertain"] | None = None
    unverifiable: bool = False
    verify_source: str | None = None

    def to_dict(self) -> dict[str, Any]:
        resolved_outcome = self.outcome
        if resolved_outcome is None:
            resolved_outcome = {
                "withheld": "withheld",
                "verified": "verified",
                "uncertain": "uncertain",
                "dispatched": "verified" if not self.reason else "failed",
            }.get(self.status, "uncertain")
        out: dict[str, Any] = {
            "op": self.op,
            "status": self.status,
            "outcome": resolved_outcome,
            "executed": self.status in ("dispatched", "verified", "uncertain") and resolved_outcome != "already_satisfied",
            "verified": self.status == "verified" or resolved_outcome == "already_satisfied",
            "uncertain": self.status == "uncertain" or resolved_outcome == "uncertain",
            "unverifiable": self.unverifiable,
            "chosen_source": self.chosen_source,
            "target": dict(self.target),
            "state_before": dict(self.state_before),
            "state_after": dict(self.state_after),
            "stage_ms": {k: round(float(v), 1) for k, v in self.stage_ms.items()},
        }
        if self.verify_source:
            out["verify_source"] = self.verify_source
        if self.reason:
            out["reason"] = self.reason
        if self.recovery:
            out["recovery"] = self.recovery
        return out


# ---------------------------------------------------------------------------
# Item 28: Failure isolation (hung AX reader vs single input driver)
# ---------------------------------------------------------------------------

class IsolatedAXReader:
    """Isolates hung/slow AX reads without affecting Stop, Mirror, or HID input (Item 28)."""

    def __init__(self, *, read_timeout_s: float = 4.0, max_consecutive_failures: int = 2):
        self.read_timeout_s = read_timeout_s
        self.max_consecutive_failures = max_consecutive_failures
        self._client: RemoteAXClient | None = None
        self._dump_consumed: bool = False
        self.consecutive_failures = 0
        self.retired_channels = 0
        self.fallback_count = 0
        self.last_error: str | None = None

    async def read_snapshot(
        self,
        rsd,
        *,
        transport: str = "unknown",
        geometry: ScreenGeometry = DEFAULT_GEOMETRY,
        mode: Literal["snapshot", "dump"] = "dump",
        timeout_s: float | None = None,
    ) -> tuple[AXTreeSnapshot | None, str | None]:
        """Bounded AX read. Element reads share a connection; each full dump gets a new one."""
        budget = timeout_s if timeout_s is not None else self.read_timeout_s
        try:
            # iOS sends a tree only to a new subscription. Asking again on the same
            # connection returns nothing until the whole read budget runs out.
            if mode == "dump" and self._dump_consumed:
                await self.retire()
            if self._client is None or not self._client.connected:
                self._client = RemoteAXClient(rsd, transport=transport)
                await asyncio.wait_for(self._client.connect(timeout=min(budget, 3.0)), budget)
                self._dump_consumed = False
            if mode == "dump":
                tree = await asyncio.wait_for(
                    self._client.capture_subscribed_dump(
                        geometry=geometry,
                        timeout=budget,
                        wait_additional_s=0.05,
                    ),
                    budget + 0.35,
                )
                self._dump_consumed = True
            else:
                tree = await asyncio.wait_for(
                    self._client.capture_explicit_snapshot(geometry=geometry, timeout=budget),
                    budget + 0.25,
                )
                self._dump_consumed = True
            self.consecutive_failures = 0
            self.last_error = None
            return tree, None
        except (TimeoutError, RemoteAXError, Exception) as exc:
            self.consecutive_failures += 1
            self.fallback_count += 1
            await self.retire()
            code = exc.code if isinstance(exc, RemoteAXError) else (
                "timed_out" if isinstance(exc, TimeoutError) else type(exc).__name__
            )
            self.last_error = f"{code}: {exc}"
            return None, code

    async def read_element_state(
        self,
        rsd,
        node: AXNode,
        *,
        transport: str = "unknown",
        timeout_s: float = 1.2,
    ) -> tuple[AXNode | None, str | None]:
        """Single-RTT refresh of one AX element's attributes (value, label, frame, state)."""
        if node.translation is None:
            return None, "missing_translation_token"
        try:
            if self._client is None or not self._client.connected:
                self._client = RemoteAXClient(rsd, transport=transport)
                await asyncio.wait_for(self._client.connect(timeout=min(timeout_s, 1.5)), timeout_s)
            fresh = await asyncio.wait_for(
                self._client.read_element_state(node, timeout=timeout_s),
                timeout_s + 0.15,
            )
            return fresh, None
        except Exception as exc:
            await self.retire()
            code = exc.code if isinstance(exc, RemoteAXError) else (
                "timed_out" if isinstance(exc, TimeoutError) else type(exc).__name__
            )
            return None, code

    async def revalidate(
        self,
        rsd,
        node: AXNode,
        *,
        transport: str = "unknown",
        geometry: ScreenGeometry = DEFAULT_GEOMETRY,
        timeout_s: float = 2.0,
    ) -> tuple[bool, str, AXNode | None]:
        try:
            if self._client is None or not self._client.connected:
                self._client = RemoteAXClient(rsd, transport=transport)
                await asyncio.wait_for(self._client.connect(timeout=min(timeout_s, 2.0)), timeout_s)
            return await asyncio.wait_for(
                self._client.revalidate_element(node, geometry=geometry, timeout=timeout_s),
                timeout_s + 0.2,
            )
        except Exception as exc:
            await self.retire()
            return False, (exc.code if isinstance(exc, RemoteAXError) else "revalidation_failed"), None

    def mark_input(self) -> None:
        if self._client is not None:
            self._client.mark_input()

    async def retire(self) -> None:
        if self._client is not None:
            client, self._client = self._client, None
            self._dump_consumed = False
            self.retired_channels += 1
            try:
                await asyncio.wait_for(client.close(fast=True), 0.75)
            except TypeError:
                try:
                    await asyncio.wait_for(client.close(), 0.75)
                except Exception:
                    pass
            except Exception:
                pass


class SingleInputDriverGuard:
    """Guarantees a timed-out touch is NEVER resent through a second input driver (Item 28)."""

    def __init__(self, primary_driver: str = "hid"):
        self.primary_driver = primary_driver
        self._uncertain_touch_pending = False
        self._last_touch_driver: str | None = None

    def begin_touch(self, driver: str) -> None:
        if self._uncertain_touch_pending:
            raise RuntimeError(
                "Previous touch timed out with uncertain outcome; observe and reconcile before sending any new touch."
            )
        if driver != self.primary_driver:
            raise RuntimeError(
                f"Input driver mismatch: session owns {self.primary_driver!r}, refusing {driver!r}."
            )
        self._last_touch_driver = driver

    @property
    def uncertain_touch_pending(self) -> bool:
        return self._uncertain_touch_pending

    def mark_touch_uncertain(self) -> None:
        self._uncertain_touch_pending = True

    def reconcile_after_observation(self) -> None:
        self._uncertain_touch_pending = False

    @property
    def uncertain_pending(self) -> bool:
        return self._uncertain_touch_pending


class LiveAXManager:
    """Manages a persistent AX notification subscription feeding a WorldModel, with polling fallback."""

    def __init__(
        self,
        reader: IsolatedAXReader | None = None,
        *,
        stale_subscription_ms: float | None = None,
        quiet_subscription_ms: float | None = None,
        post_input_settle_ms: float = 300.0,
    ):
        self.reader = reader or IsolatedAXReader()
        # Agents usually take 3 to 6 s between calls. A quiet subscribed screen stays valid until
        # iOS pushes a change or Kestrel sends input, so the cache window has to cover that gap.
        explicit_stale = stale_subscription_ms is not None
        if stale_subscription_ms is None:
            try:
                stale_subscription_ms = float(os.getenv("KESTREL_LIVE_AX_STALE_MS", "5000"))
            except ValueError:
                stale_subscription_ms = 5000.0
        self.stale_subscription_ms = stale_subscription_ms
        if quiet_subscription_ms is None:
            if explicit_stale:
                quiet_subscription_ms = stale_subscription_ms
            else:
                try:
                    quiet_subscription_ms = float(os.getenv("KESTREL_LIVE_AX_QUIET_MS", "15000"))
                except ValueError:
                    quiet_subscription_ms = 15000.0
        self.quiet_subscription_ms = max(self.stale_subscription_ms, quiet_subscription_ms)
        # A pushed dump can describe the screen from just before an input yet arrive just after it.
        # WorldModel stamps trees with the generation current at arrival, so ignore early pushes.
        self.post_input_settle_ms = post_input_settle_ms
        self._sub_client: RemoteAXClient | None = None
        self._world = None
        self.subscription_failures = 0
        self.last_input_ns = 0
        self.served_from_subscription = 0
        self.polled = 0
        self.last_decision: str | None = None
        self._tree_ready = asyncio.Event()
        self._prefer_dump_bundles: set[str] = set()
        # Returns the newest video frame. Set by the session.
        self.picture = None
        self._pictured: tuple[int, Any] = (0, None)
        self._disproved_ns = 0

    @property
    def subscription_active(self) -> bool:
        return bool(self._sub_client is not None and self._sub_client.subscription_active)

    @property
    def notification_count(self) -> int:
        return self._sub_client.notification_count if self._sub_client is not None else 0

    async def start(self, rsd, world, *, transport: str = "unknown", geometry: ScreenGeometry = DEFAULT_GEOMETRY) -> bool:
        """Start a dedicated subscribed AX stream pushing updates into `world`. Falls back cleanly."""
        self._world = world
        if self.subscription_active:
            return True
        try:
            client = RemoteAXClient(rsd, transport=transport)
            await asyncio.wait_for(client.connect(timeout=2.5), 3.0)

            def received(tree):
                self._remember_picture(tree)
                world.ingest_ax(tree, mode="live_subscription")
                self._tree_ready.set()

            client.start_subscription(received, geometry=geometry)
            self._sub_client = client
            return True
        except Exception as exc:
            self._tree_ready.set()
            self.subscription_failures += 1
            world.record_source_failure("ax", f"subscription_start_failed:{type(exc).__name__}")
            return False

    def _remember_picture(self, tree) -> None:
        """Keep the frame on screen when a tree arrived, to tell later if it still fits."""
        self._pictured = (tree.arrived_ns, self._frame_now())

    def distrust(self, world) -> None:
        """A live check contradicted the latest tree. Never serve it again."""
        self._disproved_ns = getattr(world.latest_ax, "arrived_ns", 0) or 0

    def disproved(self, arrived_ns: int) -> bool:
        return bool(arrived_ns) and arrived_ns == self._disproved_ns

    def _frame_now(self):
        try:
            return self.picture() if self.picture is not None else None
        except Exception:
            return None

    def picture_moved_on(self, world) -> bool:
        """True when the screen no longer looks as it did when the latest tree arrived.

        A page can finish loading after its tree arrived, and iOS doesn't always push again.
        The screen is then perfectly still, but the tree describes the page before it.
        """
        tree = world.latest_ax
        arrived, before = self._pictured
        if tree is None or before is None or tree.arrived_ns != arrived:
            return False
        frame = self._frame_now()
        if frame is None or frame is before:
            return False
        try:
            then, now = before.thumb, frame.thumb
        except Exception:
            return False
        if now.size != then.size:
            return True
        geom = world.geometry
        top = geom.status_bar_height + 4
        # Bands, so a new page under an unchanged header still counts.
        step = max(1, (geom.height - top) // 4)
        bands = [(0, y, geom.width, min(geom.height, y + step)) for y in range(top, geom.height - 16, step)]
        return region_p90_diff(then, now, bands, geometry=geom) > 8

    def prefer_dump(self, bundle_id: str | None) -> None:
        if bundle_id:
            self._prefer_dump_bundles.add(bundle_id)

    def mark_input(self) -> None:
        self.last_input_ns = time.monotonic_ns()
        self._tree_ready.clear()
        self.reader.mark_input()
        if self._sub_client is not None:
            self._sub_client.mark_input()

    def _cache_refusal(self, world) -> str | None:
        """Why the latest subscribed tree cannot stand in for a fresh read, or None if it can."""
        if not self.subscription_active:
            return "subscription_inactive"
        tree = world.latest_ax
        ax_obs = world.observation("ax")
        if tree is None or ax_obs is None or not ax_obs.valid:
            return "no_tree"
        if not str(getattr(tree, "mode", "")).startswith("subscribed"):
            return "not_subscribed_tree"
        if not any(not n.is_application and n.visible is not False for n in tree.nodes):
            return "empty_tree"
        if self.disproved(tree.arrived_ns):
            return "tree_disproved"
        if ax_obs.input_generation != world.input_generation:
            return "input_since_tree"
        arrived = getattr(tree, "arrived_ns", 0) or ax_obs.observed_at_ns
        if self.last_input_ns and arrived < self.last_input_ns + self.post_input_settle_ms * 1e6:
            return "tree_within_input_settle"
        if ax_obs.age_ms() > self.stale_subscription_ms:
            vis = getattr(world, "visual_state", None)
            quiet_ok = (
                ax_obs.age_ms() <= self.quiet_subscription_ms
                and vis is not None
                and vis.input_generation == world.input_generation
                and vis.stable
                and vis.motion_p90 <= 4
                and getattr(vis, "top_banner_p90", 0) <= 8
            )
            if not quiet_ok:
                return "tree_too_old"
            if self.picture_moved_on(world):
                return "picture_changed_since_tree"
        return None

    def telemetry(self) -> dict[str, Any]:
        client = self._sub_client
        last_push = getattr(client, "last_notification_ns", 0) if client is not None else 0
        return {
            "subscription_active": self.subscription_active,
            "notifications": self.notification_count,
            "unsolicited": getattr(client, "unsolicited_count", 0) if client is not None else 0,
            "subscription_failures": self.subscription_failures,
            "last_push_age_ms": round((time.monotonic_ns() - last_push) / 1e6) if last_push else None,
            "served_from_subscription": self.served_from_subscription,
            "polled": self.polled,
            "last_decision": self.last_decision,
            "stale_after_ms": self.stale_subscription_ms,
        }

    async def get_fresh_tree(
        self,
        rsd,
        world,
        *,
        transport: str = "unknown",
        geometry: ScreenGeometry = DEFAULT_GEOMETRY,
        mode: Literal["snapshot", "dump"] = "dump",
        timeout_s: float | None = None,
        after_ns: int | None = None,
    ) -> tuple[AXTreeSnapshot | None, str | None]:
        """Return a fresh subscribed AX tree if current, else retrigger on one persistent reader."""
        # Let the subscription connect before opening a competing AX channel.
        # Concurrent requests can delay the initial dump past both timeouts.
        if self._world is None:
            await asyncio.sleep(0)
        raw_budget = timeout_s if timeout_s is not None else getattr(self.reader, "read_timeout_s", 4.0)
        total_budget = float(raw_budget) if isinstance(raw_budget, (int, float)) else 4.0
        deadline = time.monotonic() + max(0.5, total_budget)

        refusal = self._cache_refusal(world)
        # Wait for the initial subscription push on session start; after input, iOS emits
        # incremental notifications rather than full tree dumps, so poll immediately instead of stalling.
        if (
            refusal
            and self._world is world
            and not self._tree_ready.is_set()
            and (self.subscription_active or not self.subscription_failures)
            and self.notification_count == 0
        ):
            grace = min(1.2, max(0.1, (deadline - time.monotonic()) * 0.4))
            try:
                await asyncio.wait_for(self._tree_ready.wait(), grace)
            except TimeoutError:
                pass
            refusal = self._cache_refusal(world)
        if after_ns is not None and refusal is None:
            if world.latest_ax.arrived_ns <= after_ns or world.latest_ax.truncated:
                refusal = "incomplete_field_snapshot"
        if refusal is None:
            self.served_from_subscription += 1
            self.last_decision = "subscription"
            return world.latest_ax, None

        bundle_hint = None
        if getattr(world, "snapshot", None) is not None:
            bundle_hint = world.snapshot.app.get("bundle_id")
        if not bundle_hint:
            bundle_hint = getattr(world, "_expected_bundle", None)
        if mode == "snapshot" and bundle_hint and bundle_hint in self._prefer_dump_bundles:
            mode = "dump"

        self.polled += 1
        self.last_decision = f"poll:{refusal}"
        first_budget = (
            min(2.2, max(0.8, deadline - time.monotonic()))
            if mode == "snapshot"
            else max(1.5, deadline - time.monotonic())
        )
        tree, err = await self.reader.read_snapshot(
            rsd,
            transport=transport,
            geometry=geometry,
            mode=mode,
            timeout_s=first_budget if timeout_s is None else min(timeout_s, first_budget),
        )
        # The fixed foreground probe can land in blank space. A full tree may
        # already have arrived on the independent subscription during the poll.
        empty = tree is not None and not any(not n.is_application and n.visible is not False for n in tree.nodes)
        tree_bundle = (tree.apps[0].bundle_id if tree is not None and tree.apps else None) or bundle_hint
        if mode == "snapshot" and (err in ("no_ax_hit", "timed_out") or empty):
            reason = err or "empty_tree"
            if tree_bundle:
                self._prefer_dump_bundles.add(tree_bundle)
            if self._cache_refusal(world) is None:
                self.served_from_subscription += 1
                self.last_decision = f"subscription_after:{reason}"
                return world.latest_ax, None
            if empty:
                await self.reader.retire()
            self.last_decision = f"dump_after:{reason}"
            self.polled += 1
            rem_budget = max(1.5, deadline - time.monotonic())
            tree, err = await self.reader.read_snapshot(
                rsd,
                transport=transport,
                geometry=geometry,
                mode="dump",
                timeout_s=rem_budget if timeout_s is None else min(timeout_s, rem_budget),
            )
            mode = "dump"
            if tree is not None and tree.apps and tree.apps[0].bundle_id:
                self._prefer_dump_bundles.add(tree.apps[0].bundle_id)
            if err == "timed_out" and self._cache_refusal(world) is None:
                self.served_from_subscription += 1
                self.last_decision = f"subscription_after:{reason}"
                return world.latest_ax, None
        elif mode == "snapshot" and tree is not None and tree.truncated and tree_bundle:
            self._prefer_dump_bundles.add(tree_bundle)
        if tree is None and err == "timed_out" and self.subscription_active:
            latest = world.latest_ax
            ax_obs = world.observation("ax")
            if (
                latest is not None
                and ax_obs is not None
                and ax_obs.valid
                and ax_obs.input_generation == world.input_generation
                and any(not n.is_application and n.visible is not False for n in latest.nodes)
                and (after_ns is None or latest.arrived_ns > after_ns)
            ):
                self.served_from_subscription += 1
                self.last_decision = "subscription_stale_fallback"
                return latest, None
        if tree is not None:
            self._remember_picture(tree)
            world.ingest_ax(tree, mode=f"polling:{mode}", rebuild_snapshot=False)
        elif err:
            world.record_source_failure("ax", err)
        return tree, err

    async def stop(self) -> None:
        client, self._sub_client = self._sub_client, None
        if client is not None:
            try:
                await asyncio.wait_for(client.close(), 1.5)
            except Exception:
                pass
        await self.reader.retire()
