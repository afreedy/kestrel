"""Streaming action parser, speech speculation, corrections, multi-provider config, and task context.

Implements Items 30-34 of the Kestrel upgrade plan:
  30. ActionStreamParser: parse completed action lines as model output streams,
      validate against policy/screen, drop incomplete/cancelled/stale lines.
  31. SpeechSpeculator: prepare observations and resolve app names on partial
      transcripts; allow unambiguous reversible navigation only when enabled;
      hold text entry and consequential actions for final transcript.
  32. VoiceCorrectionController & LocalVoiceCommand: interrupt plan on new speech,
      invalidate pending approvals, resume from observed progress, handle local
      Stop/Home/scroll post-transcription, keep UI/physical Stop independent.
  33. AgentRuntimeConfig: separate ASR from action models, local vs cloud provider
      selection, hard action/call/time/cost caps, consent-gated provider switch
      with already-dispatched input reconciliation.
  34. TaskContext: ephemeral in-memory goal, selected app, approved scope,
      completed steps, and unsent draft state without persisting raw private data.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
import secrets
import time
from typing import Any, Literal

from .approval import ApprovalManager, classify_action, strip_untrusted_authorization
from .config import needs_review
from .execution import SingleInputDriverGuard
from .interrupt import InterruptController
from .snapshot import ScreenSnapshot, provider_disclosure
from .validator import validate

# ---------------------------------------------------------------------------
# Item 30: Streaming completed-line action parser & policy validator
# ---------------------------------------------------------------------------

_COMPACT_TAP_REF_RE = re.compile(r"^tap\s+(s\d+:\d+)(?:\s+.*)?$", re.I)
_COMPACT_TAP_LABEL_RE = re.compile(r'^tap\s+"([^"]+)"$', re.I)
_COMPACT_TYPE_REF_RE = re.compile(r'^type\s+(s\d+:\d+)\s+"(.+)"$', re.I)
_COMPACT_SWIPE_RE = re.compile(r"^swipe\s+(up|down|left|right)$", re.I)
_COMPACT_OPEN_RE = re.compile(r"^(?:open|launch)\s+(.+)$", re.I)
_COMPACT_HOME_RE = re.compile(r"^home$", re.I)
_COMPACT_DONE_RE = re.compile(r"^done(?:\s+.*)?$", re.I)


@dataclass(frozen=True)
class ParsedStreamAction:
    raw_line: str
    action: dict[str, Any] | None
    status: Literal["accepted", "dropped_stale", "dropped_cancelled", "dropped_invalid", "needs_approval", "done"]
    reason: str | None = None
    generation: int = 0
    observation_id: str | None = None


def parse_action_line(line: str) -> dict[str, Any] | None:
    """Parse one completed NDJSON or compact line into a Kestrel action dict."""
    s = line.strip()
    if not s or s.startswith("#") or s.startswith("//"):
        return None
    if s.startswith("{") and s.endswith("}"):
        try:
            obj = json.loads(s)
            if isinstance(obj, dict) and isinstance(obj.get("op"), str):
                return obj
        except json.JSONDecodeError:
            return None
        return None
    if _COMPACT_DONE_RE.match(s):
        return {"op": "_done"}
    if _COMPACT_HOME_RE.match(s):
        return {"op": "control", "action": "home", "strict": True}
    m = _COMPACT_TAP_REF_RE.match(s)
    if m:
        return {"op": "tap", "ref": m.group(1)}
    m = _COMPACT_TAP_LABEL_RE.match(s)
    if m:
        return {"op": "tap", "label": m.group(1)}
    m = _COMPACT_TYPE_REF_RE.match(s)
    if m:
        return {"op": "type", "ref": m.group(1), "text": m.group(2)}
    m = _COMPACT_SWIPE_RE.match(s)
    if m:
        return {"op": "swipe", "direction": m.group(1).lower()}
    m = _COMPACT_OPEN_RE.match(s)
    if m:
        return {"op": "launch", "app": m.group(1).strip().strip('"')}
    return None


class ActionStreamParser:
    """Incremental line parser for streamed model outputs with generation & policy gating (Item 30)."""

    def __init__(
        self,
        *,
        interrupts: InterruptController,
        start_generation: int | None = None,
        expected_observation_id: str | None = None,
    ):
        self._interrupts = interrupts
        self._start_gen = interrupts.generation if start_generation is None else start_generation
        self._expected_obs = expected_observation_id
        self._buffer = ""
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True
        self._buffer = ""

    def _validate_line(
        self,
        raw_line: str,
        *,
        current_snapshot: ScreenSnapshot | None = None,
    ) -> ParsedStreamAction | None:
        s = raw_line.strip()
        if not s:
            return None
        if self._cancelled or self._interrupts.generation != self._start_gen:
            return ParsedStreamAction(
                raw_line=s,
                action=None,
                status="dropped_cancelled",
                reason="stream_cancelled_or_interrupted",
                generation=self._interrupts.generation,
            )
        if (
            self._expected_obs is not None
            and current_snapshot is not None
            and current_snapshot.observation_id != self._expected_obs
        ):
            return ParsedStreamAction(
                raw_line=s,
                action=None,
                status="dropped_stale",
                reason=f"screen_changed:{self._expected_obs}->{current_snapshot.observation_id}",
                generation=self._interrupts.generation,
                observation_id=current_snapshot.observation_id,
            )
        parsed = parse_action_line(s)
        if parsed is None:
            return ParsedStreamAction(
                raw_line=s,
                action=None,
                status="dropped_invalid",
                reason="unparseable_action_line",
                generation=self._interrupts.generation,
            )
        if parsed.get("op") == "_done":
            return ParsedStreamAction(
                raw_line=s,
                action=None,
                status="done",
                generation=self._interrupts.generation,
            )
        clean = strip_untrusted_authorization(parsed)
        try:
            geom = current_snapshot.geometry if current_snapshot is not None else None
            if geom is not None:
                validate(clean, geometry=geom)
            else:
                validate(clean)
        except ValueError as exc:
            return ParsedStreamAction(
                raw_line=s,
                action=None,
                status="dropped_invalid",
                reason=str(exc),
                generation=self._interrupts.generation,
            )
        # Check reference freshness if action targets a ref on a snapshot
        if clean.get("ref") and current_snapshot is not None:
            obs_prefix = str(clean["ref"]).split(":", 1)[0]
            if obs_prefix != current_snapshot.observation_id:
                return ParsedStreamAction(
                    raw_line=s,
                    action=None,
                    status="dropped_stale",
                    reason=f"stale_ref:{clean['ref']}",
                    generation=self._interrupts.generation,
                    observation_id=current_snapshot.observation_id,
                )
        req = classify_action(clean)
        if req.required:
            return ParsedStreamAction(
                raw_line=s,
                action=clean,
                status="needs_approval",
                reason=req.reason,
                generation=self._interrupts.generation,
                observation_id=current_snapshot.observation_id if current_snapshot else None,
            )
        return ParsedStreamAction(
            raw_line=s,
            action=clean,
            status="accepted",
            generation=self._interrupts.generation,
            observation_id=current_snapshot.observation_id if current_snapshot else None,
        )

    def feed(
        self,
        delta: str,
        *,
        current_snapshot: ScreenSnapshot | None = None,
    ) -> list[ParsedStreamAction]:
        """Feed a streamed text chunk; emit only completed lines validated against current state."""
        if self._cancelled or self._interrupts.generation != self._start_gen:
            self._buffer = ""
            return []
        self._buffer += delta
        results: list[ParsedStreamAction] = []
        while "\n" in self._buffer or "\r" in self._buffer:
            idx_n = self._buffer.find("\n")
            idx_r = self._buffer.find("\r")
            candidates = [i for i in (idx_n, idx_r) if i >= 0]
            cut = min(candidates)
            line = self._buffer[:cut]
            advance = cut + 2 if self._buffer[cut : cut + 2] == "\r\n" else cut + 1
            self._buffer = self._buffer[advance:]
            item = self._validate_line(line, current_snapshot=current_snapshot)
            if item is not None:
                results.append(item)
        return results

    def finish(
        self,
        *,
        current_snapshot: ScreenSnapshot | None = None,
        drop_incomplete: bool = True,
    ) -> list[ParsedStreamAction]:
        """Finalize stream; incomplete trailing fragments are dropped safely by default."""
        rem = self._buffer.strip()
        self._buffer = ""
        if not rem:
            return []
        if drop_incomplete and rem.startswith("{") and not rem.endswith("}"):
            return [
                ParsedStreamAction(
                    raw_line=rem,
                    action=None,
                    status="dropped_invalid",
                    reason="incomplete_trailing_json",
                    generation=self._interrupts.generation,
                )
            ]
        item = self._validate_line(rem, current_snapshot=current_snapshot)
        return [item] if item is not None else []


# ---------------------------------------------------------------------------
# Item 32: Local deterministic voice commands & correction controller
# ---------------------------------------------------------------------------

_FILLER_WORDS = frozenset({"please", "ok", "okay", "now", "just", "um", "uh", "hey", "kestrel"})


def normalize_utterance(text: str) -> str:
    tokens = re.findall(r"[a-z0-9]+", text.casefold().replace("'", "").replace("\u2019", ""))
    out: list[str] = []
    for tok in tokens:
        if tok in _FILLER_WORDS:
            continue
        if out and out[-1] == tok:
            continue
        out.append(tok)
    return " ".join(out)


def match_local_voice_command(utterance: str) -> Literal["stop", "home", "scroll_down", "scroll_up"] | None:
    """Match whole-utterance local commands post-transcription (Item 32)."""
    norm = normalize_utterance(utterance)
    if norm in ("stop", "stop it", "cancel", "cancel it", "cancel that", "never mind", "nevermind", "halt"):
        return "stop"
    if norm in ("home", "go home", "home screen"):
        return "home"
    if norm in ("scroll down", "page down"):
        return "scroll_down"
    if norm in ("scroll up", "page up"):
        return "scroll_up"
    return None


# ---------------------------------------------------------------------------
# Item 31: Partial-speech speculative preparation
# ---------------------------------------------------------------------------

_OPEN_APP_RE = re.compile(r"\b(?:open|launch|switch\s+to|go\s+to)\s+([a-z0-9][a-z0-9\s.&'-]{1,28})", re.I)
_CONSEQUENTIAL_SPEECH_RE = re.compile(
    r"\b(?:send|pay|buy|purchase|delete|remove|erase|post|publish|submit|transfer|order|confirm|text|type|message|write|reply)\b",
    re.I,
)


@dataclass(frozen=True)
class SpeculativePlan:
    prepare_observation: bool
    resolved_app: tuple[str, str] | None = None  # (name, bundle_id)
    permitted_action: dict[str, Any] | None = None
    held_reason: str | None = None


class SpeechSpeculator:
    """Prepares observations and unambiguous reversible app launches during partial speech (Item 31)."""

    def __init__(self, installed_apps: list[tuple[str, str]] | None = None, *, speculative_navigation: bool = False):
        self.installed_apps = list(installed_apps or [])
        self.speculative_navigation = speculative_navigation

    def resolve_app_in_transcript(self, text: str) -> tuple[tuple[str, str] | None, str | None]:
        m = _OPEN_APP_RE.search(text)
        if not m:
            return None, None
        raw_phrase = m.group(1).strip()
        # Trim trailing instruction clauses ("open Settings and check wifi" -> "Settings")
        candidate = re.split(r"\b(?:and|then|to|in|on|for|search|find|check)\b", raw_phrase, maxsplit=1, flags=re.I)[0].strip()
        if not candidate:
            return None, None
        cf = candidate.casefold()
        exact = [pair for pair in self.installed_apps if pair[0].casefold() == cf]
        if len(exact) == 1:
            return exact[0], None
        if len(exact) > 1:
            return None, "ambiguous_app"
        prefix = [pair for pair in self.installed_apps if pair[0].casefold().startswith(cf)]
        if len(prefix) == 1 and len(cf) >= 3:
            return prefix[0], None
        if len(prefix) > 1:
            return None, "ambiguous_app"
        return None, None

    def evaluate_partial(self, transcript: str, *, is_final: bool = False) -> SpeculativePlan:
        if not transcript.strip():
            return SpeculativePlan(prepare_observation=False)
        app_pair, err = self.resolve_app_in_transcript(transcript)
        if is_final:
            return SpeculativePlan(
                prepare_observation=True,
                resolved_app=app_pair,
                permitted_action=({"op": "launch", "bundle": app_pair[1]} if app_pair else None),
                held_reason=err,
            )
        # Partial transcript: NEVER allow text entry or consequential actions
        if _CONSEQUENTIAL_SPEECH_RE.search(transcript):
            return SpeculativePlan(
                prepare_observation=True,
                resolved_app=app_pair,
                permitted_action=None,
                held_reason="held_for_final_transcript",
            )
        if app_pair and self.speculative_navigation:
            return SpeculativePlan(
                prepare_observation=True,
                resolved_app=app_pair,
                permitted_action={"op": "launch", "bundle": app_pair[1]},
                held_reason=None,
            )
        return SpeculativePlan(
            prepare_observation=True,
            resolved_app=app_pair,
            permitted_action=None,
            held_reason="speculative_navigation_disabled" if app_pair else err,
        )


# ---------------------------------------------------------------------------
# Item 34: Ephemeral task context (no raw private screens/messages persisted)
# ---------------------------------------------------------------------------

@dataclass
class DraftState:
    app_bundle: str | None = None
    recipient_label: str | None = None
    has_unsent_text: bool = False
    char_count: int = 0
    control_ref: str | None = None


@dataclass
class TaskContext:
    task_id: str = field(default_factory=lambda: "task_" + secrets.token_hex(4))
    goal: str = ""
    selected_app: str | None = None
    approved_scope: dict[str, Any] = field(default_factory=dict)
    completed_steps: list[dict[str, Any]] = field(default_factory=list)
    draft: DraftState | None = None
    corrections: list[str] = field(default_factory=list)
    ephemeral_only: bool = True

    def record_step(self, op: str, *, verified: bool, target_summary: str = "") -> None:
        self.completed_steps.append(
            {
                "op": op,
                "verified": verified,
                "target": target_summary[:80],
                "ts_ms": int(time.time() * 1000),
            }
        )
        if len(self.completed_steps) > 40:
            self.completed_steps.pop(0)

    def apply_correction(self, new_instruction: str) -> None:
        self.corrections.append(new_instruction.strip()[:240])
        self.goal = new_instruction.strip()[:240]
        self.approved_scope.clear()

    def update_draft(
        self,
        *,
        app_bundle: str | None,
        recipient_label: str | None = None,
        text_length: int = 0,
        control_ref: str | None = None,
    ) -> None:
        self.draft = DraftState(
            app_bundle=app_bundle,
            recipient_label=recipient_label[:64] if recipient_label else None,
            has_unsent_text=text_length > 0,
            char_count=text_length,
            control_ref=control_ref,
        )

    def safe_summary(self) -> dict[str, Any]:
        """Privacy-safe task summary; never includes raw screenshots or message text."""
        return {
            "task_id": self.task_id,
            "selected_app": self.selected_app,
            "completed_steps": len(self.completed_steps),
            "has_unsent_draft": bool(self.draft and self.draft.has_unsent_text),
            "corrections_count": len(self.corrections),
            "ephemeral_only": self.ephemeral_only,
        }


class VoiceCorrectionController:
    """Coordinates speech interruptions, approval invalidation, and independent UI Stop (Item 32)."""

    def __init__(
        self,
        *,
        interrupts: InterruptController,
        approvals: ApprovalManager,
        speculator: SpeechSpeculator | None = None,
    ):
        self.interrupts = interrupts
        self.approvals = approvals
        self.speculator = speculator or SpeechSpeculator()
        self.context = TaskContext()
        self.active_parser: ActionStreamParser | None = None

    def trigger_independent_stop(self, reason: str = "ui_stop") -> dict[str, Any]:
        """Physical/UI stop path completely independent of speech recognition."""
        if self.active_parser is not None:
            self.active_parser.cancel()
            self.active_parser = None
        receipt = self.interrupts.stop(reason)
        self.approvals.revoke_all(reason)
        return {
            "stopped": True,
            "reason": receipt.reason,
            "generation": receipt.generation,
            "source": "independent_ui_stop",
        }

    def handle_transcript(self, text: str, *, is_final: bool) -> dict[str, Any]:
        local_cmd = match_local_voice_command(text)
        if local_cmd == "stop":
            if self.active_parser is not None:
                self.active_parser.cancel()
                self.active_parser = None
            receipt = self.interrupts.stop("voice_stop")
            self.approvals.revoke_all("voice_stop")
            return {"handled_locally": True, "command": "stop", "generation": receipt.generation}
        if is_final and local_cmd in ("home", "scroll_down", "scroll_up"):
            action_map = {
                "home": {"op": "control", "action": "home", "strict": True},
                "scroll_down": {"op": "swipe", "direction": "up"},
                "scroll_up": {"op": "swipe", "direction": "down"},
            }
            return {"handled_locally": True, "command": local_cmd, "action": action_map[local_cmd]}

        # New speech during an active task interrupts current plan and invalidates pending approvals
        interrupted = False
        if self.active_parser is not None or self.approvals.pending_records():
            if self.active_parser is not None:
                self.active_parser.cancel()
                self.active_parser = None
            self.interrupts.stop("new_speech_correction")
            self.approvals.revoke_all("new_speech_correction")
            interrupted = True

        plan = self.speculator.evaluate_partial(text, is_final=is_final)
        if plan.resolved_app:
            self.context.selected_app = plan.resolved_app[1]
        if is_final:
            self.context.apply_correction(text)
        return {
            "handled_locally": False,
            "is_final": is_final,
            "interrupted_prior_plan": interrupted,
            "prepare_observation": plan.prepare_observation,
            "resolved_app": list(plan.resolved_app) if plan.resolved_app else None,
            "permitted_action": plan.permitted_action,
            "held_reason": plan.held_reason,
            "task_context": self.context.safe_summary(),
        }


# ---------------------------------------------------------------------------
# Item 33: Configurable ASR + action models, hard caps, consent-gated switching
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ProviderSpec:
    name: str
    kind: Literal["asr", "action_model"]
    local_only: bool = False
    model_id: str = ""
    sends_screenshots: bool = False
    sends_text: bool = False
    sends_voice: bool = False

    def disclosure(self) -> dict[str, Any]:
        return provider_disclosure(
            self.name,
            sends_screenshots=self.sends_screenshots,
            sends_text=self.sends_text,
            sends_voice=self.sends_voice,
            local_only=self.local_only,
        )


@dataclass
class AgentBudget:
    max_actions: int = 24
    max_model_calls: int = 16
    max_duration_s: float = 120.0
    max_cost_usd: float = 0.50
    actions_used: int = 0
    model_calls_used: int = 0
    cost_usd_used: float = 0.0
    started_at: float = field(default_factory=time.monotonic)

    def check(self) -> tuple[bool, str | None]:
        if self.actions_used >= self.max_actions:
            return False, "max_actions_exceeded"
        if self.model_calls_used >= self.max_model_calls:
            return False, "max_model_calls_exceeded"
        if (time.monotonic() - self.started_at) >= self.max_duration_s:
            return False, "max_duration_exceeded"
        if self.cost_usd_used >= self.max_cost_usd:
            return False, "max_cost_exceeded"
        return True, None

    def record_action(self) -> None:
        self.actions_used += 1

    def record_model_call(self, cost_usd: float = 0.0) -> None:
        self.model_calls_used += 1
        self.cost_usd_used += max(0.0, float(cost_usd))


class AgentRuntimeConfig:
    """Separates ASR from action models, enforces caps, and gates provider switching (Item 33)."""

    def __init__(
        self,
        *,
        asr: ProviderSpec | None = None,
        action_model: ProviderSpec | None = None,
        budget: AgentBudget | None = None,
        input_guard: SingleInputDriverGuard | None = None,
    ):
        self.asr = asr or ProviderSpec(name="apple_speech", kind="asr", local_only=True, sends_voice=False)
        self.action_model = action_model or ProviderSpec(
            name="local_mcp_client", kind="action_model", local_only=True
        )
        self.budget = budget or AgentBudget()
        self.input_guard = input_guard or SingleInputDriverGuard("hid")
        self.consented_providers: set[str] = {self.asr.name, self.action_model.name}

    def grant_consent(self, provider_name: str) -> None:
        self.consented_providers.add(provider_name)

    def switch_provider(self, spec: ProviderSpec, *, observed_reconciled: bool = True) -> dict[str, Any]:
        """Switch ASR or action model only with user consent and reconciled pending input."""
        disc = spec.disclosure()
        if disc["requires_consent"] and spec.name not in self.consented_providers:
            raise PermissionError(
                f"Provider {spec.name} sends {disc['off_device_data']} off-device and requires explicit owner consent."
            )
        if self.input_guard.uncertain_pending:
            if not observed_reconciled:
                raise RuntimeError(
                    "Cannot switch providers while an already-dispatched input is unreconciled; observe first."
                )
            self.input_guard.reconcile_after_observation()
        if spec.kind == "asr":
            self.asr = spec
        else:
            self.action_model = spec
        return {"switched": True, "kind": spec.kind, "provider": spec.name, "disclosure": disc}
