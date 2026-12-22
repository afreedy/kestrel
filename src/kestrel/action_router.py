"""Action router separating execution drivers from perception and verification.

Execution channels:
  - intent: App Intents / Shortcuts / URL hooks (deterministic, no UI)
  - runner: Optional experimental on-device XCUITest runner (still guarded!)
  - hid: Primary CoreDevice HID driver (tap, type, swipe)

Every dispatch respects SingleInputDriverGuard so a timed-out touch is never
replayed through a second input driver.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import time
from typing import Any, Awaitable, Callable, Literal

from .execution import SingleInputDriverGuard
from .snapshot import ControlNode

DriverKind = Literal["intent", "runner", "hid"]
ActChannel = Literal["intent", "runner", "hid_ax", "hid_ocr", "hid_pixel"]


@dataclass(frozen=True)
class DispatchReceipt:
    """Structured record of one dispatched execution step."""

    op: str
    driver: DriverKind
    act_channel: ActChannel
    executed: bool
    uncertain: bool
    input_generation: int
    latency_ms: float
    point: tuple[int, int] | None = None
    target: dict[str, Any] = field(default_factory=dict)
    timing: Any | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "op": self.op,
            "driver": self.driver,
            "act_channel": self.act_channel,
            "executed": self.executed,
            "uncertain": self.uncertain,
            "input_generation": self.input_generation,
            "latency_ms": round(self.latency_ms, 1),
        }
        if self.point is not None:
            out["point"] = [self.point[0], self.point[1]]
        if self.target:
            out["target"] = dict(self.target)
        if self.error:
            out["error"] = self.error
        return out


IntentHandler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


class ActionRouter:
    """Routes actions to the strongest safe execution driver independently of verification."""

    def __init__(
        self,
        *,
        device: Any = None,
        input_guard: SingleInputDriverGuard | None = None,
        runner_client: Any | None = None,
        allow_experimental_runner: bool = False,
        fast_mode: bool = True,
    ):
        self.device = device
        self.input_guard = input_guard or SingleInputDriverGuard("hid")
        self.runner_client = runner_client
        self.allow_experimental_runner = allow_experimental_runner
        self.fast_mode = fast_mode
        self._intent_handlers: dict[str, IntentHandler] = {}

    def register_intent(self, scope: str, handler: IntentHandler) -> None:
        """Register an explicit deterministic intent/Shortcut handler for a scope."""
        self._intent_handlers[scope] = handler

    def has_intent(self, scope: str | None) -> bool:
        return bool(scope and scope in self._intent_handlers)

    async def dispatch_intent(self, scope: str, payload: dict[str, Any], *, input_generation: int) -> DispatchReceipt:
        t0 = time.monotonic()
        handler = self._intent_handlers.get(scope)
        if handler is None:
            return DispatchReceipt(
                op="intent",
                driver="intent",
                act_channel="intent",
                executed=False,
                uncertain=False,
                input_generation=input_generation,
                latency_ms=0.0,
                target={"scope": scope},
                error="intent_not_registered",
            )
        try:
            res = await handler(payload)
            return DispatchReceipt(
                op="intent",
                driver="intent",
                act_channel="intent",
                executed=True,
                uncertain=False,
                input_generation=input_generation,
                latency_ms=(time.monotonic() - t0) * 1000.0,
                target={"scope": scope},
                timing=res,
            )
        except Exception as exc:
            return DispatchReceipt(
                op="intent",
                driver="intent",
                act_channel="intent",
                executed=True,
                uncertain=True,
                input_generation=input_generation,
                latency_ms=(time.monotonic() - t0) * 1000.0,
                target={"scope": scope},
                error=f"{type(exc).__name__}: {exc}",
            )

    def _choose_driver(self, preferred_channel: ActChannel | None = None) -> DriverKind:
        if (
            preferred_channel == "runner"
            and self.allow_experimental_runner
            and self.runner_client is not None
            and self.input_guard.primary_driver == "kestrel_runner"
        ):
            return "runner"
        return "hid"

    @staticmethod
    def _act_channel_for(driver: DriverKind, control: ControlNode | None) -> ActChannel:
        if driver == "runner":
            return "runner"
        if control is not None and control.source in ("ax", "fused"):
            return "hid_ax"
        if control is not None and control.source == "vision":
            return "hid_ocr"
        return "hid_pixel"

    async def dispatch_tap(
        self,
        point: tuple[int, int],
        *,
        control: ControlNode | None = None,
        input_generation: int,
        preferred_channel: ActChannel | None = None,
        fast: bool | None = None,
    ) -> DispatchReceipt:
        driver = self._choose_driver(preferred_channel)
        channel = self._act_channel_for(driver, control)
        target_meta = (
            {"ref": control.ref, "role": control.role, "label": control.label}
            if control is not None
            else {"point": [point[0], point[1]]}
        )
        t0 = time.monotonic()

        if driver == "runner":
            # Runner client calls input_guard.begin_touch("kestrel_runner") internally
            try:
                res = await asyncio.to_thread(
                    self.runner_client._rpc_post,
                    "tap_points",
                    {"x": point[0], "y": point[1]},
                )
                return DispatchReceipt(
                    op="tap",
                    driver="runner",
                    act_channel="runner",
                    executed=True,
                    uncertain=False,
                    input_generation=input_generation,
                    latency_ms=(time.monotonic() - t0) * 1000.0,
                    point=point,
                    target=target_meta,
                    timing=res,
                )
            except Exception as exc:
                self.input_guard.mark_touch_uncertain()
                return DispatchReceipt(
                    op="tap",
                    driver="runner",
                    act_channel="runner",
                    executed=True,
                    uncertain=True,
                    input_generation=input_generation,
                    latency_ms=(time.monotonic() - t0) * 1000.0,
                    point=point,
                    target=target_meta,
                    error=f"{type(exc).__name__}: {exc}",
                )

        # Primary CoreDevice HID path
        self.input_guard.begin_touch("hid")
        use_fast = self.fast_mode if fast is None else fast
        try:
            if use_fast and hasattr(self.device, "tap_fast"):
                timing = await self.device.tap_fast(point[0], point[1])
            else:
                timing = await self.device.tap(point[0], point[1], guard=lambda _s: True, ready=lambda _s: True)
            return DispatchReceipt(
                op="tap",
                driver="hid",
                act_channel=channel,
                executed=True,
                uncertain=False,
                input_generation=input_generation,
                latency_ms=(time.monotonic() - t0) * 1000.0,
                point=point,
                target=target_meta,
                timing=timing,
            )
        except Exception as exc:
            self.input_guard.mark_touch_uncertain()
            return DispatchReceipt(
                op="tap",
                driver="hid",
                act_channel=channel,
                executed=True,
                uncertain=True,
                input_generation=input_generation,
                latency_ms=(time.monotonic() - t0) * 1000.0,
                point=point,
                target=target_meta,
                error=f"{type(exc).__name__}: {exc}",
            )

    async def dispatch_type(
        self,
        point: tuple[int, int],
        text: str,
        *,
        control: ControlNode | None = None,
        input_generation: int,
        use_paste: bool = False,
        focus_delay: float = 0.06,
        fast: bool | None = None,
    ) -> DispatchReceipt:
        channel = self._act_channel_for("hid", control)
        target_meta = (
            {"ref": control.ref, "role": control.role, "label": control.label}
            if control is not None
            else {"point": [point[0], point[1]]}
        )
        t0 = time.monotonic()
        self.input_guard.begin_touch("hid")
        use_fast = self.fast_mode if fast is None else fast
        try:
            if use_fast and hasattr(self.device, "focus_and_type_fast"):
                timing = await self.device.focus_and_type_fast(
                    point[0], point[1], text, focus_delay=focus_delay, paste=use_paste
                )
            else:
                timing = await self.device.focus_and_type(
                    lambda _s: point,
                    text,
                    ready=lambda _s: True,
                    focus_delay=focus_delay,
                    paste=use_paste,
                )
            return DispatchReceipt(
                op="type",
                driver="hid",
                act_channel=channel,
                executed=True,
                uncertain=False,
                input_generation=input_generation,
                latency_ms=(time.monotonic() - t0) * 1000.0,
                point=point,
                target=target_meta,
                timing=timing,
            )
        except Exception as exc:
            self.input_guard.mark_touch_uncertain()
            return DispatchReceipt(
                op="type",
                driver="hid",
                act_channel=channel,
                executed=True,
                uncertain=True,
                input_generation=input_generation,
                latency_ms=(time.monotonic() - t0) * 1000.0,
                point=point,
                target=target_meta,
                error=f"{type(exc).__name__}: {exc}",
            )

    async def dispatch_swipe(
        self,
        start_pt: tuple[int, int],
        end_pt: tuple[int, int],
        *,
        input_generation: int,
        duration: float = 0.14,
    ) -> DispatchReceipt:
        t0 = time.monotonic()
        self.input_guard.begin_touch("hid")
        try:
            timing = await self.device.swipe(
                start_pt[0],
                start_pt[1],
                end_pt[0],
                end_pt[1],
                duration=duration,
                ready=lambda _s: True,
            )
            return DispatchReceipt(
                op="swipe",
                driver="hid",
                act_channel="hid_pixel",
                executed=True,
                uncertain=False,
                input_generation=input_generation,
                latency_ms=(time.monotonic() - t0) * 1000.0,
                point=start_pt,
                target={"start": list(start_pt), "end": list(end_pt)},
                timing=timing,
            )
        except Exception as exc:
            self.input_guard.mark_touch_uncertain()
            return DispatchReceipt(
                op="swipe",
                driver="hid",
                act_channel="hid_pixel",
                executed=True,
                uncertain=True,
                input_generation=input_generation,
                latency_ms=(time.monotonic() - t0) * 1000.0,
                point=start_pt,
                target={"start": list(start_pt), "end": list(end_pt)},
                error=f"{type(exc).__name__}: {exc}",
            )
