"""Mac <-> Phone control handoff and single-input-owner enforcement (Item 41).

Ensures control transfers ONLY after:
  1. Active executor stops cleanly (InterruptController.stop)
  2. Pending input is reconciled (no uncertain touch in flight)
  3. A fresh screen observation is captured on the receiving side
Prevents concurrent Mac and phone input and never silently resumes after manual takeover.
"""

from __future__ import annotations

from dataclasses import dataclass
import threading
import time
from typing import Any, Literal

from .approval import ApprovalManager
from .execution import SingleInputDriverGuard
from .interrupt import InterruptController

ControlOwner = Literal["idle", "mac", "phone", "manual"]


class HandoffError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class HandoffState:
    owner: ControlOwner
    mac_required: bool
    manual_takeover: bool
    last_observation_id: str | None
    generation: int
    updated_at_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "owner": self.owner,
            "mac_required": self.mac_required,
            "manual_takeover": self.manual_takeover,
            "last_observation_id": self.last_observation_id,
            "generation": self.generation,
            "updated_at_ms": self.updated_at_ms,
        }


class HandoffCoordinator:
    """Thread-safe mutual-exclusion control coordinator between Mac, Phone, and Manual user."""

    def __init__(
        self,
        *,
        interrupts: InterruptController | None = None,
        approvals: ApprovalManager | None = None,
        input_guard: SingleInputDriverGuard | None = None,
        initial_owner: ControlOwner = "idle",
    ):
        self._lock = threading.Lock()
        self.interrupts = interrupts or InterruptController()
        self.approvals = approvals or ApprovalManager()
        self.input_guard = input_guard or SingleInputDriverGuard("hid")
        self._owner: ControlOwner = initial_owner
        self._manual_takeover = False
        self._last_observation_id: str | None = None
        self._generation = 0
        self._updated_ms = int(time.time() * 1000)

    def state(self) -> HandoffState:
        with self._lock:
            return HandoffState(
                owner=self._owner,
                mac_required=(self._owner == "mac"),
                manual_takeover=self._manual_takeover,
                last_observation_id=self._last_observation_id,
                generation=self._generation,
                updated_at_ms=self._updated_ms,
            )

    def assert_owner(self, actor: Literal["mac", "phone"]) -> None:
        with self._lock:
            if self._manual_takeover or self._owner == "manual":
                raise HandoffError(
                    "manual_takeover_active",
                    "Owner took manual control; do not resume until explicit handback with a fresh observation.",
                )
            if self._owner not in (actor, "idle"):
                raise HandoffError(
                    "concurrent_control_blocked",
                    f"Control currently belongs to {self._owner!r}; refusing concurrent input from {actor!r}.",
                )
            if self._owner == "idle":
                self._owner = actor
                self._updated_ms = int(time.time() * 1000)

    def mark_manual_takeover(self, reason: str = "manual_takeover") -> HandoffState:
        with self._lock:
            self.interrupts.stop(reason)
            self.approvals.revoke_all(reason)
            self._owner = "manual"
            self._manual_takeover = True
            self._generation += 1
            self._updated_ms = int(time.time() * 1000)
        return self.state()

    def transfer(
        self,
        target_owner: Literal["mac", "phone", "idle"],
        *,
        fresh_observation_id: str | None,
        input_reconciled: bool = True,
        explicit_handback: bool = False,
    ) -> HandoffState:
        """Transfer control safely after stopping current executor, reconciling input, and reading a fresh screen."""
        with self._lock:
            if self._manual_takeover and target_owner != "idle" and not explicit_handback:
                raise HandoffError(
                    "manual_takeover_requires_handback",
                    "Cannot silently resume after manual takeover; require explicit handback.",
                )
            if self.input_guard.uncertain_pending and not input_reconciled:
                raise HandoffError(
                    "pending_input_unreconciled",
                    "Pending touch is uncertain; reconcile on a fresh screen before transferring control.",
                )
            if target_owner != "idle" and not fresh_observation_id:
                raise HandoffError(
                    "fresh_observation_required",
                    "A fresh screen observation ID is required to complete control handoff.",
                )
            if target_owner != "idle" and fresh_observation_id == self._last_observation_id:
                raise HandoffError(
                    "stale_observation_for_handoff",
                    "Handoff requires a newer observation ID than the prior owner used.",
                )
            # 1. Stop current executor and revoke stale approvals
            self.interrupts.stop(f"handoff_to_{target_owner}")
            self.approvals.revoke_all(f"handoff_to_{target_owner}")
            # 2. Reconcile input guard
            if input_reconciled and self.input_guard.uncertain_pending:
                self.input_guard.reconcile_after_observation()
            # 3. Assign new owner and fresh observation anchor
            self._owner = target_owner
            self._manual_takeover = False
            if fresh_observation_id:
                self._last_observation_id = fresh_observation_id
            self._generation += 1
            self._updated_ms = int(time.time() * 1000)
        return self.state()
