"""On-demand DVT stills. Never opens AVFoundation capture."""

import asyncio
import io
import time
from contextlib import asynccontextmanager

from PIL import Image
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
from pymobiledevice3.services.dvt.instruments.screenshot import Screenshot

from .geometry import DEFAULT_GEOMETRY, ScreenGeometry
from .screen import Screen, recognize
from .video import Frame


class Stills:
    count = 0
    still = True

    def __init__(self, service, geometry: ScreenGeometry = DEFAULT_GEOMETRY, on_frame=None):
        self.loop = asyncio.get_running_loop()
        self.service = service
        self.geometry = geometry
        self._listeners = [on_frame] if callable(on_frame) else []

    def add_frame_listener(self, callback):
        if callable(callback) and callback not in self._listeners:
            self._listeners.append(callback)

    def remove_frame_listener(self, callback):
        if callback in self._listeners:
            self._listeners.remove(callback)

    def screen(self, since_ns=None):
        # Bridge runs screen() on a worker thread. Keep DTX on its owner loop.
        future = asyncio.run_coroutine_threadsafe(self.service.get_screenshot(), self.loop)
        try:
            raw = future.result(timeout=4)
        finally:
            future.cancel()
        self.original = raw
        timestamp = time.monotonic_ns()
        if since_ns is not None and timestamp <= since_ns:
            raise RuntimeError("Stale still")
        with Image.open(io.BytesIO(raw)) as im:
            if im.size not in (self.geometry.native_size, self.geometry.size):
                raise ValueError(
                    f"Unexpected screen geometry {im.size[0]} x {im.size[1]} "
                    f"(expected {self.geometry.size} or {self.geometry.native_size})"
                )
            buf = io.BytesIO()
            im.convert("RGB").resize(self.geometry.size).save(buf, "JPEG", quality=94)
        frame = Frame(timestamp, buf.getvalue(), geometry=self.geometry)
        self.count += 1
        for listener in tuple(self._listeners):
            try:
                listener(frame)
            except Exception:
                pass
        return Screen(
            frame,
            recognize(frame.jpeg, geometry=self.geometry),
            (time.monotonic_ns() - timestamp) / 1e6,
            geometry=self.geometry,
        )


@asynccontextmanager
async def still_session(rsd, geometry: ScreenGeometry = DEFAULT_GEOMETRY, on_frame=None):
    async with DvtProvider(rsd) as dvt, Screenshot(dvt) as service:
        yield Stills(service, geometry=geometry, on_frame=on_frame)


class StillTouch:
    """No touch service at startup. Only open Indigo on an explicit gesture."""

    def __init__(self, rsd):
        self.rsd = rsd

    async def multi_tap(self, positions, *, service_id, hold):
        from pymobiledevice3.remote.core_device.hid_service import IndigoHIDService

        ((x, y),) = positions
        async with IndigoHIDService(self.rsd) as service:
            await service.tap(x / 65535, y / 65535, hold=hold)

    async def multi_drag(self, paths, *, service_id, steps, duration):
        from pymobiledevice3.remote.core_device.hid_service import IndigoHIDService

        normalized = [tuple(v / 65535 for v in path) for path in paths]
        async with IndigoHIDService(self.rsd) as service:
            await service.drag(
                *normalized[0],
                steps=steps,
                duration=duration,
                second=normalized[1] if len(normalized) == 2 else None,
            )
