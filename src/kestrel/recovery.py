"""Explicit recovery and uncertain-action reconciliation engine.

Implements the 5-state outcome discipline:
  - already_satisfied
  - verified
  - withheld
  - failed
  - uncertain

When an action's outcome cannot be established (timeout, disconnect, stalled
stream, missing verification), Kestrel NEVER blindly retries. Instead it
re-observes fresh state into the WorldModel and reconciles before deciding
whether the action succeeded, failed safely, or requires agent judgment.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .execution import LoopGuard, SingleInputDriverGuard
from .snapshot import ControlNode
from .verifier import OutcomeStatus, TypedCondition, VerificationResult, VerifyRouter, match_same_control, parse_checked_state
from .world_model import WorldModel


@dataclass(frozen=True)
class RecoveryOutcome:
    outcome: OutcomeStatus
    reconciled: bool
    retry_safe: bool
    requires_judgment: bool
    verification: VerificationResult | None = None
    reason: str | None = None
    recovery_hint: str | None = None
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "outcome": self.outcome,
            "reconciled": self.reconciled,
            "retry_safe": self.retry_safe,
            "requires_judgment": self.requires_judgment,
        }
        if self.reason:
            out["reason"] = self.reason
        if self.recovery_hint:
            out["recovery"] = self.recovery_hint
        if self.verification is not None:
            out["verification"] = self.verification.to_dict()
        if self.evidence:
            out["evidence"] = dict(self.evidence)
        return out


class RecoveryEngine:
    """Re-observes and reconciles uncertain actions without blindly replaying input."""

    def __init__(
        self,
        verifier: VerifyRouter | None = None,
        *,
        input_guard: SingleInputDriverGuard | None = None,
        loop_guard: LoopGuard | None = None,
    ):
        self.verifier = verifier or VerifyRouter()
        self.input_guard = input_guard
        self.loop_guard = loop_guard

    async def reconcile(
        self,
        *,
        world: WorldModel,
        reobserve: Callable[[], Awaitable[None]],
        postcondition: TypedCondition | dict[str, Any] | str | None,
        target_control: ControlNode | None = None,
        before_screen: Any | None = None,
        consequential: bool = False,
        is_toggle: bool = False,
        expected_text: str | None = None,
        action_signature: str | None = None,
    ) -> RecoveryOutcome:
        """Re-observe without sending input, then classify into verified / failed / uncertain."""
        # Record uncertainty on guards before re-observing so nothing can sneak in a replay.
        if self.input_guard is not None:
            self.input_guard.mark_touch_uncertain()
        if consequential and self.loop_guard is not None and action_signature:
            self.loop_guard.record_uncertain_consequential(action_signature)

        # 1. Re-observe cleanly (read-only!)
        try:
            await reobserve()
        except Exception as exc:
            return RecoveryOutcome(
                outcome="uncertain",
                reconciled=False,
                retry_safe=False,
                requires_judgment=True,
                reason=f"reobserve_failed:{type(exc).__name__}",
                recovery_hint="Could not re-observe device state after uncertain action. Do not retry blindly.",
            )

        # Observation succeeded; clear single-driver pending lock ONLY if not consequential or reconciled below.
        cond = TypedCondition.from_dict(postcondition)

        # 2. Check partial text entry explicitly (never blindly retype!)
        if expected_text is not None and target_control is not None and world.snapshot is not None:
            same = match_same_control(target_control, world.snapshot)
            if same is not None and same.value is not None:
                actual = same.value
                if actual == expected_text:
                    if self.input_guard is not None:
                        self.input_guard.reconcile_after_observation()
                    ver = VerificationResult(
                        met=True,
                        outcome="verified",
                        channel="ax_state" if same.source in ("ax", "fused") else "ocr",
                        confidence=0.98,
                        matched_ref=same.ref,
                        evidence={"reconciled_value": actual if not same.redacted else "[redacted]"},
                    )
                    return RecoveryOutcome(
                        outcome="verified",
                        reconciled=True,
                        retry_safe=False,
                        requires_judgment=False,
                        verification=ver,
                        reason="reobserved_exact_text_match",
                    )
                if actual and expected_text and (
                    expected_text.startswith(actual) or actual.startswith(expected_text[: min(4, len(expected_text))])
                ):
                    if self.input_guard is not None:
                        self.input_guard.reconcile_after_observation()
                    return RecoveryOutcome(
                        outcome="failed",
                        reconciled=True,
                        retry_safe=False,
                        requires_judgment=True,
                        reason="partial_input_detected",
                        recovery_hint="Partial text landed in the field. Inspect before editing; do not blindly retype.",
                        evidence={"actual_length": len(actual), "expected_length": len(expected_text)},
                    )

        # 3. Evaluate postcondition against fresh observation
        ver = self.verifier.evaluate(
            cond,
            world,
            target_control=target_control,
            before_screen=before_screen,
        )
        if ver.met:
            if self.input_guard is not None:
                self.input_guard.reconcile_after_observation()
            return RecoveryOutcome(
                outcome="verified",
                reconciled=True,
                retry_safe=False,
                requires_judgment=False,
                verification=ver,
                reason="reobserved_postcondition_met",
            )

        # 4. Consequential actions NEVER become retry_safe after an uncertain dispatch
        if consequential:
            return RecoveryOutcome(
                outcome="uncertain",
                reconciled=False,
                retry_safe=False,
                requires_judgment=True,
                verification=ver,
                reason="uncertain_consequential_action",
                recovery_hint="Consequential action had an uncertain outcome. Inspect the screen and confirm with the owner; never replay automatically.",
            )

        # 5. For toggles (e.g. alarm switch), check if the control is provably still in its pre-action state
        if is_toggle and target_control is not None and world.snapshot is not None:
            same = match_same_control(target_control, world.snapshot)
            before_checked = parse_checked_state(target_control)
            after_checked = parse_checked_state(same) if same is not None else None
            if same is not None and before_checked is not None and after_checked is before_checked:
                # Fresh AX proves the switch did NOT flip -> failed (not uncertain), still requires explicit decision
                if self.input_guard is not None:
                    self.input_guard.reconcile_after_observation()
                return RecoveryOutcome(
                    outcome="failed",
                    reconciled=True,
                    retry_safe=False,
                    requires_judgment=True,
                    verification=ver,
                    reason="toggle_unchanged_after_reobserve",
                    recovery_hint="Re-observation confirmed the switch state did not change. Inspect for obstructions before retrying.",
                )
            return RecoveryOutcome(
                outcome="uncertain",
                reconciled=False,
                retry_safe=False,
                requires_judgment=True,
                verification=ver,
                reason="toggle_state_unconfirmed",
                recovery_hint="Could not confirm whether the toggle flipped. Never blindly retry a toggle.",
            )

        # 6. Unverifiable screen (canvas/game): don't spin or pretend it failed
        if ver.unverifiable:
            if self.input_guard is not None:
                self.input_guard.reconcile_after_observation()
            return RecoveryOutcome(
                outcome="uncertain",
                reconciled=False,
                retry_safe=False,
                requires_judgment=True,
                verification=ver,
                reason=ver.reason or "unverifiable_outcome",
                recovery_hint="Screen has no AX or readable text to confirm the result. Inspect the returned image.",
            )

        # 7. Non-consequential, non-toggle action with fresh evidence showing it did not take effect
        if ver.outcome == "failed" and ver.confidence >= 0.8:
            if self.input_guard is not None:
                self.input_guard.reconcile_after_observation()
            return RecoveryOutcome(
                outcome="failed",
                reconciled=True,
                retry_safe=True,
                requires_judgment=False,
                verification=ver,
                reason=ver.reason or "reobserved_condition_unmet",
                recovery_hint="Fresh observation confirmed the action did not achieve the postcondition.",
            )

        return RecoveryOutcome(
            outcome="uncertain",
            reconciled=False,
            retry_safe=False,
            requires_judgment=True,
            verification=ver,
            reason=ver.reason or "outcome_unestablished",
            recovery_hint="Inspect fresh observations before taking another action.",
        )
