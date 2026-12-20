"""Instant task interruption and generation-scoped cancellation."""

from dataclasses import dataclass, field
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Callable


@dataclass(frozen=True)
class StopReceipt:
    generation: int
    reason: str
    cancelled_turns: tuple[str, ...]
    discarded_queued: int
    ts_ms: int


@dataclass
class TaskScope:
    """Cancellation view for one active request or batch."""

    controller: "InterruptController"
    generation: int
    turn_id: str
    deadline: float | None = None
    marker_path: Path | None = None
    _local_cancelled: threading.Event = field(default_factory=threading.Event, repr=False)
    _local_reason: str | None = None

    def cancel(self, reason: str = "interrupted") -> None:
        if self._local_reason is None:
            self._local_reason = reason
        self._local_cancelled.set()
        if self.marker_path is not None:
            self.marker_path.unlink(missing_ok=True)

    @property
    def is_cancelled(self) -> bool:
        return self.stop_reason() is not None

    def stop_reason(self) -> str | None:
        if self._local_cancelled.is_set():
            return self._local_reason or "interrupted"
        ctrl_reason = self.controller.reason_for(self.generation, self.turn_id)
        if ctrl_reason is not None:
            return ctrl_reason
        if self.marker_path is not None and (not self.marker_path.exists() or os.getppid() == 1):
            return "interrupted"
        if self.deadline is not None and time.monotonic() >= self.deadline:
            return "budget_exhausted"
        return None

    def close(self) -> None:
        if self.marker_path is not None:
            self.marker_path.unlink(missing_ok=True)
        self.controller.finish_scope(self)


class InterruptController:
    """Thread-safe cancellation controller shared between reader and executor.

    `stop()` always runs immediately on the caller/reader thread without waiting
    for an active device action to finish. In-flight HID reports settle safely,
    while pre-input checks and queued actions are blocked immediately.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._generation = 0
        self._last_reason = "interrupted"
        self._scopes: dict[str, TaskScope] = {}
        self._markers: dict[str, Path] = {}
        self._on_stop: list[Callable[[str], None]] = []

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def register_on_stop(self, callback: Callable[[str], None]) -> None:
        with self._lock:
            if callback not in self._on_stop:
                self._on_stop.append(callback)

    def create_marker(self, key: str) -> Path:
        with tempfile.NamedTemporaryFile(prefix="kestrel-stop-", delete=False) as f:
            path = Path(f.name)
        with self._lock:
            if key in self._markers:
                path.unlink(missing_ok=True)
                raise ValueError(f"Duplicate active request id: {key}")
            self._markers[key] = path
        return path

    def get_marker(self, key: str) -> Path | None:
        with self._lock:
            return self._markers.get(key)

    def finish_marker(self, key: str) -> None:
        with self._lock:
            marker = self._markers.pop(key, None)
        if marker is not None:
            marker.unlink(missing_ok=True)

    def begin_scope(
        self,
        turn_id: str,
        *,
        budget_ms: int | None = None,
        marker_path: Path | None = None,
    ) -> TaskScope:
        deadline = time.monotonic() + (budget_ms / 1000.0) if budget_ms is not None else None
        with self._lock:
            scope = TaskScope(
                controller=self,
                generation=self._generation,
                turn_id=turn_id,
                deadline=deadline,
                marker_path=marker_path,
            )
            self._scopes[turn_id] = scope
            return scope

    def finish_scope(self, scope: TaskScope) -> None:
        with self._lock:
            if self._scopes.get(scope.turn_id) is scope:
                self._scopes.pop(scope.turn_id, None)

    def reason_for(self, generation: int, turn_id: str) -> str | None:
        with self._lock:
            if generation < self._generation:
                return self._last_reason
            scope = self._scopes.get(turn_id)
            if scope is not None and scope._local_cancelled.is_set():
                return scope._local_reason or "interrupted"
            return None

    def stop(self, reason: str = "interrupted", *, turn_id: str | None = None, discarded_queued: int = 0) -> StopReceipt:
        """Immediately revoke input permission for active scopes and markers."""
        callbacks: tuple[Callable[[str], None], ...]
        cancelled_turns: list[str] = []
        with self._lock:
            if turn_id is None:
                self._generation += 1
                self._last_reason = reason
                gen = self._generation
                for tid, scope in list(self._scopes.items()):
                    scope.cancel(reason)
                    cancelled_turns.append(tid)
                for _key, marker in list(self._markers.items()):
                    marker.unlink(missing_ok=True)
            else:
                gen = self._generation
                scope = self._scopes.get(turn_id)
                if scope is not None:
                    scope.cancel(reason)
                    cancelled_turns.append(turn_id)
                marker = self._markers.get(turn_id)
                if marker is not None:
                    marker.unlink(missing_ok=True)
            callbacks = tuple(self._on_stop)
        for cb in callbacks:
            try:
                cb(reason)
            except Exception:
                pass
        return StopReceipt(
            generation=gen,
            reason=reason,
            cancelled_turns=tuple(cancelled_turns),
            discarded_queued=discarded_queued,
            ts_ms=int(time.time() * 1000),
        )
