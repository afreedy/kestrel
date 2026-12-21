"""Versioned NDJSON sidecar protocol for desktop app <-> Kestrel engine communication.

Every line on stdin/stdout is a UTF-8 JSON object carrying `protocol_version` and
`type`. `task.stop`, `approval.decide`, and `preview.configure` run immediately on
the reader thread so interruption and UI controls stay responsive under load.
"""

from dataclasses import dataclass
import json
import queue
import secrets
import sys
import threading
import time
from typing import Any, Callable, Iterable, TextIO

from .agent_loop import ActionStreamParser, SpeechSpeculator, VoiceCorrectionController
from .approval import ApprovalError, ApprovalManager, classify_action, strip_untrusted_authorization
from .config import BUILD, PROTOCOL_VERSION, VERSION
from .handoff import HandoffCoordinator, HandoffError
from .interrupt import InterruptController
from .stream import PreviewConfig, PreviewStream

CLIENT_COMMANDS = frozenset(
    {
        "hello",
        "ping",
        "session.open",
        "session.close",
        "action.execute",
        "approval.decide",
        "task.stop",
        "task.pause",
        "task.resume",
        "preview.configure",
        "device.doctor",
        "voice.transcript",
        "stream.delta",
        "stream.finish",
        "handoff.request",
        "handoff.complete",
    }
)

SERVER_EVENTS = frozenset(
    {
        "engine.ready",
        "pong",
        "session.state",
        "observation",
        "preview.frame",
        "preview.state",
        "step.started",
        "step.finished",
        "approval.requested",
        "approval.resolved",
        "task.stopped",
        "task.paused",
        "task.resumed",
        "voice.update",
        "stream.parsed",
        "handoff.state",
        "action.receipt",
        "doctor.report",
        "error",
    }
)


def make_event(event_type: str, **fields: Any) -> dict:
    if event_type not in SERVER_EVENTS:
        raise ValueError(f"Unknown protocol event type: {event_type}")
    payload = {
        "protocol_version": PROTOCOL_VERSION,
        "type": event_type,
        "ts_ms": int(time.time() * 1000),
    }
    for key, value in fields.items():
        if value is not None:
            payload[key] = value
    return payload


def parse_command(raw_line: str) -> dict:
    msg = json.loads(raw_line)
    if not isinstance(msg, dict):
        raise ValueError("Protocol message must be a JSON object")
    version = msg.get("protocol_version", PROTOCOL_VERSION)
    if str(version).split(".")[0] != PROTOCOL_VERSION.split(".")[0]:
        raise ValueError(f"Incompatible protocol_version: {version} (expected {PROTOCOL_VERSION})")
    cmd_type = msg.get("type")
    if cmd_type not in CLIENT_COMMANDS:
        raise ValueError(f"Unknown command type: {cmd_type}")
    return msg


@dataclass(eq=False)
class QueuedCommand:
    cmd: dict
    enqueued_generation: int
    cancelled: bool = False


class EngineServer:
    """NDJSON command router with immediate reader-thread Stop and approval handling."""

    def __init__(
        self,
        *,
        executor: Callable[[dict, Any], dict],
        open_session: Callable[[dict, PreviewStream], dict] | None = None,
        close_session: Callable[[], None] | None = None,
        run_doctor: Callable[[dict], dict] | None = None,
        get_screen: Callable[[], Any] | None = None,
        interrupts: InterruptController | None = None,
        approvals: ApprovalManager | None = None,
        out: TextIO | None = None,
    ):
        self._executor = executor
        self._admission = threading.RLock()
        self._pending = []
        self._open_session = open_session
        self._close_session = close_session
        self._run_doctor = run_doctor
        self._get_screen = get_screen
        self.interrupts = interrupts or InterruptController()
        self.approvals = approvals or ApprovalManager()
        self.interrupts.register_on_stop(lambda reason: self.approvals.revoke_all(reason))
        self._out = out or sys.stdout
        self._write_lock = threading.Lock()
        self._queue: queue.Queue[QueuedCommand | None] = queue.Queue()
        self._session_id: str | None = None
        self._frame_id: str | None = None
        self._preview = PreviewStream(
            session_id="none",
            config=PreviewConfig(enabled=False),
            on_event=lambda payload: self.emit("preview.frame", **payload),
        )
        self._pause_event = threading.Event()
        self._pause_event.set()  # set == running, cleared == paused
        self.handoff = HandoffCoordinator(
            interrupts=self.interrupts,
            approvals=self.approvals,
            initial_owner="idle",
        )
        self.voice = VoiceCorrectionController(
            interrupts=self.interrupts,
            approvals=self.approvals,
            speculator=SpeechSpeculator(),
        )
        self._stream_parser: ActionStreamParser | None = None
        self._last_snapshot = None

    def emit(self, event_type: str, **fields: Any) -> dict:
        event = make_event(event_type, **fields)
        line = json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._write_lock:
            self._out.write(line)
            self._out.flush()
        return event

    def _drain_queued_actions(self, reason: str, turn_id=None) -> int:
        discarded = 0
        kept: list[QueuedCommand | None] = []
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            if item is None:
                kept.append(None)
                continue
            if item.cmd.get("type") == "action.execute" and (turn_id is None or item.cmd.get("turn_id") == turn_id):
                if item in self._pending:
                    self._pending.remove(item)
                discarded += 1
                self.emit(
                    "action.receipt",
                    request_id=item.cmd.get("request_id"),
                    session_id=self._session_id,
                    turn_id=item.cmd.get("turn_id"),
                    executed=False,
                    verified=False,
                    uncertain=False,
                    outcome="skipped",
                    error=reason,
                )
            else:
                kept.append(item)
        for item in kept:
            self._queue.put(item)
        return discarded

    def _handle_immediate(self, cmd: dict) -> bool:
        """Handle latency-critical commands on the reader thread. Returns True if handled."""
        cmd_type = cmd["type"]
        req_id = cmd.get("request_id")

        if cmd_type == "hello":
            self.emit(
                "engine.ready",
                request_id=req_id,
                version=VERSION,
                build=BUILD,
                capabilities={
                    "transports": ["usb", "wifi"],
                    "preview_transports": ["ndjson", "socket"],
                    "approvals": "engine_enforced",
                    "instant_stop": True,
                    "pause_resume": True,
                    "streaming_actions": True,
                    "voice_corrections": True,
                    "handoff": True,
                },
            )
            return True

        if cmd_type == "ping":
            self.emit("pong", request_id=req_id)
            return True

        if cmd_type == "task.stop":
            reason = str(cmd.get("reason") or "interrupted")
            turn_id = cmd.get("turn_id")
            with self._admission:
                self._pause_event.set()
                if self._stream_parser is not None:
                    self._stream_parser.cancel()
                    self._stream_parser = None
                for pending in self._pending:
                    if turn_id is None or pending.cmd.get("turn_id") == turn_id:
                        pending.cancelled = True
                receipt = self.interrupts.stop(reason, turn_id=turn_id)
                discarded = self._drain_queued_actions(reason, turn_id)
            self.emit(
                "task.stopped",
                request_id=req_id,
                session_id=self._session_id,
                turn_id=turn_id,
                reason=receipt.reason,
                generation=receipt.generation,
                cancelled_turns=list(receipt.cancelled_turns),
                discarded_queued=discarded,
            )
            return True

        if cmd_type == "task.pause":
            self._pause_event.clear()
            self.emit("task.paused", request_id=req_id, session_id=self._session_id, reason=str(cmd.get("reason") or "user_pause"))
            return True

        if cmd_type == "task.resume":
            self._pause_event.set()
            self.emit("task.resumed", request_id=req_id, session_id=self._session_id)
            return True

        if cmd_type == "voice.transcript":
            text = str(cmd.get("text") or "")
            is_final = bool(cmd.get("is_final", False))
            update = self.voice.handle_transcript(text, is_final=is_final)
            if update.get("handled_locally") and update.get("command") == "stop":
                self._pause_event.set()
                if self._stream_parser is not None:
                    self._stream_parser.cancel()
                    self._stream_parser = None
                with self._admission:
                    self._drain_queued_actions("voice_stop", None)
            self.emit("voice.update", request_id=req_id, session_id=self._session_id, **update)
            return True

        if cmd_type == "stream.delta":
            delta = str(cmd.get("delta") or "")
            turn_id = cmd.get("turn_id")
            if self._stream_parser is None:
                self._stream_parser = ActionStreamParser(
                    interrupts=self.interrupts,
                    expected_observation_id=cmd.get("observation_id"),
                )
            parsed = self._stream_parser.feed(delta, current_snapshot=self._last_snapshot)
            for item in parsed:
                self.emit(
                    "stream.parsed",
                    request_id=req_id,
                    session_id=self._session_id,
                    turn_id=turn_id,
                    status=item.status,
                    reason=item.reason,
                    action=item.action,
                    generation=item.generation,
                )
                if item.status == "accepted" and item.action is not None:
                    exec_cmd = {
                        "type": "action.execute",
                        "request_id": req_id,
                        "turn_id": turn_id,
                        "action": item.action,
                    }
                    with self._admission:
                        q_item = QueuedCommand(cmd=exec_cmd, enqueued_generation=self.interrupts.generation)
                        self._pending.append(q_item)
                        self._queue.put(q_item)
            return True

        if cmd_type == "stream.finish":
            turn_id = cmd.get("turn_id")
            if self._stream_parser is not None:
                parsed = self._stream_parser.finish(current_snapshot=self._last_snapshot)
                self._stream_parser = None
                for item in parsed:
                    self.emit(
                        "stream.parsed",
                        request_id=req_id,
                        session_id=self._session_id,
                        turn_id=turn_id,
                        status=item.status,
                        reason=item.reason,
                        action=item.action,
                        generation=item.generation,
                    )
            return True

        if cmd_type in ("handoff.request", "handoff.complete"):
            target_owner = str(cmd.get("target_owner") or "idle")
            try:
                if target_owner == "manual":
                    st = self.handoff.mark_manual_takeover(str(cmd.get("reason") or "manual_takeover"))
                else:
                    st = self.handoff.transfer(
                        target_owner,  # type: ignore[arg-type]
                        fresh_observation_id=cmd.get("fresh_observation_id"),
                        input_reconciled=bool(cmd.get("input_reconciled", True)),
                        explicit_handback=bool(cmd.get("explicit_handback", False)),
                    )
                self.emit("handoff.state", request_id=req_id, session_id=self._session_id, **st.to_dict())
            except HandoffError as exc:
                self.emit("error", request_id=req_id, code=exc.code, message=str(exc), recoverable=True)
            return True

        if cmd_type == "approval.decide":
            approval_id = cmd.get("approval_id")
            decision = cmd.get("decision")
            try:
                record = self.approvals.decide(
                    approval_id,
                    decision,
                    session_id=cmd.get("session_id"),
                    frame_id=cmd.get("frame_id"),
                )
                self.emit("approval.resolved", request_id=req_id, **record.to_event())
            except ApprovalError as exc:
                self.emit(
                    "error",
                    request_id=req_id,
                    code=exc.code,
                    message=str(exc),
                    recoverable=True,
                )
            return True

        if cmd_type == "preview.configure":
            try:
                stats = self._preview.configure(
                    enabled=cmd.get("enabled"),
                    max_fps=cmd.get("max_fps"),
                    quality=cmd.get("quality"),
                    transport=cmd.get("transport"),
                )
                self.emit("preview.state", request_id=req_id, session_id=self._session_id, **stats)
            except ValueError as exc:
                self.emit("error", request_id=req_id, code="invalid_preview_config", message=str(exc), recoverable=True)
            return True

        return False

    def _execute_item(self, item: QueuedCommand) -> None:
        cmd = item.cmd
        cmd_type = cmd["type"]
        req_id = cmd.get("request_id")

        if cmd_type == "device.doctor":
            if self._run_doctor is None:
                self.emit("error", request_id=req_id, code="doctor_unavailable", message="Doctor handler unavailable", recoverable=True)
                return
            report = self._run_doctor(cmd)
            self.emit("doctor.report", request_id=req_id, report=report)
            return

        if cmd_type == "session.open":
            if self._open_session is None:
                self.emit("error", request_id=req_id, code="session_unavailable", message="Session opener unavailable", recoverable=False)
                return
            self.emit("session.state", request_id=req_id, state="connecting")
            try:
                provisional_id = secrets.token_hex(4)
                self._preview.session_id = provisional_id
                preview_cfg = cmd.get("preview")
                if isinstance(preview_cfg, dict):
                    self._preview.configure(
                        enabled=preview_cfg.get("enabled"),
                        max_fps=preview_cfg.get("max_fps"),
                        quality=preview_cfg.get("quality"),
                        transport=preview_cfg.get("transport"),
                    )
                info = self._open_session(cmd, self._preview)
                self._session_id = info.get("session_id") or provisional_id
                self._preview.session_id = self._session_id
                self.emit(
                    "session.state",
                    request_id=req_id,
                    state="ready",
                    session_id=self._session_id,
                    transport=info.get("transport"),
                    capture=info.get("capture"),
                    geometry=info.get("geometry"),
                    preview=self._preview.stats(),
                )
            except Exception as exc:
                self.emit(
                    "error",
                    request_id=req_id,
                    code=type(exc).__name__,
                    message=str(exc),
                    recoverable=True,
                )
                self.emit("session.state", request_id=req_id, state="closed")
            return

        if cmd_type == "session.close":
            if self._session_id:
                self.approvals.invalidate_session(self._session_id, "session_closed")
            self._preview.stop()
            if self._close_session is not None:
                self._close_session()
            closed_id, self._session_id = self._session_id, None
            self._frame_id = None
            self.emit("session.state", request_id=req_id, state="closed", session_id=closed_id)
            return

        if cmd_type == "action.execute":
            while not self._pause_event.is_set() and not item.cancelled and item.enqueued_generation >= self.interrupts.generation:
                self._pause_event.wait(timeout=0.05)
            turn_id = str(cmd.get("turn_id") or ("turn_" + secrets.token_hex(4)))
            if item.cancelled or item.enqueued_generation < self.interrupts.generation:
                self.emit(
                    "action.receipt",
                    request_id=req_id,
                    session_id=self._session_id,
                    turn_id=turn_id,
                    executed=False,
                    verified=False,
                    uncertain=False,
                    outcome="skipped",
                    error="interrupted",
                )
                return

            raw_action = cmd.get("action")
            if not isinstance(raw_action, dict) or "op" not in raw_action:
                self.emit("error", request_id=req_id, code="invalid_action", message="action.execute requires action object with op", recoverable=True)
                return

            # Strip any model-supplied authorization at the engine boundary.
            action = strip_untrusted_authorization(raw_action)
            current_screen = self._get_screen() if self._get_screen else None
            req = classify_action(action, screen=current_screen)
            approval_id = cmd.get("approval_id")

            if req.required:
                if req.reason == "batch_consequential_forbidden":
                    self.emit(
                        "action.receipt",
                        request_id=req_id,
                        session_id=self._session_id,
                        turn_id=turn_id,
                        executed=False,
                        verified=False,
                        uncertain=False,
                        outcome="refused",
                        error=req.reason,
                        message=req.summary,
                    )
                    return
                if not approval_id:
                    record = self.approvals.request_approval(
                        session_id=self._session_id or "default",
                        frame_id=action.get("frame") or self._frame_id or "none",
                        action=action,
                        screen=current_screen,
                        requirement=req,
                    )
                    self.emit("approval.requested", request_id=req_id, turn_id=turn_id, **record.to_event())
                    self.emit(
                        "action.receipt",
                        request_id=req_id,
                        session_id=self._session_id,
                        turn_id=turn_id,
                        executed=False,
                        verified=False,
                        uncertain=False,
                        outcome="approval_required",
                        approval_id=record.approval_id,
                        error="approval_required",
                    )
                    return
                try:
                    self.approvals.verify_and_consume(
                        approval_id,
                        session_id=self._session_id or "default",
                        frame_id=action.get("frame") or self._frame_id or "none",
                        action=action,
                        current_screen=current_screen,
                    )
                    action = dict(action, _engine_approved=True)
                except ApprovalError as exc:
                    self.emit(
                        "action.receipt",
                        request_id=req_id,
                        session_id=self._session_id,
                        turn_id=turn_id,
                        executed=False,
                        verified=False,
                        uncertain=False,
                        outcome="refused",
                        error=exc.code,
                        message=str(exc),
                    )
                    return

            with self._admission:
                if item.cancelled or item.enqueued_generation < self.interrupts.generation:
                    self.emit("action.receipt", request_id=req_id, turn_id=turn_id,
                              executed=False, verified=False, uncertain=False,
                              outcome="skipped", error="interrupted")
                    return
                scope = self.interrupts.begin_scope(turn_id, budget_ms=action.get("budget_ms"))
            step_id = "step_" + secrets.token_hex(4)
            self.emit(
                "step.started",
                request_id=req_id,
                session_id=self._session_id,
                turn_id=turn_id,
                step_id=step_id,
                op=action.get("op"),
            )
            try:
                if scope.is_cancelled:
                    result = {"error": scope.stop_reason(), "executed": False}
                else:
                    result = self._executor(action, scope)
            except Exception as exc:
                result = {"error": type(exc).__name__, "message": str(exc), "executed": False, "uncertain": True}
            finally:
                scope.close()

            if result.get("session"):
                self._session_id = result["session"]
            if result.get("frame"):
                self._frame_id = result["frame"]
            if result.get("frame") and ("lines" in result or result.get("lines_unchanged")):
                self.emit(
                    "observation",
                    request_id=req_id,
                    session_id=self._session_id,
                    turn_id=turn_id,
                    step_id=step_id,
                    frame_id=result.get("frame"),
                    size=result.get("size"),
                    lines=result.get("lines"),
                    lines_unchanged=result.get("lines_unchanged"),
                    warnings=result.get("warnings"),
                    received_ns=result.get("received_ns"),
                )

            executed = bool(result.get("executed"))
            verified = bool(result.get("verified"))
            uncertain = bool(result.get("uncertain"))
            error = result.get("error")
            if uncertain:
                outcome = "uncertain"
            elif error == "interrupted":
                outcome = "interrupted"
            elif error:
                outcome = "failed"
            elif verified:
                outcome = "verified"
            elif executed:
                outcome = "executed"
            else:
                outcome = "observed"

            self.emit(
                "step.finished",
                request_id=req_id,
                session_id=self._session_id,
                turn_id=turn_id,
                step_id=step_id,
                op=action.get("op"),
                executed=executed,
                verified=verified,
                uncertain=uncertain,
                outcome=outcome,
                error=error,
            )
            self.emit(
                "action.receipt",
                request_id=req_id,
                session_id=self._session_id,
                turn_id=turn_id,
                step_id=step_id,
                frame_id=result.get("frame"),
                executed=executed,
                verified=verified,
                uncertain=uncertain,
                outcome=outcome,
                error=error,
                recovery=result.get("recovery"),
                checkpoint=result.get("checkpoint"),
                steps=result.get("steps"),
                result={k: v for k, v in result.items() if k not in ("jpeg", "previews", "crop")},
            )

    def _worker_loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            try:
                try:
                    self._execute_item(item)
                finally:
                    with self._admission:
                        if item in self._pending:
                            self._pending.remove(item)
            except Exception as exc:
                self.emit("error", code=type(exc).__name__, message=str(exc), recoverable=False)

    def serve(self, lines: Iterable[str]) -> None:
        worker = threading.Thread(target=self._worker_loop, name="kestrel-engine-exec", daemon=True)
        worker.start()
        try:
            for raw in lines:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    cmd = parse_command(raw)
                except (ValueError, json.JSONDecodeError) as exc:
                    self.emit("error", code="invalid_message", message=str(exc), recoverable=True)
                    continue
                if self._handle_immediate(cmd):
                    continue
                with self._admission:
                    item = QueuedCommand(cmd=cmd, enqueued_generation=self.interrupts.generation)
                    if cmd["type"] == "action.execute":
                        self._pending.append(item)
                    self._queue.put(item)
        except BaseException:
            self.interrupts.stop("eof")
            raise
        finally:
            self._queue.put(None)
            worker.join(timeout=60)
            if worker.is_alive():
                self.interrupts.stop("eof")
                worker.join(timeout=5)
            self._preview.stop()
            if self._close_session is not None:
                try:
                    self._close_session()
                except Exception:
                    pass
