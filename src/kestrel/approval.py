"""Engine-enforced approvals for consequential actions.

Model-supplied authorization flags are stripped at the engine boundary. Only an
explicit decision from the trusted host channel (desktop app or operator CLI)
can grant a single-use, context-bound approval.
"""

from dataclasses import dataclass
import hashlib
import json
import secrets
import threading
import time
from typing import Literal

from .config import needs_review
from .geometry import DEFAULT_GEOMETRY
from .targeting import overlapping_lines, same_content
from .workflow import visible_state

ApprovalStatus = Literal["pending", "approved", "denied", "expired", "consumed", "invalidated"]

DEFAULT_APPROVAL_TTL_S = 60.0
CONSEQUENTIAL_CONTROLS = frozenset({"paste", "search", "lock"})


class ApprovalError(RuntimeError):
    """Structured error raised when an action lacks a valid engine-issued grant."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ApprovalRequirement:
    required: bool
    reason: str = ""
    summary: str = ""
    target: str = ""
    content: str | None = None


@dataclass
class ApprovalRecord:
    approval_id: str
    session_id: str
    frame_id: str
    action_fingerprint: str
    screen_digest: str
    reason: str
    summary: str
    target: str
    content: str | None
    created_at: float
    expires_at: float
    status: ApprovalStatus = "pending"
    decided_at: float | None = None
    invalidation_reason: str | None = None
    recipient: str | None = None
    countdown_ms: int = 0
    requires_affirmative: bool = True

    def to_event(self) -> dict:
        out = {
            "approval_id": self.approval_id,
            "session_id": self.session_id,
            "frame_id": self.frame_id,
            "action_fingerprint": self.action_fingerprint,
            "reason": self.reason,
            "summary": self.summary,
            "target": self.target,
            "content": self.content,
            "status": self.status,
            "requires_affirmative": self.requires_affirmative,
            "expires_in_ms": max(0, round((self.expires_at - time.monotonic()) * 1000)),
            **({"invalidation_reason": self.invalidation_reason} if self.invalidation_reason else {}),
        }
        if self.recipient is not None:
            out["recipient"] = self.recipient
        if self.countdown_ms > 0:
            out["countdown_ms"] = self.countdown_ms
        return out


def strip_untrusted_authorization(action: dict) -> dict:
    """Remove any model-supplied authorization or internal approval bypass fields."""
    if not isinstance(action, dict):
        return action
    cleaned = {
        k: v
        for k, v in action.items()
        if k not in ("authorized", "_engine_approved", "_approval_grant")
    }
    if cleaned.get("op") == "batch" and isinstance(cleaned.get("steps"), list):
        cleaned["steps"] = [strip_untrusted_authorization(s) for s in cleaned["steps"]]
    return cleaned


def action_fingerprint(action: dict) -> str:
    """Canonical SHA-256 fingerprint binding an approval to the exact action."""
    op = action.get("op")
    normalized_op = "tap" if op == "verified_tap" else op
    keys = (
        "action",
        "ref",
        "label",
        "exact_label",
        "identifier",
        "role",
        "state",
        "index",
        "within",
        "recipient",
        "mode",
        "guard",
        "text",
        "x",
        "y",
        "to_x",
        "to_y",
        "field_box",
        "context_box",
        "region",
        "expect",
        "clipboard",
        "scope",
        "goal_action",
        "target",
        "precondition",
        "postcondition",
        "desired",
    )
    canonical = {"op": normalized_op, **{k: action[k] for k in keys if k in action}}
    blob = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def screen_digest(screen) -> str:
    """Deterministic digest of visible text lines and geometry below the status bar."""
    if screen is None:
        return "none"
    geom = getattr(screen, "geometry", DEFAULT_GEOMETRY)
    status_bar = geom.status_bar_height
    rows = [
        [l.text.strip(), round(l.center[0]), round(l.center[1])]
        for l in getattr(screen, "lines", ())
        if l.center[1] >= status_bar
    ]
    payload = json.dumps({"size": list(geom.size), "rows": rows}, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def classify_action(action: dict, screen=None) -> ApprovalRequirement:
    """Determine whether an action requires engine-enforced host approval."""
    op = action.get("op")
    if op == "batch":
        for step in action.get("steps", ()):
            req = classify_action(step, screen=screen)
            if req.required:
                return ApprovalRequirement(
                    required=True,
                    reason="batch_consequential_forbidden",
                    summary=f"Batch contains consequential step ({req.summary})",
                    target=req.target,
                    content=req.content,
                )
        return ApprovalRequirement(False)

    if op == "set_all":
        target = action.get("target") or {}
        for k in ("label", "exact_label", "within"):
            val = target.get(k)
            if isinstance(val, str) and needs_review(val):
                return ApprovalRequirement(
                    required=True,
                    reason="batch_consequential_forbidden",
                    summary=f"set_all cannot target consequential control '{val}'",
                    target=val,
                )
        return ApprovalRequirement(False)

    if op == "goal":
        target = action.get("target") or {}
        label = target.get("exact_label") or target.get("label") or ""
        if isinstance(label, str) and label and needs_review(label):
            return ApprovalRequirement(
                required=True,
                reason="consequential_control",
                summary=f"Goal action on '{label}'",
                target=label,
                content=action.get("text"),
            )
        if action.get("goal_action") == "type" and action.get("mode") == "submit":
            return ApprovalRequirement(
                required=True,
                reason="consequential_return_submit",
                summary=f"Submit text via goal in '{label or target.get('ref') or 'field'}'",
                target=label or target.get("ref") or "field",
                content=action.get("text"),
            )
        return ApprovalRequirement(False)

    if op == "read_clipboard":
        return ApprovalRequirement(required=True, reason="read_clipboard",
                                   summary="Return copied text to the MCP client, which may send it to its provider.")

    if op == "verified_tap" or (op == "tap" and "field_box" in action):
        return ApprovalRequirement(
            required=True,
            reason="verified_field_commit",
            summary=f"Tap committing control at ({action.get('x')}, {action.get('y')}) under '{action.get('guard', '')}'",
            target=f"{action.get('guard') or action.get('label') or 'Screen'} @ ({action.get('x')}, {action.get('y')})",
            content=action.get("text"),
        )

    if op == "tap":
        label = action.get("exact_label") or action.get("label") or ""
        if label and needs_review(label):
            return ApprovalRequirement(
                required=True,
                reason="consequential_control",
                summary=f"Tap '{label}'",
                target=action.get("recipient") or action.get("guard") or label,
                content=action.get("text"),
            )
        if screen is not None and "x" in action and "y" in action:
            overlaps = overlapping_lines(screen, (action["x"], action["y"]), pad=8)
            for line in overlaps:
                if needs_review(line.text):
                    return ApprovalRequirement(
                        required=True,
                        reason="consequential_control",
                        summary=f"Tap '{line.text}' at ({action['x']}, {action['y']})",
                        target=line.text,
                    )
        if action.get("strict"):
            return ApprovalRequirement(
                required=True,
                reason="strict_tap_review",
                summary=f"Strict tap at ({action.get('x')}, {action.get('y')}) guarded by '{action.get('guard', '')}'",
                target=f"{action.get('guard') or action.get('label') or 'Screen'} @ ({action.get('x')}, {action.get('y')})",
            )

    if op == "type" and action.get("mode") == "submit":
        return ApprovalRequirement(
            required=True,
            reason="consequential_return_submit",
            summary=f"Submit text in '{action.get('label') or action.get('ref') or 'field'}'",
            target=action.get("recipient") or action.get("guard") or action.get("label") or "field",
            content=action.get("text"),
        )

    if op == "control" and action.get("action") in CONSEQUENTIAL_CONTROLS:
        act = action["action"]
        return ApprovalRequirement(
            required=True,
            reason=f"consequential_control_{act}",
            summary=f"Execute device control '{act}'",
            target=action.get("guard") or act,
            content=action.get("text"),
        )

    return ApprovalRequirement(False)


class ApprovalManager:
    """Engine-side single-use approval ledger bound to session, frame, action, and context."""

    def __init__(self, ttl_s: float = DEFAULT_APPROVAL_TTL_S):
        self._ttl_s = ttl_s
        self._lock = threading.Lock()
        self._records: dict[str, ApprovalRecord] = {}
        self._screens: dict[str, object] = {}

    def request_approval(
        self,
        session_id: str,
        frame_id: str,
        action: dict,
        screen=None,
        requirement: ApprovalRequirement | None = None,
        ttl_s: float | None = None,
        recipient: str | None = None,
        countdown_ms: int = 0,
    ) -> ApprovalRecord:
        req = requirement or classify_action(action, screen=screen)
        now = time.monotonic()
        aid = "apr_" + secrets.token_hex(8)
        record = ApprovalRecord(
            approval_id=aid,
            session_id=session_id,
            frame_id=frame_id,
            action_fingerprint=action_fingerprint(action),
            screen_digest=screen_digest(screen),
            reason=req.reason or "consequential_action",
            summary=req.summary or f"Approve {action.get('op')}",
            target=req.target,
            content=req.content,
            created_at=now,
            expires_at=now + (self._ttl_s if ttl_s is None else ttl_s),
            status="pending",
            recipient=recipient or action.get("recipient") or action.get("guard"),
            countdown_ms=max(0, int(countdown_ms)),
            requires_affirmative=True,
        )
        with self._lock:
            self._records[aid] = record
            self._screens[aid] = screen
        return record

    def pending_records(self) -> list[ApprovalRecord]:
        with self._lock:
            return [r for r in self._records.values() if r.status == "pending"]

    def decide(
        self,
        approval_id: str,
        decision: Literal["approve", "deny"],
        *,
        session_id: str | None = None,
        frame_id: str | None = None,
    ) -> ApprovalRecord:
        if decision not in ("approve", "deny"):
            raise ApprovalError("invalid_decision", f"Unsupported approval decision: {decision}")
        now = time.monotonic()
        with self._lock:
            record = self._records.get(approval_id)
            if record is None:
                raise ApprovalError("approval_not_found", f"Unknown approval_id: {approval_id}")
            if record.status != "pending":
                raise ApprovalError(
                    f"approval_{record.status}",
                    f"Approval {approval_id} is already {record.status}",
                )
            if now >= record.expires_at:
                record.status = "expired"
                record.invalidation_reason = "timeout"
                raise ApprovalError("approval_expired", f"Approval {approval_id} expired before decision")
            if session_id is not None and record.session_id != session_id:
                raise ApprovalError("approval_session_mismatch", "Approval belongs to a different session")
            if frame_id is not None and record.frame_id != frame_id:
                raise ApprovalError("approval_frame_mismatch", "Approval does not match the current frame")
            record.status = "approved" if decision == "approve" else "denied"
            record.decided_at = now
            return record

    def verify_and_consume(
        self,
        approval_id: str | None,
        *,
        session_id: str,
        frame_id: str,
        action: dict,
        current_screen,
    ) -> ApprovalRecord:
        """Recheck every binding right before input dispatch and consume single-use authority."""
        if not approval_id:
            raise ApprovalError("approval_required", "Consequential action requires explicit host approval")
        now = time.monotonic()
        fp = action_fingerprint(action)
        with self._lock:
            record = self._records.get(approval_id)
            reviewed_screen = self._screens.get(approval_id)
            if record is None:
                raise ApprovalError("approval_not_found", f"Unknown approval_id: {approval_id}")
            if record.status == "consumed":
                raise ApprovalError("approval_already_used", "Approvals are single-use and cannot be replayed")
            if record.status == "denied":
                raise ApprovalError("approval_denied", "Action was denied by the host")
            if record.status == "invalidated":
                raise ApprovalError(
                    "approval_invalidated",
                    f"Approval was invalidated ({record.invalidation_reason or 'revoked'})",
                )
            if record.status == "expired" or now >= record.expires_at:
                record.status = "expired"
                record.invalidation_reason = "timeout"
                raise ApprovalError("approval_expired", "Approval expired before dispatch")
            if record.status != "approved":
                raise ApprovalError("approval_pending", "Approval has not been granted yet")
            if record.session_id != session_id:
                raise ApprovalError("approval_session_mismatch", "Approval session does not match")
            if record.frame_id != frame_id:
                raise ApprovalError("approval_frame_mismatch", "Screen frame changed since approval")
            if record.action_fingerprint != fp:
                raise ApprovalError("approval_action_mismatch", "Action differs from the approved request")

            if current_screen is not None:
                risks = set(visible_state(current_screen)) & {"authentication", "interruption"}
                if risks:
                    record.status = "invalidated"
                    record.invalidation_reason = "handoff_required"
                    raise ApprovalError("approval_context_changed", "Handoff screen appeared before dispatch")
                if reviewed_screen is not None:
                    if not same_content(reviewed_screen, current_screen):
                        record.status = "invalidated"
                        record.invalidation_reason = "screen_changed"
                        raise ApprovalError("approval_context_changed", "Screen content changed after approval")
                elif screen_digest(current_screen) != record.screen_digest:
                    record.status = "invalidated"
                    record.invalidation_reason = "screen_changed"
                    raise ApprovalError("approval_context_changed", "Screen digest changed after approval")

            record.status = "consumed"
            self._screens.pop(approval_id, None)
            return record

    def invalidate_session(self, session_id: str, reason: str = "session_changed") -> int:
        count = 0
        with self._lock:
            for aid, record in self._records.items():
                if record.session_id == session_id and record.status in ("pending", "approved"):
                    record.status = "invalidated"
                    record.invalidation_reason = reason
                    self._screens.pop(aid, None)
                    count += 1
        return count

    def revoke_all(self, reason: str = "interrupted") -> int:
        count = 0
        with self._lock:
            for aid, record in self._records.items():
                if record.status in ("pending", "approved"):
                    record.status = "invalidated"
                    record.invalidation_reason = reason
                    self._screens.pop(aid, None)
                    count += 1
        return count

    def get(self, approval_id: str) -> ApprovalRecord | None:
        with self._lock:
            return self._records.get(approval_id)
