"""Bounded goal-based execution engine for Kestrel.

Allows the AI agent to submit a high-level bounded goal (such as `set_all`
to toggle every matching switch across a scrollable list, or a single verified
`act` goal with typed precondition/postcondition) instead of round-tripping
on every individual tap and check.

Safety and honesty invariants:
  - Consequential actions (send, buy, delete, submit, secure fields) are blocked
    inside multi-action goals.
  - Hard caps on max_actions (<= 32) and max_scrolls (<= 16).
  - Never blindly retries toggles or uncertain actions; invokes RecoveryEngine.
  - Explicitly distinguishes encountering every visible control vs proving full
    list coverage (ax_truncated or scroll limit prevents claiming "complete").
"""

from __future__ import annotations

from dataclasses import dataclass, field
import time
from typing import Any, Awaitable, Callable, Literal

from .action_router import ActionRouter
from .config import needs_review
from .execution import LoopGuard, ScrollTracker, plan_text_entry
from .guards import DISAGREEMENT_REASONS, PreconditionGuard, find_matching_controls
from .recovery import RecoveryEngine
from .route_memory import RouteMemory, compute_screen_key
from .snapshot import ControlNode
from .targeting import SemanticQuery
from .verifier import (
    OutcomeStatus,
    TypedCondition,
    VerifyRouter,
    control_logical_id,
    parse_checked_state,
)
from .world_model import WorldModel

CoverageStatus = Literal["complete", "visible_only", "partial_truncated", "partial_limit", "stopped_early"]
RefreshCallback = Callable[[bool], Awaitable[None]]  # refresh(need_ocr: bool)
StopCallback = Callable[[], str | None]


def _ax_truncated(world: WorldModel) -> bool:
    snap = world.snapshot
    observation = world.observation("ax")
    return bool(
        (snap and any("truncated" in warning for warning in snap.coverage_warnings))
        or (observation and observation.coverage == "truncated")
    )


def _logical_dedup_key(ctrl: ControlNode) -> tuple[Any, ...]:
    """Stable key for preventing double-acting on the same control across scroll overlap."""
    ax_tok = ctrl.ax_node.element_data_token if ctrl.ax_node is not None else None
    if ax_tok is not None:
        return ("tok", ctrl.role, ax_tok)
    if ctrl.identifier:
        return ("id", ctrl.role, ctrl.identifier, ctrl.row_context)
    return ("lbl", ctrl.role, ctrl.label, ctrl.row_context, ctrl.sheet_context)


def _selector_is_ambiguous(ctrl: ControlNode, siblings: list[ControlNode]) -> bool:
    """Detect controls that cannot be uniquely distinguished from a sibling on screen."""
    my_key = _logical_dedup_key(ctrl)
    if my_key[0] == "tok":
        return False
    same_identity = [c for c in siblings if _logical_dedup_key(c) == my_key]
    return len(same_identity) > 1


@dataclass
class GoalActionRecord:
    index: int
    op: str
    outcome: OutcomeStatus
    executed: bool
    verified: bool
    unverifiable: bool
    act_channel: str
    verify_channel: str
    confidence: float
    target: dict[str, Any]
    latency_ms: float
    reason: str | None = None
    reconciled: bool = False
    recovery: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "index": self.index,
            "op": self.op,
            "outcome": self.outcome,
            "executed": self.executed,
            "verified": self.verified,
            "unverifiable": self.unverifiable,
            "act_channel": self.act_channel,
            "verify_channel": self.verify_channel,
            "confidence": round(self.confidence, 2),
            "target": dict(self.target),
            "latency_ms": round(self.latency_ms, 1),
        }
        if self.reason:
            out["reason"] = self.reason
        if self.reconciled:
            out["reconciled"] = True
        if self.recovery:
            out["recovery"] = self.recovery
        return out


class GoalExecutor:
    """Executes bounded single-control and list-loop goals against the shared WorldModel."""

    def __init__(
        self,
        *,
        world: WorldModel,
        guard: PreconditionGuard,
        router: ActionRouter,
        verifier: VerifyRouter,
        recovery: RecoveryEngine,
        route_memory: RouteMemory | None = None,
        loop_guard: LoopGuard | None = None,
        scroll_tracker: ScrollTracker | None = None,
        refs=None,
    ):
        self.world = world
        self.guard = guard
        self.router = router
        self.verifier = verifier
        self.recovery = recovery
        self.route_memory = route_memory
        self.loop_guard = loop_guard or LoopGuard()
        self.scroll_tracker = scroll_tracker or ScrollTracker(world.geometry)
        self.refs = refs

    async def execute_set_all(
        self,
        goal: dict[str, Any],
        *,
        refresh: RefreshCallback,
        stop_check: StopCallback | None = None,
        mark_input: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Execute a bounded `set_all` goal (e.g., turn off all enabled alarm switches)."""
        t_start = time.monotonic()
        scope = goal.get("scope")
        target_sel = dict(goal.get("target") or {})
        desired_raw = dict(goal.get("desired") or {})
        desired = TypedCondition.from_dict(desired_raw)
        max_actions = min(int(goal.get("max_actions", 20)), 32)
        max_scrolls = min(int(goal.get("max_scrolls", 8)), 16)
        stop_on_ambiguity = bool(goal.get("stop_on_ambiguity", True))
        scroll_dir = goal.get("scroll_direction", "up")
        verify_timeout_s = float(goal.get("verify_timeout_s", 1.5))
        settle_ms = float(goal.get("settle_ms", 300.0))

        if {"ref", "index"} & target_sel.keys():
            raise ValueError("Use goal for a snapshot ref or index")

        # Safety check on selector text before touching anything
        for key in ("label", "exact_label", "within"):
            val = target_sel.get(key)
            if isinstance(val, str) and needs_review(val):
                return {
                    "op": "set_all",
                    "scope": scope,
                    "outcome": "withheld",
                    "executed": False,
                    "verified": False,
                    "error": "batch_consequential_forbidden",
                    "reason": "consequential_goal_target_forbidden",
                    "actions": [],
                    "coverage": {"status": "stopped_early", "reached_end_of_list": False, "ax_truncated": False},
                    "ms": round((time.monotonic() - t_start) * 1000.0, 1),
                }

        # A checked filter selects work, not the population whose state must be proven.
        base_sel = {k: v for k, v in target_sel.items() if k != "checked"}

        # Top execution channel: deterministic App Intent / Shortcut when registered for scope
        if scope and self.router.has_intent(scope):
            gen = self.world.advance_input_generation("intent_goal")
            if mark_input:
                mark_input()
            disp = await self.router.dispatch_intent(scope, goal, input_generation=gen)
            await refresh(False)
            snap = self.world.snapshot
            matches = find_matching_controls(base_sel, snap, geometry=self.world.geometry) if snap else []
            # An intent receipt proves dispatch only. No scroll traversal or
            # independent full-list readback took place, even on a clean screen.
            truncated = _ax_truncated(self.world)
            checks = [self.verifier.evaluate(desired, self.world, target_control=c) for c in matches]
            remaining = sum(not check.met for check in checks)
            channel = checks[0].channel if checks else "none"
            coverage = "partial_truncated" if truncated else ("visible_only" if matches else "stopped_early")
            if disp.uncertain or not disp.executed:
                reason = "intent_uncertain" if disp.uncertain else "intent_not_executed"
            elif not matches:
                reason = "no_matching_controls"
            elif remaining:
                reason = "intent_visible_state_unverified"
            else:
                reason = "intent_list_coverage_unverified"
            outcome: OutcomeStatus = "uncertain" if disp.executed or disp.uncertain else "failed"
            return {
                "op": "set_all",
                "scope": scope,
                "outcome": outcome,
                "executed": disp.executed,
                "verified": False,
                "uncertain": outcome == "uncertain",
                "error": reason,
                "recoverable": False,
                "recovery": "Check the full list independently. Do not replay the intent.",
                "act_channel": "intent",
                "verify_channel": channel,
                "actions": [
                    GoalActionRecord(
                        index=1,
                        op="intent",
                        outcome=outcome,
                        executed=disp.executed,
                        verified=False,
                        unverifiable=True,
                        act_channel="intent",
                        verify_channel=channel,
                        confidence=0.0,
                        target={"scope": scope},
                        latency_ms=disp.latency_ms,
                        reason=disp.error or reason,
                    ).to_dict()
                ],
                "coverage": {
                    "status": coverage,
                    "reached_end_of_list": False,
                    "ax_truncated": truncated,
                    "encountered_count": len(matches),
                    "changed_count": None,
                    "already_satisfied_count": None,
                    "remaining_matching_visible": remaining,
                    "visible_satisfied_count": len(matches) - remaining,
                    "scrolls_performed": 0,
                    "actions_performed": int(disp.executed),
                },
                "ms": round((time.monotonic() - t_start) * 1000.0, 1),
            }

        # Ensure fresh initial observation
        if self.world.snapshot is None or self.world.check_source_agreement().status == "stale":
            await refresh(False)

        records: list[GoalActionRecord] = []
        handled_keys: set[tuple[Any, ...]] = set()
        seen_all_keys: set[tuple[Any, ...]] = set()
        already_satisfied_keys: set[tuple[Any, ...]] = set()
        changed_count = 0
        actions_taken = 0
        scrolls_taken = 0
        reached_end_of_list = False
        ax_truncated = False
        stopped_reason: str | None = None
        stop_outcome: OutcomeStatus = "verified"
        recovery_hint: str | None = None
        scroll_tracker = ScrollTracker(self.world.geometry)
        # Prove the opposite boundary before acting. Both directions share one budget.
        seeking_start = max_scrolls > 0
        page_recorded = False

        while True:
            if stop_check is not None:
                stop_why = stop_check()
                if stop_why:
                    stopped_reason = stop_why
                    stop_outcome = "withheld" if actions_taken == 0 else "uncertain"
                    break

            snap = self.world.snapshot
            if snap is None:
                stopped_reason = "missing_snapshot"
                stop_outcome = "withheld" if actions_taken == 0 else "uncertain"
                break

            ax_truncated |= _ax_truncated(self.world)

            # Check interruptions / overlays at loop boundary
            agreement = self.world.check_source_agreement(require_fresh_generation=False)
            if agreement.status == "conflicting":
                stopped_reason = agreement.reason or "visual_interruption_overlay"
                stop_outcome = "withheld" if actions_taken == 0 else "uncertain"
                recovery_hint = "Unexpected overlay or interruption detected. Inspect the screen before continuing."
                break

            pending = []
            if not seeking_start:
                # Track all base controls on screen for accurate encountered / already-satisfied accounting
                all_base = find_matching_controls(base_sel, snap, geometry=self.world.geometry)
                for c in all_base:
                    k = _logical_dedup_key(c)
                    seen_all_keys.add(k)
                    if desired is not None and k not in handled_keys:
                        if self.verifier.evaluate(desired, self.world, target_control=c).met:
                            already_satisfied_keys.add(k)

                # Find matching controls that still need action
                candidates = find_matching_controls(target_sel, snap, geometry=self.world.geometry)
                pending = [c for c in candidates if _logical_dedup_key(c) not in handled_keys]

            if pending:
                if actions_taken >= max_actions:
                    stopped_reason = "max_actions_reached"
                    break

                ctrl = pending[0]
                dedup_key = _logical_dedup_key(ctrl)

                if stop_on_ambiguity and _selector_is_ambiguous(ctrl, candidates):
                    stopped_reason = "ambiguous_target"
                    stop_outcome = "withheld" if actions_taken == 0 else "uncertain"
                    recovery_hint = "Multiple indistinguishable controls matched on screen. Stopped to avoid wrong toggle."
                    break

                # Precondition + hybrid guard check
                guard_dec = self.guard.check(
                    world=self.world,
                    target=ctrl,
                    op="tap",
                    postcondition=desired,
                    allow_consequential=False,
                    require_fresh_generation=False,
                )
                if guard_dec.status == "refresh_required":
                    await refresh(guard_dec.reason in DISAGREEMENT_REASONS)
                    guard_dec = self.guard.check(
                        world=self.world,
                        target=ctrl,
                        op="tap",
                        postcondition=desired,
                        allow_consequential=False,
                        require_fresh_generation=False,
                    )

                if guard_dec.already_satisfied:
                    handled_keys.add(dedup_key)
                    already_satisfied_keys.add(dedup_key)
                    records.append(
                        GoalActionRecord(
                            index=len(records) + 1,
                            op="tap",
                            outcome="already_satisfied",
                            executed=False,
                            verified=True,
                            unverifiable=False,
                            act_channel="none",
                            verify_channel="ax_state" if ctrl.source in ("ax", "fused") else "ocr",
                            confidence=0.98,
                            target={"ref": ctrl.ref, "role": ctrl.role, "label": ctrl.label},
                            latency_ms=0.0,
                            reason="desired_state_already_present",
                        )
                    )
                    continue

                if not guard_dec.allowed or guard_dec.control is None or guard_dec.point is None:
                    stopped_reason = guard_dec.reason or "guard_withheld"
                    stop_outcome = "withheld" if actions_taken == 0 else "uncertain"
                    recovery_hint = "Precondition guard withheld the next action. Inspect current screen."
                    break

                live_ctrl = guard_dec.control
                point = guard_dec.point
                is_toggle = live_ctrl.role in ("switch", "checkbox") or (
                    desired is not None and desired.checked is not None
                )

                # Consult route memory for preferred channels
                bundle_id = snap.app.get("bundle_id")
                screen_key = compute_screen_key(snap, scope=scope)
                hint = self.route_memory.lookup(bundle_id, screen_key) if self.route_memory else None
                pref_act = hint.act_channel if hint is not None else None

                # Advance input generation & dispatch one tap
                t_step = time.monotonic()
                before_screen = self.world.latest_screen
                gen = self.world.advance_input_generation("goal_tap")
                if mark_input:
                    mark_input()
                actions_taken += 1

                disp = await self.router.dispatch_tap(
                    point,
                    control=live_ctrl,
                    input_generation=gen,
                    preferred_channel=pref_act if pref_act in ("runner", "hid_ax", "hid_ocr", "hid_pixel") else None,  # type: ignore[arg-type]
                )

                # Wait on typed postcondition via WorldModel event/poll loop
                if disp.uncertain:
                    ver = None
                else:
                    async def _poll_refresh():
                        await refresh(False)

                    ver, _, _ = await self.world.wait_for_condition(
                        lambda wm: self.verifier.evaluate(
                            desired,
                            wm,
                            target_control=live_ctrl,
                            before_screen=before_screen,
                        ),
                        timeout_s=verify_timeout_s,
                        settle_ms=settle_ms,
                        poll_fn=_poll_refresh,
                        poll_interval_s=0.08,
                    )

                step_ms = (time.monotonic() - t_step) * 1000.0

                if not disp.uncertain and ver is not None and ver.met:
                    handled_keys.add(dedup_key)
                    changed_count += 1
                    records.append(
                        GoalActionRecord(
                            index=len(records) + 1,
                            op="tap",
                            outcome="verified",
                            executed=True,
                            verified=True,
                            unverifiable=False,
                            act_channel=disp.act_channel,
                            verify_channel=ver.channel,
                            confidence=ver.confidence,
                            target={"ref": live_ctrl.ref, "role": live_ctrl.role, "label": live_ctrl.label},
                            latency_ms=step_ms,
                        )
                    )
                    if self.route_memory is not None:
                        ax_cov = self.world.observation("ax").coverage if self.world.observation("ax") else "none"
                        self.route_memory.record_outcome(
                            bundle_id=bundle_id,
                            screen_key=screen_key,
                            act_channel=disp.act_channel,
                            verify_channel=ver.channel,
                            ax_coverage=ax_cov,
                            outcome="verified",
                            latency_ms=step_ms,
                        )
                    continue

                # Uncertain or failed postcondition -> run explicit RecoveryEngine (re-observe, NEVER blindly retry!)
                rec = await self.recovery.reconcile(
                    world=self.world,
                    reobserve=lambda: refresh(True),
                    postcondition=desired,
                    target_control=live_ctrl,
                    before_screen=before_screen,
                    consequential=False,
                    is_toggle=is_toggle,
                    action_signature=f"tap:{live_ctrl.role}:{live_ctrl.label or live_ctrl.ref}",
                )
                step_ms = (time.monotonic() - t_step) * 1000.0
                if rec.outcome == "verified":
                    handled_keys.add(dedup_key)
                    changed_count += 1
                    ver_ch = rec.verification.channel if rec.verification else "ax_state"
                    ver_conf = rec.verification.confidence if rec.verification else 0.9
                    records.append(
                        GoalActionRecord(
                            index=len(records) + 1,
                            op="tap",
                            outcome="verified",
                            executed=True,
                            verified=True,
                            unverifiable=False,
                            act_channel=disp.act_channel,
                            verify_channel=ver_ch,
                            confidence=ver_conf,
                            target={"ref": live_ctrl.ref, "role": live_ctrl.role, "label": live_ctrl.label},
                            latency_ms=step_ms,
                            reason=rec.reason,
                            reconciled=True,
                        )
                    )
                    continue

                # Could not verify -> record honest outcome and STOP loop cleanly
                ver_ch = rec.verification.channel if rec.verification else "none"
                ver_conf = rec.verification.confidence if rec.verification else 0.0
                records.append(
                    GoalActionRecord(
                        index=len(records) + 1,
                        op="tap",
                        outcome=rec.outcome,
                        executed=disp.executed,
                        verified=False,
                        unverifiable=bool(rec.verification and rec.verification.unverifiable),
                        act_channel=disp.act_channel,
                        verify_channel=ver_ch,
                        confidence=ver_conf,
                        target={"ref": live_ctrl.ref, "role": live_ctrl.role, "label": live_ctrl.label},
                        latency_ms=step_ms,
                        reason=rec.reason or disp.error,
                        reconciled=rec.reconciled,
                        recovery=rec.recovery_hint,
                    )
                )
                if self.route_memory is not None and rec.outcome == "failed":
                    ax_cov = self.world.observation("ax").coverage if self.world.observation("ax") else "none"
                    self.route_memory.record_outcome(
                        bundle_id=bundle_id,
                        screen_key=screen_key,
                        act_channel=disp.act_channel,
                        verify_channel=ver_ch,
                        ax_coverage=ax_cov,
                        outcome="failed",
                        latency_ms=step_ms,
                    )
                stopped_reason = rec.reason or "verification_unmet"
                stop_outcome = rec.outcome
                recovery_hint = rec.recovery_hint
                break

            # No pending matching controls on current screen -> scroll to check for more
            if max_scrolls <= 0:
                reached_end_of_list = False
                break

            # Record each page once. The post-scroll check below already recorded this page, and
            # recording it again would read as a stalled scroll and end the list after page two.
            if not page_recorded:
                scroll_tracker.record_snapshot(snap)
            if scrolls_taken >= max_scrolls:
                stopped_reason = "max_scrolls_reached"
                break

            # Compute scroll coordinates inside the active scroll container
            x0, y0, x1, y1 = scroll_tracker.select_container(snap)
            cx = int(round((x0 + x1) * 0.5))
            h = max(40.0, y1 - y0)
            if (scroll_dir == "up") != seeking_start:
                start_pt = (cx, int(round(y0 + h * 0.78)))
                end_pt = (cx, int(round(y0 + h * 0.22)))
            else:
                start_pt = (cx, int(round(y0 + h * 0.22)))
                end_pt = (cx, int(round(y0 + h * 0.78)))

            gen = self.world.advance_input_generation("goal_scroll")
            if mark_input:
                mark_input()
            scroll_disp = await self.router.dispatch_swipe(start_pt, end_pt, input_generation=gen)
            scrolls_taken += 1
            if scroll_disp.uncertain:
                stopped_reason = "scroll_uncertain"
                stop_outcome = "uncertain"
                recovery_hint = "Scroll outcome was uncertain. Observe current list state before continuing."
                break

            await refresh(False)
            after_snap = self.world.snapshot
            if after_snap is None:
                stopped_reason = "missing_snapshot_after_scroll"
                stop_outcome = "uncertain"
                break
            after_report = scroll_tracker.record_snapshot(after_snap)
            page_recorded = True
            if after_report.end_of_list:
                if seeking_start:
                    seeking_start = False
                    scroll_tracker = ScrollTracker(self.world.geometry)
                    page_recorded = False
                    continue
                reached_end_of_list = True
                break

        # Final honest accounting and coverage classification
        final_snap = self.world.snapshot
        ax_truncated |= _ax_truncated(self.world)
        visible = find_matching_controls(base_sel, final_snap, geometry=self.world.geometry) if final_snap else []
        remaining_visible = sum(
            not self.verifier.evaluate(desired, self.world, target_control=c).met for c in visible
        )
        if stopped_reason is None and not seen_all_keys:
            stopped_reason = "no_matching_controls"
            stop_outcome = "withheld"
            recovery_hint = "Check the screen and selector before continuing."

        if stopped_reason is None and seen_all_keys - handled_keys - already_satisfied_keys:
            stopped_reason = "unverified_controls"
            stop_outcome = "failed"
            recovery_hint = "Some rows could not be verified. Inspect their state before further input."

        if stopped_reason in ("max_actions_reached", "max_scrolls_reached"):
            coverage_status: CoverageStatus = "partial_limit"
        elif stopped_reason is not None:
            coverage_status = "stopped_early"
        elif ax_truncated:
            coverage_status = "partial_truncated"
        elif max_scrolls == 0:
            coverage_status = "visible_only"
        elif remaining_visible == 0 and reached_end_of_list:
            coverage_status = "complete"
        else:
            coverage_status = "partial_limit"

        overall_outcome: OutcomeStatus
        if coverage_status == "stopped_early":
            overall_outcome = stop_outcome
        elif coverage_status != "complete" or remaining_visible:
            overall_outcome = "failed"
        elif changed_count == 0:
            overall_outcome = "already_satisfied"
        else:
            overall_outcome = "verified"

        result: dict[str, Any] = {
            "op": "set_all",
            "scope": scope,
            "outcome": overall_outcome,
            "executed": actions_taken > 0 or scrolls_taken > 0,
            "verified": overall_outcome in ("verified", "already_satisfied") and coverage_status == "complete",
            "uncertain": overall_outcome == "uncertain",
            "actions": [r.to_dict() for r in records],
            "coverage": {
                "status": coverage_status,
                "reached_end_of_list": reached_end_of_list,
                "ax_truncated": ax_truncated,
                "encountered_count": len(seen_all_keys),
                "changed_count": changed_count,
                "already_satisfied_count": len(already_satisfied_keys),
                "scrolls_performed": scrolls_taken,
                "actions_performed": actions_taken,
                "remaining_matching_visible": remaining_visible,
            },
            "world": self.world.summary(),
            "ms": round((time.monotonic() - t_start) * 1000.0, 1),
        }
        if stopped_reason:
            result["stopped_reason"] = stopped_reason
            if overall_outcome in ("withheld", "failed", "uncertain"):
                result["error"] = stopped_reason
                result["recoverable"] = overall_outcome != "uncertain"
        if recovery_hint:
            result["recovery"] = recovery_hint
        return result

    async def execute_single_goal(
        self,
        goal: dict[str, Any],
        *,
        refresh: RefreshCallback,
        mark_input: Callable[[], None] | None = None,
        allow_consequential: bool = False,
    ) -> dict[str, Any]:
        """Execute a single verified control goal with typed precondition, postcondition, and 5-state outcome."""
        t_start = time.monotonic()
        action_kind = goal.get("action", "tap")
        target_raw = goal.get("target") or {}
        precond = TypedCondition.from_dict(goal.get("precondition"))
        postcond = TypedCondition.from_dict(goal.get("postcondition") or goal.get("desired"))
        scope = goal.get("scope")
        verify_timeout_s = float(goal.get("verify_timeout_s", 2.0))
        settle_ms = float(goal.get("settle_ms", 350.0))

        # Ensure fresh observation
        if self.world.snapshot is None or self.world.check_source_agreement().status == "stale":
            await refresh(False)

        query = SemanticQuery(
            ref=target_raw.get("ref"),
            role=target_raw.get("role"),
            exact_label=target_raw.get("exact_label"),
            label=target_raw.get("label"),
            identifier=target_raw.get("identifier"),
            state={k: target_raw[k] for k in ("enabled", "selected", "focused") if k in target_raw} or None,
            within=target_raw.get("within"),
            region=tuple(target_raw["region"]) if isinstance(target_raw.get("region"), list) else None,
            index=target_raw.get("index"),
        )

        guard_dec = self.guard.check(
            world=self.world,
            target=query,
            op=action_kind,
            precondition=precond,
            postcondition=postcond,
            registry=self.refs,
            allow_consequential=allow_consequential,
            require_fresh_generation=False,
        )
        if guard_dec.status == "refresh_required":
            await refresh(guard_dec.reason in DISAGREEMENT_REASONS)
            guard_dec = self.guard.check(
                world=self.world,
                target=query,
                op=action_kind,
                precondition=precond,
                postcondition=postcond,
                registry=self.refs,
                allow_consequential=allow_consequential,
                require_fresh_generation=False,
            )

        if guard_dec.already_satisfied:
            return {
                "op": "goal",
                "action": action_kind,
                "outcome": "already_satisfied",
                "executed": False,
                "verified": True,
                "uncertain": False,
                "unverifiable": False,
                "reason": guard_dec.reason,
                "target": guard_dec.control.to_compact_dict() if guard_dec.control else target_raw,
                "verification": guard_dec.details,
                "world": self.world.summary(),
                "ms": round((time.monotonic() - t_start) * 1000.0, 1),
            }

        if not guard_dec.allowed or guard_dec.control is None or guard_dec.point is None:
            return {
                "op": "goal",
                "action": action_kind,
                "outcome": "withheld",
                "executed": False,
                "verified": False,
                "uncertain": False,
                "error": guard_dec.reason or "guard_withheld",
                "recoverable": True,
                "alternatives": list(guard_dec.alternatives),
                "details": guard_dec.details,
                "world": self.world.summary(),
                "ms": round((time.monotonic() - t_start) * 1000.0, 1),
            }

        ctrl = guard_dec.control
        point = guard_dec.point
        snap = self.world.snapshot
        bundle_id = snap.app.get("bundle_id") if snap else None
        screen_key = compute_screen_key(snap, scope=scope)
        before_screen = self.world.latest_screen
        is_consequential = bool(ctrl.label and needs_review(ctrl.label))
        is_toggle = ctrl.role in ("switch", "checkbox") or (postcond is not None and postcond.checked is not None)

        expected_text: str | None = None
        if action_kind == "type":
            text = str(goal.get("text", ""))
            mode = goal.get("mode", "replace")
            plan = plan_text_entry(
                text=text,
                mode=mode,
                control=ctrl,
                keyboard_visible=bool(snap and snap.keyboard_visible),
                clipboard_authorized=bool(goal.get("clipboard")),
                context_label=ctrl.label,
            )
            if plan.entry_refusal:
                return {
                    "op": "goal",
                    "action": action_kind,
                    "outcome": "withheld",
                    "executed": False,
                    "verified": False,
                    "error": plan.entry_refusal,
                    "recoverable": True,
                    "ms": round((time.monotonic() - t_start) * 1000.0, 1),
                }
            if plan.consequential_warning and not allow_consequential:
                return {
                    "op": "goal",
                    "action": action_kind,
                    "outcome": "withheld",
                    "executed": False,
                    "verified": False,
                    "error": "separate_authorization_required",
                    "recoverable": True,
                    "ms": round((time.monotonic() - t_start) * 1000.0, 1),
                }
            expected_text = plan.expected_final_value
            if postcond is None and expected_text is not None:
                postcond = TypedCondition(value_equals=expected_text)
            gen = self.world.advance_input_generation("goal_type")
            if mark_input:
                mark_input()
            disp = await self.router.dispatch_type(
                point,
                plan.text,
                control=ctrl,
                input_generation=gen,
                use_paste=plan.use_paste,
            )
        else:
            gen = self.world.advance_input_generation("goal_tap")
            if mark_input:
                mark_input()
            disp = await self.router.dispatch_tap(point, control=ctrl, input_generation=gen)

        if disp.uncertain:
            ver = None
        else:
            async def _poll():
                await refresh(False)

            ver, _, _ = await self.world.wait_for_condition(
                lambda wm: self.verifier.evaluate(
                    postcond,
                    wm,
                    target_control=ctrl,
                    before_screen=before_screen,
                ),
                timeout_s=verify_timeout_s,
                settle_ms=settle_ms,
                poll_fn=_poll,
                poll_interval_s=0.08,
            )

        elapsed_ms = round((time.monotonic() - t_start) * 1000.0, 1)
        ax_cov = self.world.observation("ax").coverage if self.world.observation("ax") else "none"

        if not disp.uncertain and ver is not None and ver.met:
            if self.route_memory is not None:
                self.route_memory.record_outcome(
                    bundle_id=bundle_id,
                    screen_key=screen_key,
                    act_channel=disp.act_channel,
                    verify_channel=ver.channel,
                    ax_coverage=ax_cov,
                    outcome="verified",
                    latency_ms=elapsed_ms,
                )
            return {
                "op": "goal",
                "action": action_kind,
                "outcome": "verified",
                "executed": True,
                "verified": True,
                "uncertain": False,
                "unverifiable": False,
                "act_channel": disp.act_channel,
                "verify_channel": ver.channel,
                "confidence": ver.confidence,
                "dispatch": disp.to_dict(),
                "verification": ver.to_dict(),
                "world": self.world.summary(),
                "ms": elapsed_ms,
            }

        # Reconcile via RecoveryEngine before concluding failed or uncertain
        rec = await self.recovery.reconcile(
            world=self.world,
            reobserve=lambda: refresh(True),
            postcondition=postcond,
            target_control=ctrl,
            before_screen=before_screen,
            consequential=is_consequential,
            is_toggle=is_toggle,
            expected_text=expected_text,
            action_signature=f"{action_kind}:{ctrl.role}:{ctrl.label or ctrl.ref}",
        )
        elapsed_ms = round((time.monotonic() - t_start) * 1000.0, 1)
        unverifiable = bool(rec.verification and rec.verification.unverifiable)
        ver_ch = rec.verification.channel if rec.verification else "none"
        if self.route_memory is not None:
            self.route_memory.record_outcome(
                bundle_id=bundle_id,
                screen_key=screen_key,
                act_channel=disp.act_channel,
                verify_channel=ver_ch,
                ax_coverage=ax_cov,
                outcome=rec.outcome,
                latency_ms=elapsed_ms,
                unverifiable=unverifiable,
            )

        out: dict[str, Any] = {
            "op": "goal",
            "action": action_kind,
            "outcome": rec.outcome,
            "executed": disp.executed,
            "verified": rec.outcome == "verified",
            "uncertain": rec.outcome == "uncertain",
            "unverifiable": unverifiable,
            "reconciled": rec.reconciled,
            "retry_safe": rec.retry_safe,
            "act_channel": disp.act_channel,
            "verify_channel": ver_ch,
            "dispatch": disp.to_dict(),
            "recovery_detail": rec.to_dict(),
            "world": self.world.summary(),
            "ms": elapsed_ms,
        }
        if rec.outcome != "verified" and not unverifiable:
            out["error"] = rec.reason or disp.error or "postcondition_unmet"
            out["recoverable"] = rec.outcome == "failed"
        if rec.recovery_hint:
            out["recovery"] = rec.recovery_hint
        return out
