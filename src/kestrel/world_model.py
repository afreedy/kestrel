"""Shared, versioned device world model with multi-source freshness and disagreement tracking.

Separates perception sources (AX, video, still, OCR, pixel analysis) so each
carries its own timestamp, input_generation, coverage, and validity. Components
(resolver, guards, verifier, recovery, goal executor) read from one consistent
WorldModel instead of probing the device independently.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import time
from typing import Any, Callable, Literal

from .ax_remote import AXTreeSnapshot
from .geometry import DEFAULT_GEOMETRY, ScreenGeometry
from .screen import region_p90_diff
from .snapshot import ControlNode, ModalState, ScreenSnapshot, build_snapshot

PerceptionSource = Literal["ax", "video", "still", "ocr", "pixel"]
CoverageLevel = Literal["full", "partial", "truncated", "none"]
AgreementStatus = Literal["ok", "stale", "conflicting"]


@dataclass(frozen=True)
class SourceObservation:
    """Versioned metadata for a single perception channel."""

    source: PerceptionSource
    observed_at_ns: int
    input_generation: int
    frame_id: str | None = None
    coverage: CoverageLevel = "full"
    valid: bool = True
    latency_ms: float = 0.0
    warnings: tuple[str, ...] = ()
    stale_reason: str | None = None

    def age_ms(self, now_ns: int | None = None) -> float:
        ref = time.monotonic_ns() if now_ns is None else now_ns
        return round(max(0.0, (ref - self.observed_at_ns) / 1e6), 1)

    def to_dict(self, *, now_ns: int | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {
            "source": self.source,
            "age_ms": self.age_ms(now_ns),
            "input_generation": self.input_generation,
            "coverage": self.coverage,
            "valid": self.valid,
            "latency_ms": round(self.latency_ms, 1),
        }
        if self.frame_id:
            out["frame_id"] = self.frame_id
        if self.warnings:
            out["warnings"] = list(self.warnings)
        if self.stale_reason:
            out["stale_reason"] = self.stale_reason
        return out


@dataclass
class SourceHealth:
    """Rolling health metrics for one perception source."""

    source: PerceptionSource
    mode: str = "default"
    healthy: bool = True
    consecutive_failures: int = 0
    total_reads: int = 0
    total_failures: int = 0
    last_latency_ms: float = 0.0
    last_observed_ns: int = 0
    last_coverage: CoverageLevel = "none"
    last_error: str | None = None

    def record_success(self, *, latency_ms: float, coverage: CoverageLevel, observed_at_ns: int, mode: str | None = None) -> None:
        self.healthy = True
        self.consecutive_failures = 0
        self.total_reads += 1
        self.last_latency_ms = latency_ms
        self.last_observed_ns = observed_at_ns
        self.last_coverage = coverage
        self.last_error = None
        if mode is not None:
            self.mode = mode

    def record_failure(self, error: str) -> None:
        self.consecutive_failures += 1
        self.total_failures += 1
        self.last_error = error
        if self.consecutive_failures >= 2:
            self.healthy = False

    def to_dict(self, *, now_ns: int | None = None) -> dict[str, Any]:
        age = None
        if self.last_observed_ns:
            ref = time.monotonic_ns() if now_ns is None else now_ns
            age = round(max(0.0, (ref - self.last_observed_ns) / 1e6), 1)
        out: dict[str, Any] = {
            "source": self.source,
            "mode": self.mode,
            "healthy": self.healthy,
            "coverage": self.last_coverage,
            "latency_ms": round(self.last_latency_ms, 1),
            "consecutive_failures": self.consecutive_failures,
        }
        if age is not None:
            out["age_ms"] = age
        if self.last_error:
            out["last_error"] = self.last_error
        return out


@dataclass(frozen=True)
class VisualState:
    """Visual state extracted from the latest video/still frame without requiring OCR."""

    frame_id: str | None
    observed_at_ns: int
    input_generation: int
    capture_mode: Literal["video", "still"] = "video"
    motion_p90: int = 0
    top_banner_p90: int = 0
    stable: bool = True
    stable_since_ns: int = 0
    overlay_detected: bool = False
    interruptions: tuple[str, ...] = ()
    ocr_ran: bool = False

    def age_ms(self, now_ns: int | None = None) -> float:
        ref = time.monotonic_ns() if now_ns is None else now_ns
        return round(max(0.0, (ref - self.observed_at_ns) / 1e6), 1)

    def stable_for_ms(self, now_ns: int | None = None) -> float:
        if not self.stable or not self.stable_since_ns:
            return 0.0
        ref = time.monotonic_ns() if now_ns is None else now_ns
        return round(max(0.0, (ref - self.stable_since_ns) / 1e6), 1)

    def to_dict(self, *, now_ns: int | None = None) -> dict[str, Any]:
        return {
            "frame_id": self.frame_id,
            "capture_mode": self.capture_mode,
            "age_ms": self.age_ms(now_ns),
            "input_generation": self.input_generation,
            "motion_p90": self.motion_p90,
            "top_banner_p90": self.top_banner_p90,
            "stable": self.stable,
            "stable_for_ms": self.stable_for_ms(now_ns),
            "overlay_detected": self.overlay_detected,
            "interruptions": list(self.interruptions),
            "ocr_ran": self.ocr_ran,
        }


@dataclass(frozen=True)
class SourceAgreementReport:
    """Result of cross-checking AX and visual observations for freshness and conflict."""

    status: AgreementStatus
    reason: str | None = None
    refresh_sources: tuple[PerceptionSource, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def _ax_coverage(ax_tree: AXTreeSnapshot | None) -> CoverageLevel:
    if ax_tree is None or not ax_tree.nodes:
        return "none"
    if ax_tree.truncated:
        return "truncated"
    if len(ax_tree.nodes) <= 3:
        return "partial"
    return "full"


def _box_overlaps(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
    return not (a[2] <= b[0] or a[0] >= b[2] or a[3] <= b[1] or a[1] >= b[3])


def _extract_screen_interruptions(screen: Any) -> tuple[str, ...]:
    if screen is None:
        return ()
    from .workflow import visible_state

    found: list[str] = []
    states = set(visible_state(screen))
    if "authentication" in states:
        found.append("authentication_prompt")
    if "permission" in states:
        found.append("permission_dialog")
    if "interruption" in states:
        found.append("system_alert")
    return tuple(found)


class WorldModel:
    """Single versioned device state shared across perception, guards, verification, and goals."""

    def __init__(self, geometry: ScreenGeometry = DEFAULT_GEOMETRY):
        self.geometry = geometry
        self.input_generation: int = 0
        self.version: int = 0
        self._snapshot_seq: int = 0
        self._latest_snapshot: ScreenSnapshot | None = None
        self._previous_snapshot: ScreenSnapshot | None = None
        self._latest_ax: AXTreeSnapshot | None = None
        self._latest_screen: Any | None = None
        self._previous_thumb: Any | None = None
        self._ax_baseline_thumb: Any | None = None
        self._ax_baseline_gen: int = -1
        self._visual_state: VisualState | None = None
        self._observations: dict[PerceptionSource, SourceObservation] = {}
        self._health: dict[PerceptionSource, SourceHealth] = {
            src: SourceHealth(source=src) for src in ("ax", "video", "still", "ocr", "pixel")
        }
        self._cond: asyncio.Condition | None = None
        self._cond_loop: asyncio.AbstractEventLoop | None = None
        self._expected_bundle: str | None = None

    def _get_condition(self) -> asyncio.Condition:
        loop = asyncio.get_running_loop()
        if self._cond is None or self._cond_loop is not loop:
            self._cond = asyncio.Condition()
            self._cond_loop = loop
        return self._cond

    def _notify_waiters(self) -> None:
        if self._cond is None or self._cond_loop is None:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            return
        if running is not self._cond_loop:
            return

        async def _pulse():
            async with self._cond:
                self._cond.notify_all()

        running.create_task(_pulse())

    @property
    def snapshot(self) -> ScreenSnapshot | None:
        return self._latest_snapshot

    @property
    def previous_snapshot(self) -> ScreenSnapshot | None:
        return self._previous_snapshot

    @property
    def latest_ax(self) -> AXTreeSnapshot | None:
        return self._latest_ax

    @property
    def latest_screen(self) -> Any | None:
        return self._latest_screen

    @property
    def visual_state(self) -> VisualState | None:
        return self._visual_state

    def observation(self, source: PerceptionSource) -> SourceObservation | None:
        return self._observations.get(source)

    def health(self, source: PerceptionSource) -> SourceHealth:
        return self._health[source]

    def set_expected_bundle(self, bundle_id: str | None) -> None:
        self._expected_bundle = bundle_id

    def advance_input_generation(self, reason: str = "input") -> int:
        """Advance input generation and mark earlier observations as pre-input without erasing them."""
        self.input_generation += 1
        self.version += 1
        for src, obs in list(self._observations.items()):
            self._observations[src] = SourceObservation(
                source=obs.source,
                observed_at_ns=obs.observed_at_ns,
                input_generation=obs.input_generation,
                frame_id=obs.frame_id,
                coverage=obs.coverage,
                valid=False,
                latency_ms=obs.latency_ms,
                warnings=obs.warnings,
                stale_reason=reason,
            )
        self._notify_waiters()
        return self.input_generation

    def record_source_failure(self, source: PerceptionSource, error: str) -> None:
        self._health[source].record_failure(error)

    def ingest_ax(
        self,
        ax_tree: AXTreeSnapshot,
        *,
        mode: str | None = None,
        rebuild_snapshot: bool = True,
        frame_id: str | None = None,
        observation_seq: int | None = None,
    ) -> ScreenSnapshot | None:
        """Record a new AX tree observation (from live subscription or explicit snapshot)."""
        now_ns = ax_tree.arrived_ns or time.monotonic_ns()
        cov = _ax_coverage(ax_tree)
        obs = SourceObservation(
            source="ax",
            observed_at_ns=now_ns,
            input_generation=self.input_generation,
            frame_id=frame_id or (self._visual_state.frame_id if self._visual_state else None),
            coverage=cov,
            valid=True,
            latency_ms=ax_tree.latency_ms,
            warnings=ax_tree.warnings,
        )
        self._latest_ax = ax_tree
        self._observations["ax"] = obs
        self._health["ax"].record_success(
            latency_ms=ax_tree.latency_ms,
            coverage=cov,
            observed_at_ns=now_ns,
            mode=mode or ax_tree.mode,
        )
        if self._previous_thumb is not None:
            self._ax_baseline_thumb = self._previous_thumb
            self._ax_baseline_gen = self.input_generation
        self.version += 1
        snap = None
        if rebuild_snapshot:
            seq = observation_seq if observation_seq is not None else self._next_seq()
            # Only fuse with a full OCR Screen (never a raw PixelFrame or un-OCRed Screen)
            screen_for_fusion = (
                self._latest_screen
                if (
                    self._latest_screen is not None
                    and hasattr(self._latest_screen, "lines")
                    and getattr(self._latest_screen, "ocr_ran", True)
                )
                else None
            )
            snap = build_snapshot(
                observation_seq=seq,
                input_generation=self.input_generation,
                frame_id=obs.frame_id,
                geometry=self.geometry,
                ax_tree=ax_tree,
                screen=screen_for_fusion,
                expected_bundle=self._expected_bundle,
            )
            self._previous_snapshot = self._latest_snapshot
            self._latest_snapshot = snap
        self._notify_waiters()
        return snap

    def ingest_frame(
        self,
        screen: Any,
        *,
        frame_id: str | None = None,
        capture_mode: Literal["video", "still"] = "video",
        ocr_ran: bool | None = None,
        rebuild_snapshot: bool = False,
        observation_seq: int | None = None,
    ) -> VisualState:
        """Ingest a frame/Screen into the world model. Capturing a frame does NOT require OCR."""
        now_ns = getattr(screen, "arrived_ns", None) or time.monotonic_ns()
        if hasattr(screen, "geometry") and isinstance(screen.geometry, ScreenGeometry):
            self.geometry = screen.geometry

        # Motion measurement ignores status bar clock by default.
        motion_p90 = 0
        top_banner_p90 = 0
        frame_obj = getattr(screen, "frame", None)
        thumb = getattr(screen, "thumb", None)
        if thumb is None and frame_obj is not None:
            thumb = getattr(frame_obj, "thumb", None)
        if thumb is not None and self._previous_thumb is not None:
            y0 = self.geometry.status_bar_height + 4
            motion_p90 = region_p90_diff(
                self._previous_thumb,
                thumb,
                [(0, y0, self.geometry.width, self.geometry.height)],
                geometry=self.geometry,
            )
            banner_bottom = min(self.geometry.height, max(y0 + 80, 170))
            top_banner_p90 = region_p90_diff(
                self._previous_thumb,
                thumb,
                [(0, y0, self.geometry.width, banner_bottom)],
                geometry=self.geometry,
            )
        if thumb is not None:
            self._previous_thumb = thumb

        has_lines = bool(getattr(screen, "lines", None))
        screen_ocr_ran = getattr(screen, "ocr_ran", None)
        if ocr_ran is not None:
            did_ocr = bool(ocr_ran)
        elif screen_ocr_ran is not None:
            did_ocr = bool(screen_ocr_ran)
        else:
            did_ocr = has_lines
        interruptions = _extract_screen_interruptions(screen) if did_ocr else ()
        overlay_detected = bool(interruptions)
        stable = motion_p90 <= 4
        if stable and self._visual_state is not None and self._visual_state.stable:
            stable_since = self._visual_state.stable_since_ns or now_ns
        elif stable:
            stable_since = now_ns
        else:
            stable_since = 0

        vis = VisualState(
            frame_id=frame_id,
            observed_at_ns=now_ns,
            input_generation=self.input_generation,
            capture_mode=capture_mode,
            motion_p90=motion_p90,
            top_banner_p90=top_banner_p90,
            stable=stable,
            stable_since_ns=stable_since,
            overlay_detected=overlay_detected,
            interruptions=interruptions,
            ocr_ran=did_ocr,
        )
        self._latest_screen = screen
        self._visual_state = vis
        self._observations[capture_mode] = SourceObservation(
            source=capture_mode,
            observed_at_ns=now_ns,
            input_generation=self.input_generation,
            frame_id=frame_id,
            coverage="full",
            valid=True,
            latency_ms=float(getattr(screen, "capture_ms", 0.0) or 0.0),
        )
        self._health[capture_mode].record_success(
            latency_ms=float(getattr(screen, "capture_ms", 0.0) or 0.0),
            coverage="full",
            observed_at_ns=now_ns,
            mode=capture_mode,
        )
        if did_ocr:
            ocr_ms = float(getattr(screen, "ocr_ms", 0.0) or 0.0)
            self._observations["ocr"] = SourceObservation(
                source="ocr",
                observed_at_ns=now_ns,
                input_generation=self.input_generation,
                frame_id=frame_id,
                coverage="full" if has_lines else "partial",
                valid=True,
                latency_ms=ocr_ms,
            )
            self._health["ocr"].record_success(
                latency_ms=ocr_ms,
                coverage="full" if has_lines else "partial",
                observed_at_ns=now_ns,
                mode="vision_ocr",
            )
        self._observations["pixel"] = SourceObservation(
            source="pixel",
            observed_at_ns=now_ns,
            input_generation=self.input_generation,
            frame_id=frame_id,
            coverage="full" if thumb is not None else "none",
            valid=thumb is not None,
        )
        if thumb is not None:
            self._health["pixel"].record_success(
                latency_ms=0.0, coverage="full", observed_at_ns=now_ns, mode="thumb_diff"
            )

        self.version += 1
        if rebuild_snapshot:
            seq = observation_seq if observation_seq is not None else self._next_seq()
            ax_for_fusion = (
                self._latest_ax
                if (
                    self._latest_ax is not None
                    and self._observations.get("ax") is not None
                    and self._observations["ax"].input_generation == self.input_generation
                )
                else None
            )
            snap = build_snapshot(
                observation_seq=seq,
                input_generation=self.input_generation,
                frame_id=frame_id,
                geometry=self.geometry,
                ax_tree=ax_for_fusion,
                screen=screen,
                expected_bundle=self._expected_bundle,
            )
            self._previous_snapshot = self._latest_snapshot
            self._latest_snapshot = snap
        self._notify_waiters()
        return vis

    def ingest_snapshot(
        self,
        snapshot: ScreenSnapshot,
        *,
        ax_tree: AXTreeSnapshot | None = None,
        screen: Any | None = None,
        capture_mode: Literal["video", "still"] = "video",
    ) -> ScreenSnapshot:
        """Ingest a fused ScreenSnapshot alongside its raw AX and visual sources."""
        now_ns = time.monotonic_ns()
        self.geometry = snapshot.geometry
        if screen is not None:
            self.ingest_frame(screen, frame_id=snapshot.frame_id, capture_mode=capture_mode, rebuild_snapshot=False)
        if ax_tree is not None:
            cov = _ax_coverage(ax_tree)
            ax_ns = ax_tree.arrived_ns or now_ns
            self._latest_ax = ax_tree
            self._observations["ax"] = SourceObservation(
                source="ax",
                observed_at_ns=ax_ns,
                input_generation=snapshot.input_generation,
                frame_id=snapshot.frame_id,
                coverage=cov,
                valid=snapshot.input_generation == self.input_generation,
                latency_ms=ax_tree.latency_ms,
                warnings=ax_tree.warnings,
            )
            self._health["ax"].record_success(
                latency_ms=ax_tree.latency_ms,
                coverage=cov,
                observed_at_ns=ax_ns,
                mode=ax_tree.mode,
            )
            if self._previous_thumb is not None:
                self._ax_baseline_thumb = self._previous_thumb
                self._ax_baseline_gen = self.input_generation
        self._previous_snapshot = self._latest_snapshot
        self._latest_snapshot = snapshot
        self._snapshot_seq = max(self._snapshot_seq, snapshot.observation_seq)
        self.version += 1
        self._notify_waiters()
        return snapshot

    def needs_lazy_ocr(
        self,
        target_control: ControlNode | None = None,
        *,
        banner_threshold: int = 24,
        target_threshold: int = 24,
    ) -> str | None:
        """Decide whether lazy Vision OCR is needed (missing/sparse AX or unexpected pixel change)."""
        vis = self._visual_state
        if vis is not None and vis.ocr_ran:
            return None
        ax_obs = self._observations.get("ax")
        if ax_obs is None or ax_obs.coverage in ("none", "partial"):
            return "ax_missing" if ax_obs is None or ax_obs.coverage == "none" else "ax_sparse"
        if vis is not None and vis.input_generation == self.input_generation:
            if vis.top_banner_p90 >= banner_threshold:
                return "unexpected_banner_pixels"
            if (
                target_control is not None
                and target_control.visible_bounds is not None
                and self._ax_baseline_thumb is not None
                and self._ax_baseline_gen == self.input_generation
                and self._previous_thumb is not None
                and self._previous_thumb is not self._ax_baseline_thumb
            ):
                delta = region_p90_diff(
                    self._ax_baseline_thumb,
                    self._previous_thumb,
                    [target_control.visible_bounds],
                    geometry=self.geometry,
                )
                if delta >= target_threshold:
                    return "target_pixels_changed"
        return None

    def _next_seq(self) -> int:
        self._snapshot_seq += 1
        return self._snapshot_seq

    def check_source_agreement(
        self,
        control: ControlNode | None = None,
        *,
        max_ax_age_ms: float = 2500.0,
        max_visual_age_ms: float = 2500.0,
        require_fresh_generation: bool = True,
        now_ns: int | None = None,
    ) -> SourceAgreementReport:
        """Cross-check AX and visual observations for freshness, overlays, and text conflicts."""
        ref_ns = time.monotonic_ns() if now_ns is None else now_ns
        ax_obs = self._observations.get("ax")
        vis_obs = self._observations.get("video") or self._observations.get("still")
        ocr_obs = self._observations.get("ocr")

        # 1. Visual overlay / interruption that AX may have missed (single-app AX gap)
        if self._visual_state is not None and self._visual_state.interruptions:
            return SourceAgreementReport(
                status="conflicting",
                reason="visual_interruption_overlay",
                details={"interruptions": list(self._visual_state.interruptions)},
            )
        if self._latest_snapshot is not None and (
            set(self._latest_snapshot.interruptions) & {"authentication_prompt", "system_alert", "permission_dialog"}
        ):
            return SourceAgreementReport(
                status="conflicting",
                reason="snapshot_interruption_active",
                details={"interruptions": list(self._latest_snapshot.interruptions)},
            )

        # 2. Control-level fusion disagreement (AX vs Vision OCR mismatch on the target control)
        if control is not None and control.disagreement:
            return SourceAgreementReport(
                status="conflicting",
                reason=control.disagreement,
                details={"ref": control.ref, "label": control.label, "source": control.source},
            )

        # 3. Fresher OCR contradicts an older AX control at the target bounds (e.g. sheet appeared)
        if (
            control is not None
            and control.source == "ax"
            and control.visible_bounds is not None
            and ax_obs is not None
            and ocr_obs is not None
            and ocr_obs.observed_at_ns > ax_obs.observed_at_ns
            and self._latest_screen is not None
        ):
            overlay_terms = {"cancel", "confirm", "allow", "don't allow", "delete", "erase"}
            ctrl_lbl = (control.label or "").strip().casefold()
            for line in getattr(self._latest_screen, "lines", ()):
                txt = line.text.strip().casefold()
                if txt in overlay_terms and txt != ctrl_lbl:
                    if _box_overlaps(control.visible_bounds, line.box) or (
                        ocr_obs.observed_at_ns - ax_obs.observed_at_ns > 250_000_000
                    ):
                        return SourceAgreementReport(
                            status="conflicting",
                            reason="fresher_visual_overlay_contradicts_ax",
                            refresh_sources=("ax",),
                            details={
                                "ax_age_ms": ax_obs.age_ms(ref_ns),
                                "ocr_age_ms": ocr_obs.age_ms(ref_ns),
                                "visual_text": line.text,
                            },
                        )

        # 4. Freshness checks across input generations and age budgets
        stale_sources: list[PerceptionSource] = []
        if ax_obs is not None:
            if (require_fresh_generation and ax_obs.input_generation < self.input_generation) or ax_obs.age_ms(ref_ns) > max_ax_age_ms:
                stale_sources.append("ax")
        if vis_obs is not None:
            if (require_fresh_generation and vis_obs.input_generation < self.input_generation) or vis_obs.age_ms(ref_ns) > max_visual_age_ms:
                stale_sources.append(vis_obs.source)
        if stale_sources:
            return SourceAgreementReport(
                status="stale",
                reason="stale_observations",
                refresh_sources=tuple(stale_sources),
                details={
                    "input_generation": self.input_generation,
                    "sources": {s: self._observations[s].to_dict(now_ns=ref_ns) for s in stale_sources},
                },
            )

        return SourceAgreementReport(status="ok")

    async def wait_for_condition(
        self,
        predicate: Callable[[WorldModel], Any],
        *,
        timeout_s: float = 3.0,
        settle_ms: float | None = None,
        poll_fn: Callable[[], Any] | None = None,
        poll_interval_s: float = 0.08,
    ) -> tuple[Any, bool, float]:
        """Event-driven wait: returns as soon as predicate is met or screen settles without it.

        Returns `(last_eval, timed_out_or_settled, elapsed_ms)`.
        """
        t0 = time.monotonic()
        deadline = t0 + max(0.05, timeout_s)
        cond = self._get_condition()

        while True:
            result = predicate(self)
            met = bool(getattr(result, "met", result))
            if met:
                return result, False, round((time.monotonic() - t0) * 1000.0, 1)

            # Early exit when screen has visibly settled past settle_ms after input generation
            if (
                settle_ms is not None
                and self._visual_state is not None
                and self._visual_state.input_generation == self.input_generation
                and self._visual_state.stable
                and self._visual_state.stable_for_ms() >= settle_ms
                and (time.monotonic() - t0) * 1000.0 >= settle_ms
            ):
                return result, False, round((time.monotonic() - t0) * 1000.0, 1)

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return result, True, round((time.monotonic() - t0) * 1000.0, 1)

            prev_version = self.version
            if poll_fn is not None:
                maybe_coro = poll_fn()
                if asyncio.iscoroutine(maybe_coro):
                    await maybe_coro
                if self.version != prev_version:
                    continue

            wait_slice = min(remaining, poll_interval_s if poll_fn is not None else remaining)
            try:
                async with cond:
                    await asyncio.wait_for(cond.wait(), timeout=wait_slice)
            except TimeoutError:
                pass

    def summary(self, *, now_ns: int | None = None) -> dict[str, Any]:
        ref_ns = time.monotonic_ns() if now_ns is None else now_ns
        return {
            "input_generation": self.input_generation,
            "version": self.version,
            "observation_id": self._latest_snapshot.observation_id if self._latest_snapshot else None,
            "bundle_id": self._latest_snapshot.app.get("bundle_id") if self._latest_snapshot else None,
            "modal_state": self._latest_snapshot.modal_state if self._latest_snapshot else "none",
            "sources": {k: v.to_dict(now_ns=ref_ns) for k, v in self._observations.items()},
            "health": {k: v.to_dict(now_ns=ref_ns) for k, v in self._health.items() if v.total_reads or v.total_failures},
            "visual": self._visual_state.to_dict(now_ns=ref_ns) if self._visual_state else None,
        }
