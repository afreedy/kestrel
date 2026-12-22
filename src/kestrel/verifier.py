"""Independent verification router with strict typed postconditions and 5-state outcomes.

Separates how an action is verified from how it was executed:
  - Verification channels: ax_state > app_state > ocr > pixel > unverifiable
  - Strict typed operators (exact equality by default; substring only when explicit)
  - Logical target identity tracking across pre- and post-action snapshots
  - 5-state outcomes: already_satisfied | verified | withheld | failed | uncertain
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from .screen import region_p90_diff
from .snapshot import ControlNode, ScreenSnapshot
from .world_model import WorldModel

OutcomeStatus = Literal["already_satisfied", "verified", "withheld", "failed", "uncertain"]
VerifyChannel = Literal["ax_state", "app_state", "ocr", "pixel", "none"]

_TRUE_VALUES = frozenset({"1", "on", "true", "yes", "enabled", "checked"})
_FALSE_VALUES = frozenset({"0", "off", "false", "no", "disabled", "unchecked"})


def parse_checked_state(control: ControlNode) -> bool | None:
    """Strictly parse a switch/checkbox/radio checked state without guessing."""
    if control.value is not None:
        v = control.value.strip().casefold()
        if v in _TRUE_VALUES:
            return True
        if v in _FALSE_VALUES:
            return False
    if control.role in ("checkbox", "radio") and control.selected is not None:
        return control.selected
    return None


def control_logical_id(control: ControlNode) -> tuple[Any, ...]:
    """Stable identity for tracking the same logical control across snapshots."""
    ax_tok = control.ax_node.element_data_token if control.ax_node is not None else None
    return (
        control.role,
        control.identifier,
        control.label,
        control.row_context,
        control.sheet_context,
        ax_tok,
    )


def match_same_control(target: ControlNode, snapshot: ScreenSnapshot) -> ControlNode | None:
    """Locate the exact same logical control in a later snapshot without relying on numeric ref."""
    if snapshot.observation_id == target.ref.split(":", 1)[0]:
        direct = snapshot.get(target.ref)
        if direct is not None:
            return direct

    target_tok = target.ax_node.element_data_token if target.ax_node is not None else None
    candidates: list[tuple[int, float, ControlNode]] = []
    t_center = target.center

    for cand in snapshot.controls:
        if cand.role != target.role:
            continue
        if cand.visible is False:
            continue
        score = 0
        cand_tok = cand.ax_node.element_data_token if cand.ax_node is not None else None
        if target_tok is not None and cand_tok is not None:
            if cand_tok == target_tok:
                score += 20
            else:
                continue
        if target.identifier and cand.identifier:
            if cand.identifier == target.identifier:
                score += 10
            else:
                continue
        if target.label and cand.label:
            if cand.label == target.label:
                score += 8
            else:
                continue
        elif target.label and not cand.label:
            continue
        if target.row_context and cand.row_context:
            if cand.row_context == target.row_context:
                score += 6
            else:
                continue
        if target.sheet_context and cand.sheet_context == target.sheet_context:
            score += 3
        if score == 0:
            continue
        dist = 0.0
        if t_center is not None and cand.center is not None:
            dist = ((t_center[0] - cand.center[0]) ** 2 + (t_center[1] - cand.center[1]) ** 2) ** 0.5
        candidates.append((score, dist, cand))

    if not candidates:
        return None
    candidates.sort(key=lambda item: (-item[0], item[1]))
    if len(candidates) == 1:
        return candidates[0][2]
    # Unique winner by score or clear geometric proximity when same label appears in list rows
    if candidates[0][0] > candidates[1][0]:
        return candidates[0][2]
    if candidates[0][1] <= 24.0 and candidates[1][1] > candidates[0][1] + 40.0:
        return candidates[0][2]
    return None


@dataclass(frozen=True)
class TypedCondition:
    """Typed precondition or postcondition with explicit matching semantics."""

    checked: bool | None = None
    value_equals: str | None = None
    value_contains: str | None = None
    value_empty: bool | None = None
    enabled: bool | None = None
    selected: bool | None = None
    focused: bool | None = None
    visible: bool | None = None
    role: str | None = None
    label_equals: str | None = None
    label_contains: str | None = None
    identifier: str | None = None
    ref: str | None = None
    absent: str | None = None
    modal_state: str | None = None
    bundle_id: str | None = None
    pixel_changed: bool | None = None
    allow_unverifiable: bool = False

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | str | None) -> TypedCondition | None:
        if raw is None:
            return None
        if isinstance(raw, TypedCondition):
            return raw
        if isinstance(raw, str):
            return cls(label_contains=raw.strip())
        if not isinstance(raw, dict):
            raise ValueError("Condition must be a string or object")
        # Map `value` strictly to `value_equals` (fixing the substring bug!)
        val_eq = raw.get("value_equals")
        if val_eq is None and "value" in raw:
            val_eq = str(raw["value"])
        lbl_eq = raw.get("label_equals")
        lbl_contains = raw.get("label_contains")
        if lbl_eq is None and lbl_contains is None and "label" in raw:
            lbl_contains = str(raw["label"])
        return cls(
            checked=raw.get("checked"),
            value_equals=val_eq,
            value_contains=raw.get("value_contains"),
            value_empty=raw.get("value_empty"),
            enabled=raw.get("enabled"),
            selected=raw.get("selected"),
            focused=raw.get("focused"),
            visible=raw.get("visible"),
            role=raw.get("role"),
            label_equals=lbl_eq,
            label_contains=lbl_contains,
            identifier=raw.get("identifier"),
            ref=raw.get("ref"),
            absent=raw.get("absent"),
            modal_state=raw.get("modal_state"),
            bundle_id=raw.get("bundle_id"),
            pixel_changed=raw.get("pixel_changed"),
            allow_unverifiable=bool(raw.get("allow_unverifiable", False)),
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k in (
            "checked",
            "value_equals",
            "value_contains",
            "value_empty",
            "enabled",
            "selected",
            "focused",
            "visible",
            "role",
            "label_equals",
            "label_contains",
            "identifier",
            "ref",
            "absent",
            "modal_state",
            "bundle_id",
            "pixel_changed",
        ):
            v = getattr(self, k)
            if v is not None:
                out[k] = v
        if self.allow_unverifiable:
            out["allow_unverifiable"] = True
        return out


@dataclass(frozen=True)
class VerificationResult:
    """Outcome of evaluating a condition against the world model."""

    met: bool
    outcome: OutcomeStatus
    channel: VerifyChannel
    confidence: float
    unverifiable: bool = False
    matched_ref: str | None = None
    reason: str | None = None
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "met": self.met,
            "outcome": self.outcome,
            "source": self.channel,
            "confidence": round(self.confidence, 2),
            "unverifiable": self.unverifiable,
        }
        if self.matched_ref:
            out["matched_ref"] = self.matched_ref
        if self.reason:
            out["reason"] = self.reason
        if self.evidence:
            out["evidence"] = dict(self.evidence)
        return out


def _control_matches_condition(ctrl: ControlNode, cond: TypedCondition) -> tuple[bool, str | None]:
    if cond.visible is not None:
        if ctrl.visible is not cond.visible:
            return False, f"visible_mismatch:expected={cond.visible},actual={ctrl.visible}"
    elif ctrl.visible is False:
        return False, "control_not_visible"

    if cond.ref is not None and ctrl.ref != cond.ref:
        return False, f"ref_mismatch:expected={cond.ref},actual={ctrl.ref}"
    if cond.role is not None and ctrl.role.casefold() != cond.role.casefold():
        return False, f"role_mismatch:expected={cond.role},actual={ctrl.role}"
    if cond.identifier is not None and (ctrl.identifier or "") != cond.identifier:
        return False, f"identifier_mismatch:expected={cond.identifier},actual={ctrl.identifier}"
    if cond.label_equals is not None:
        if (ctrl.label or "").strip().casefold() != cond.label_equals.strip().casefold():
            return False, f"label_equals_mismatch:expected={cond.label_equals!r},actual={ctrl.label!r}"
    if cond.label_contains is not None:
        needle = cond.label_contains.strip().casefold()
        haystacks = [t.casefold() for t in (ctrl.label, ctrl.value, ctrl.placeholder) if t]
        if not any(needle in h for h in haystacks):
            return False, f"label_contains_mismatch:expected={cond.label_contains!r}"
    if cond.checked is not None:
        actual_checked = parse_checked_state(ctrl)
        if actual_checked is None:
            return False, "checked_state_unknown"
        if actual_checked is not cond.checked:
            return False, f"checked_mismatch:expected={cond.checked},actual={actual_checked}"
    if cond.value_equals is not None:
        # Strict exact equality! "10" MUST NOT match "100".
        if ctrl.value is None or ctrl.value != cond.value_equals:
            return False, f"value_equals_mismatch:expected={cond.value_equals!r},actual={ctrl.value!r}"
    if cond.value_contains is not None:
        if ctrl.value is None or cond.value_contains not in ctrl.value:
            return False, f"value_contains_mismatch:expected={cond.value_contains!r},actual={ctrl.value!r}"
    if cond.value_empty is not None:
        is_empty = ctrl.value is None or ctrl.value.strip() == "" or ctrl.value_matches_placeholder
        if is_empty is not cond.value_empty:
            return False, f"value_empty_mismatch:expected={cond.value_empty},actual={is_empty}"
    if cond.enabled is not None and ctrl.enabled is not cond.enabled:
        return False, f"enabled_mismatch:expected={cond.enabled},actual={ctrl.enabled}"
    if cond.selected is not None and ctrl.selected is not cond.selected:
        return False, f"selected_mismatch:expected={cond.selected},actual={ctrl.selected}"
    if cond.focused is not None and ctrl.focused is not cond.focused:
        return False, f"focused_mismatch:expected={cond.focused},actual={ctrl.focused}"
    return True, None


class VerifyRouter:
    """Chooses the best independent verification channel from the WorldModel."""

    def evaluate(
        self,
        condition: TypedCondition | dict[str, Any] | str | None,
        world: WorldModel,
        *,
        target_control: ControlNode | None = None,
        before_screen: Any | None = None,
        preferred_channel: VerifyChannel | None = None,
    ) -> VerificationResult:
        cond = TypedCondition.from_dict(condition)
        if cond is None:
            return VerificationResult(
                met=True,
                outcome="verified",
                channel="none",
                confidence=1.0,
                reason="no_postcondition_requested",
            )

        snap = world.snapshot
        screen = world.latest_screen

        # 1. App-level checks (bundle_id, modal_state)
        if cond.bundle_id is not None:
            actual_bundle = snap.app.get("bundle_id") if snap is not None else None
            if actual_bundle != cond.bundle_id:
                return VerificationResult(
                    met=False,
                    outcome="failed" if actual_bundle is not None else "uncertain",
                    channel="app_state",
                    confidence=0.95 if actual_bundle is not None else 0.2,
                    reason=f"bundle_mismatch:expected={cond.bundle_id},actual={actual_bundle}",
                    evidence={"bundle_id": actual_bundle},
                )
            if not any(
                getattr(cond, k) is not None
                for k in ("checked", "value_equals", "value_contains", "value_empty", "enabled", "selected", "focused", "role", "label_equals", "label_contains", "identifier", "ref", "absent", "modal_state", "pixel_changed")
            ):
                return VerificationResult(
                    met=True,
                    outcome="verified",
                    channel="app_state",
                    confidence=0.98,
                    evidence={"bundle_id": actual_bundle},
                )

        if cond.modal_state is not None:
            actual_modal = snap.modal_state if snap is not None else None
            if actual_modal != cond.modal_state:
                return VerificationResult(
                    met=False,
                    outcome="failed",
                    channel="ax_state" if snap and "ax" in snap.sources_used else "ocr",
                    confidence=0.9,
                    reason=f"modal_state_mismatch:expected={cond.modal_state},actual={actual_modal}",
                    evidence={"modal_state": actual_modal},
                )
            if not any(
                getattr(cond, k) is not None
                for k in ("checked", "value_equals", "value_contains", "value_empty", "enabled", "selected", "focused", "role", "label_equals", "label_contains", "identifier", "ref", "absent", "pixel_changed")
            ):
                return VerificationResult(
                    met=True,
                    outcome="verified",
                    channel="ax_state" if snap and "ax" in snap.sources_used else "ocr",
                    confidence=0.95,
                    evidence={"modal_state": actual_modal},
                )

        # 2. Pixel change verification (for canvas/games like Krillion)
        if cond.pixel_changed is True:
            before_thumb = getattr(before_screen, "thumb", None)
            after_thumb = getattr(screen, "thumb", None)
            if before_thumb is not None and after_thumb is not None:
                y0 = world.geometry.status_bar_height + 4
                diff = region_p90_diff(
                    before_thumb,
                    after_thumb,
                    [(0, y0, world.geometry.width, world.geometry.height)],
                    geometry=world.geometry,
                )
                changed = diff >= 6
                return VerificationResult(
                    met=changed,
                    outcome="verified" if changed else "failed",
                    channel="pixel",
                    confidence=0.85,
                    reason=None if changed else f"pixel_unchanged:p90={diff}",
                    evidence={"p90_diff": diff},
                )
            if cond.allow_unverifiable or preferred_channel == "none":
                return VerificationResult(
                    met=False,
                    outcome="uncertain",
                    channel="none",
                    confidence=0.0,
                    unverifiable=True,
                    reason="unverifiable_canvas_no_frames",
                )
            return VerificationResult(
                met=False,
                outcome="uncertain",
                channel="pixel",
                confidence=0.0,
                reason="missing_frame_for_pixel_diff",
            )

        # 3. Absence check
        if cond.absent is not None:
            needle = cond.absent.strip().casefold()
            has_ax = snap is not None and "ax" in snap.sources_used and any(c.visible is not False for c in snap.controls)
            has_ocr = screen is not None and bool(getattr(screen, "lines", None))
            if not has_ax and not has_ocr:
                return VerificationResult(
                    met=False,
                    outcome="uncertain",
                    channel="none",
                    confidence=0.0,
                    unverifiable=True,
                    reason="unreadable_screen_cannot_confirm_absent",
                )
            if snap is not None:
                for c in snap.controls:
                    if c.visible is False:
                        continue
                    if c.role.casefold() == needle or (c.label and needle in c.label.casefold()):
                        return VerificationResult(
                            met=False,
                            outcome="failed",
                            channel="ax_state" if c.source in ("ax", "fused") else "ocr",
                            confidence=0.95 if c.source in ("ax", "fused") else 0.8,
                            matched_ref=c.ref,
                            reason=f"expected_absent_still_present:{cond.absent}",
                        )
            if screen is not None and hasattr(screen, "text") and needle in screen.text().casefold():
                return VerificationResult(
                    met=False,
                    outcome="failed",
                    channel="ocr",
                    confidence=0.8,
                    reason=f"expected_absent_still_present:{cond.absent}",
                )
            channel: VerifyChannel = "ax_state" if has_ax else "ocr"
            return VerificationResult(
                met=True,
                outcome="verified",
                channel=channel,
                confidence=0.95 if has_ax else 0.8,
                evidence={"absent_confirmed": cond.absent},
            )

        # 4. Target-specific control state check (highest precision: verify the SAME logical control!)
        if target_control is not None and snap is not None:
            same = match_same_control(target_control, snap)
            if same is None:
                # If the control disappeared completely and condition wasn't `visible=False`,
                # we cannot claim it matched.
                if cond.visible is False:
                    return VerificationResult(
                        met=True,
                        outcome="verified",
                        channel="ax_state" if "ax" in snap.sources_used else "ocr",
                        confidence=0.9,
                        evidence={"control_absent": True},
                    )
                return VerificationResult(
                    met=False,
                    outcome="uncertain",
                    channel="ax_state" if "ax" in snap.sources_used else "ocr",
                    confidence=0.2,
                    reason="target_control_not_reidentified",
                )
            ok, reason = _control_matches_condition(same, cond)
            ch: VerifyChannel = "ax_state" if same.source in ("ax", "fused") else "ocr"
            if ok:
                ev: dict[str, Any] = {
                    "ref": same.ref,
                    "role": same.role,
                    "label": same.label,
                    "value": same.value if not same.redacted else "[redacted]",
                }
                checked_val = parse_checked_state(same)
                if checked_val is not None:
                    ev["checked"] = checked_val
                if same.selected is not None:
                    ev["selected"] = same.selected
                return VerificationResult(
                    met=True,
                    outcome="verified",
                    channel=ch,
                    confidence=0.98 if ch == "ax_state" else 0.82,
                    matched_ref=same.ref,
                    evidence=ev,
                )
            # Distinguish missing state info (uncertain) from proven wrong value (failed)
            outcome: OutcomeStatus = "uncertain" if reason == "checked_state_unknown" else "failed"
            return VerificationResult(
                met=False,
                outcome=outcome,
                channel=ch,
                confidence=0.95 if outcome == "failed" and ch == "ax_state" else 0.3,
                matched_ref=same.ref,
                reason=reason,
                evidence={
                    "ref": same.ref,
                    "role": same.role,
                    "label": same.label,
                    "value": same.value if not same.redacted else "[redacted]",
                    "checked": parse_checked_state(same),
                },
            )

        # 5. General screen-wide semantic control check (AX-first, then OCR)
        has_ax_controls = snap is not None and any(c.source in ("ax", "fused") for c in snap.controls)
        if snap is not None:
            for c in snap.controls:
                if c.role == "application":
                    continue
                ok, _ = _control_matches_condition(c, cond)
                if ok:
                    ch = "ax_state" if c.source in ("ax", "fused") else "ocr"
                    return VerificationResult(
                        met=True,
                        outcome="verified",
                        channel=ch,
                        confidence=0.96 if ch == "ax_state" else 0.82,
                        matched_ref=c.ref,
                        evidence={"ref": c.ref, "role": c.role, "label": c.label},
                    )

        # 6. OCR text fallback for plain label_contains / value_equals when AX doesn't cover the screen
        if screen is not None and hasattr(screen, "lines"):
            lines = getattr(screen, "lines", ())
            if cond.label_contains and not any(
                getattr(cond, k) is not None for k in ("checked", "value_equals", "role", "enabled", "selected", "focused")
            ):
                needle = cond.label_contains.strip().casefold()
                if any(needle in l.text.casefold() for l in lines):
                    return VerificationResult(
                        met=True,
                        outcome="verified",
                        channel="ocr",
                        confidence=0.8,
                        evidence={"matched_text": cond.label_contains},
                    )
            if cond.label_equals and not any(
                getattr(cond, k) is not None for k in ("checked", "value_equals", "role", "enabled", "selected", "focused")
            ):
                needle = cond.label_equals.strip().casefold()
                if any(l.text.strip().casefold() == needle for l in lines):
                    return VerificationResult(
                        met=True,
                        outcome="verified",
                        channel="ocr",
                        confidence=0.85,
                        evidence={"matched_text": cond.label_equals},
                    )

        # 7. Unverifiable screen (canvas / game with no AX controls and no OCR text)
        no_ax = not has_ax_controls
        no_ocr = screen is None or not getattr(screen, "lines", ())
        if (no_ax and no_ocr) or (cond.allow_unverifiable and no_ax):
            return VerificationResult(
                met=False,
                outcome="uncertain",
                channel="none",
                confidence=0.0,
                unverifiable=True,
                reason="unverifiable_screen_no_ax_or_text",
            )

        return VerificationResult(
            met=False,
            outcome="failed",
            channel="ax_state" if has_ax_controls else "ocr",
            confidence=0.9 if has_ax_controls else 0.75,
            reason=f"unmet_condition:{cond.to_dict()}",
        )
