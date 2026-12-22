"""Hybrid structural + visual precondition guards and unique target resolution.

Combines:
  - Structural identity guard (ignores status-bar clock ticks)
  - Visual interruption / overlay guard (catches sheets/alerts missing from single-app AX)
  - Multi-source freshness and disagreement check
  - Unique target resolution with ambiguity blocking
  - Typed precondition evaluation and already-satisfied short-circuit
  - Consequential control protection
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from .config import needs_review
from .geometry import DEFAULT_GEOMETRY, ScreenGeometry
from .keyboard_hid import sensitive_field
from .snapshot import ControlNode, ScreenSnapshot
from .targeting import SemanticMatch, SemanticMiss, SemanticQuery, overlapping_lines, resolve_semantic_target
from .verifier import TypedCondition, VerifyRouter, match_same_control, parse_checked_state
from .world_model import PerceptionSource, WorldModel

GuardStatus = Literal["ok", "already_satisfied", "withheld", "refresh_required"]

# AX and the video frame disagree about the target. Usually the frame lags a transition AX already
# reports, so one fresh observation with OCR resolves it. A persisting conflict still withholds.
DISAGREEMENT_REASONS = frozenset({"source_disagreement", "ax_vision_text_mismatch"})


@dataclass(frozen=True)
class GuardDecision:
    status: GuardStatus
    reason: str | None = None
    control: ControlNode | None = None
    point: tuple[int, int] | None = None
    refresh_sources: tuple[PerceptionSource, ...] = ()
    alternatives: tuple[dict[str, Any], ...] = ()
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def allowed(self) -> bool:
        return self.status == "ok"

    @property
    def already_satisfied(self) -> bool:
        return self.status == "already_satisfied"

    @property
    def withheld(self) -> bool:
        return self.status == "withheld"


def is_in_status_bar(box: tuple[float, float, float, float] | None, geometry: ScreenGeometry = DEFAULT_GEOMETRY) -> bool:
    if box is None:
        return False
    return box[3] <= geometry.status_bar_height + 4


def check_structural_guard(
    expected: ControlNode,
    current_snapshot: ScreenSnapshot,
    *,
    max_center_drift_pt: float = 28.0,
) -> tuple[bool, str | None, ControlNode | None]:
    """Verify the target control is still the same logical control at a compatible frame.

    Status-bar updates (clock ticks, signal icons) never trip this guard.
    """
    matched = match_same_control(expected, current_snapshot)
    if matched is None:
        return False, "structural_target_missing", None
    if matched.visible is False or matched.visible_bounds is None:
        return False, "structural_target_hidden", matched
    if matched.enabled is False:
        return False, "target_disabled", matched
    if expected.center is not None and matched.center is not None:
        dx = abs(expected.center[0] - matched.center[0])
        dy = abs(expected.center[1] - matched.center[1])
        if (dx * dx + dy * dy) ** 0.5 > max_center_drift_pt:
            return False, "structural_target_moved", matched
    return True, None, matched


def find_matching_controls(
    selector: dict[str, Any],
    snapshot: ScreenSnapshot,
    *,
    geometry: ScreenGeometry | None = None,
) -> list[ControlNode]:
    """Return all visible controls matching a typed selector (role, label, checked, enabled, within, etc.)."""
    geom = geometry or snapshot.geometry
    role = selector.get("role")
    label = selector.get("label")
    exact_label = selector.get("exact_label")
    identifier = selector.get("identifier")
    within = selector.get("within")
    want_checked = selector.get("checked")
    want_enabled = selector.get("enabled")
    want_selected = selector.get("selected")
    want_focused = selector.get("focused")
    region = selector.get("region")

    role_f = role.strip().casefold() if isinstance(role, str) else None
    label_f = label.strip().casefold() if isinstance(label, str) else None
    exact_f = exact_label.strip().casefold() if isinstance(exact_label, str) else None
    ident_f = identifier.strip().casefold() if isinstance(identifier, str) else None
    within_f = within.strip().casefold() if isinstance(within, str) else None

    hits: list[ControlNode] = []
    for ctrl in snapshot.controls:
        if ctrl.role == "application":
            continue
        if ctrl.visible is False or ctrl.visible_bounds is None:
            continue
        if is_in_status_bar(ctrl.visible_bounds, geom):
            continue
        if role_f is not None and ctrl.role.casefold() != role_f:
            continue
        if ident_f is not None and (ctrl.identifier or "").strip().casefold() != ident_f:
            continue
        if exact_f is not None and (ctrl.label or "").strip().casefold() != exact_f:
            continue
        if label_f is not None and label_f not in (ctrl.label or "").strip().casefold():
            continue
        if within_f is not None:
            ctx = " ".join(s for s in (ctrl.sheet_context, ctrl.row_context, ctrl.section_context) if s).casefold()
            if within_f not in ctx:
                continue
        if region is not None and isinstance(region, (list, tuple)) and len(region) == 4:
            cx, cy = ctrl.center or (-1, -1)
            if not (region[0] <= cx <= region[2] and region[1] <= cy <= region[3]):
                continue
        if want_checked is not None:
            if parse_checked_state(ctrl) is not want_checked:
                continue
        if want_enabled is not None and ctrl.enabled is not want_enabled:
            continue
        if want_selected is not None and ctrl.selected is not want_selected:
            continue
        if want_focused is not None and ctrl.focused is not want_focused:
            continue
        hits.append(ctrl)

    hits.sort(key=lambda c: (c.visible_bounds[1], c.visible_bounds[0]) if c.visible_bounds else (0.0, 0.0))
    return hits


class PreconditionGuard:
    """Validates target identity, visual safety, freshness, preconditions, and consequential boundaries."""

    def __init__(self, verifier: VerifyRouter | None = None):
        self.verifier = verifier or VerifyRouter()

    def check(
        self,
        *,
        world: WorldModel,
        target: ControlNode | SemanticQuery,
        op: str = "tap",
        precondition: TypedCondition | dict[str, Any] | None = None,
        postcondition: TypedCondition | dict[str, Any] | None = None,
        registry=None,
        allow_consequential: bool = False,
        require_fresh_generation: bool = True,
        max_ax_age_ms: float = 2500.0,
        max_visual_age_ms: float = 2500.0,
    ) -> GuardDecision:
        snap = world.snapshot
        if snap is None:
            return GuardDecision(status="refresh_required", reason="missing_snapshot", refresh_sources=("ax", "video"))

        # 1. Resolve target uniquely if given a SemanticQuery
        ctrl: ControlNode
        point: tuple[int, int] | None = None
        if isinstance(target, SemanticQuery):
            res = resolve_semantic_target(target, snap, registry=registry, geometry=world.geometry)
            if isinstance(res, SemanticMiss):
                return GuardDecision(
                    status="refresh_required" if res.reason in DISAGREEMENT_REASONS else "withheld",
                    reason=res.reason,
                    alternatives=res.alternatives,
                    refresh_sources=("ax", "video") if res.reason in DISAGREEMENT_REASONS else (),
                )
            ctrl = res.control  # type: ignore[assignment]
            point = res.point
        else:
            ok_struct, struct_reason, matched = check_structural_guard(target, snap)
            if not ok_struct or matched is None:
                return GuardDecision(status="withheld", reason=struct_reason or "structural_guard_failed")
            ctrl = matched
            pt = ctrl.center
            if pt is None:
                return GuardDecision(status="withheld", reason="target_offscreen")
            point = (int(round(pt[0])), int(round(pt[1])))

        # 2. Check multi-source freshness, overlays, interruptions, and AX/visual conflicts
        agreement = world.check_source_agreement(
            ctrl,
            max_ax_age_ms=max_ax_age_ms,
            max_visual_age_ms=max_visual_age_ms,
            require_fresh_generation=require_fresh_generation,
        )
        if agreement.status == "conflicting":
            return GuardDecision(
                status="refresh_required" if agreement.reason in DISAGREEMENT_REASONS else "withheld",
                reason=agreement.reason or "source_conflict",
                control=ctrl,
                point=point,
                refresh_sources=agreement.refresh_sources,
                details=agreement.details,
            )
        if agreement.status == "stale":
            return GuardDecision(
                status="refresh_required",
                reason=agreement.reason or "stale_observations",
                control=ctrl,
                point=point,
                refresh_sources=agreement.refresh_sources,
                details=agreement.details,
            )

        # 3. Control state sanity
        if ctrl.enabled is False:
            return GuardDecision(status="withheld", reason="target_disabled", control=ctrl, point=point)
        if ctrl.visible is False or ctrl.visible_bounds is None:
            return GuardDecision(status="withheld", reason="target_hidden", control=ctrl, point=point)

        # 4. Secure field & consequential boundary check (both AX label and overlapping OCR)
        if op == "type" and (ctrl.secure or sensitive_field(ctrl.label)):
            return GuardDecision(status="withheld", reason="handoff_required", control=ctrl, point=point)

        if not allow_consequential:
            if ctrl.label and needs_review(ctrl.label):
                return GuardDecision(
                    status="withheld",
                    reason="consequential_control_blocked",
                    control=ctrl,
                    point=point,
                    details={"label": ctrl.label},
                )
            screen = world.latest_screen
            if screen is not None and hasattr(screen, "lines") and point is not None:
                for line in overlapping_lines(screen, point, pad=8):
                    if needs_review(line.text):
                        return GuardDecision(
                            status="withheld",
                            reason="consequential_control_blocked",
                            control=ctrl,
                            point=point,
                            details={"visual_label": line.text},
                        )

        # 5. Short-circuit if desired postcondition is ALREADY satisfied before acting!
        post = TypedCondition.from_dict(postcondition)
        if post is not None:
            already = self.verifier.evaluate(post, world, target_control=ctrl)
            if already.met:
                return GuardDecision(
                    status="already_satisfied",
                    reason="desired_state_already_present",
                    control=ctrl,
                    point=point,
                    details=already.to_dict(),
                )

        # 6. Explicit precondition check
        pre = TypedCondition.from_dict(precondition)
        if pre is not None:
            pre_res = self.verifier.evaluate(pre, world, target_control=ctrl)
            if not pre_res.met:
                return GuardDecision(
                    status="withheld",
                    reason=f"precondition_failed:{pre_res.reason or 'unmet'}",
                    control=ctrl,
                    point=point,
                    details=pre_res.to_dict(),
                )

        return GuardDecision(status="ok", control=ctrl, point=point)
