"""Additional standalone input. All operations require a fresh strict target."""

import asyncio
from contextlib import asynccontextmanager

from pymobiledevice3.remote.core_device.hid_service import (
    HID_BUTTON_STATE_DOWN,
    HID_BUTTON_STATE_UP,
    IndigoHIDService,
    TouchscreenContact,
)
from pymobiledevice3.remote.core_device.pasteboard_service import PasteboardService

from .bridge import point
from .geometry import DEFAULT_GEOMETRY, ScreenGeometry, resolve_geometry
from .keyboard_hid import type_reports

BUTTONS = {
    "lock": 0x30,
    "home": 0x40,
    "volume_up": 0xE9,
    "volume_down": 0xEA,
    "play": 0xB0,
    "pause": 0xB1,
    "next": 0xB5,
    "previous": 0xB6,
}
KEYS = {
    "dismiss": (41,),
    "left": (80,),
    "right": (79,),
    "select_left": (225, 80),
    "select_right": (225, 79),
    "backspace": (42,),
    "select_all": (227, 4),
}
BACK_SLOT = DEFAULT_GEOMETRY.back_slot


def back_button(screen, geometry: ScreenGeometry | None = None):
    """Centre of a lone back chevron on the guarded screen."""
    lines = getattr(screen, "lines", None)
    if not isinstance(lines, (tuple, list)):
        return None
    geom = geometry if isinstance(geometry, ScreenGeometry) else resolve_geometry(screen)
    x0, y0, x1, y1 = geom.back_slot
    for line in lines:
        x, y = line.center
        if line.text.strip() in ("<", "‹") and x0 <= x <= x1 and y0 <= y <= y1:
            return round(x), round(y)
    return None


@asynccontextmanager
async def temporary_text(rsd, text):
    async with PasteboardService(rsd) as service:
        snapshot = await service.get()
        old = (
            snapshot.get("pasteboard") if isinstance(snapshot.get("pasteboard"), dict) else snapshot
        ).get("items") or []
        if any(
            not item.get("types")
            or any("data" not in item.get("data", {}).get(t, {}) for t in item["types"])
            for item in old
        ):
            raise ValueError("Clipboard contains unresolved data")
        try:
            await service.set_text(text)
            if await service.get_text() != text:
                raise RuntimeError("Clipboard write unconfirmed")
            yield
            await asyncio.sleep(0.35)
        finally:
            if await service.get_text() == text:
                await service.set(old)


async def paste(b):
    await type_reports(b.hid, b.keyboard, [(227, 25)])


async def perform(b, a):
    geom = resolve_geometry(b)
    name = a["action"]
    if name in BUTTONS:
        async with IndigoHIDService(b.info.rsd) as service:
            try:
                await service.send_button(12, BUTTONS[name], HID_BUTTON_STATE_DOWN)
                await asyncio.sleep(0.05)
            finally:
                await service.send_button(12, BUTTONS[name], HID_BUTTON_STATE_UP)
        return
    if name == "search":
        await type_reports(b.hid, b.keyboard, [(40,)])
        return
    if name in KEYS:
        await type_reports(b.hid, b.keyboard, [KEYS[name]])
        return
    if name == "app_switcher":  # double Home press; edge swipes scrolled lists instead
        async with IndigoHIDService(b.info.rsd) as service:
            for i in range(2):
                await service.send_button(12, BUTTONS["home"], HID_BUTTON_STATE_DOWN)
                await asyncio.sleep(0.05)
                await service.send_button(12, BUTTONS["home"], HID_BUTTON_STATE_UP)
                if not i:
                    await asyncio.sleep(0.12)
        return
    sys_swipes = geom.system_swipes
    if name in sys_swipes:
        (sx, sy), (ex, ey), slide, hold = sys_swipes[name]
        sx, sy, ex, ey = (*point(sx, sy, geom), *point(ex, ey, geom))
        px, py = sx, sy
        try:
            for i in range(0, 13):
                px, py = round(sx + (ex - sx) * i / 12), round(sy + (ey - sy) * i / 12)
                await b.hid.send_multitouch([TouchscreenContact(0, px, py, True)], b.surface)
                await asyncio.sleep(slide / 12)
            await asyncio.sleep(hold)
        finally:
            await b.hid.send_multitouch([TouchscreenContact(0, px, py, False)], b.surface)
        return
    x, y = a["x"], a["y"]
    if name == "drag":
        sx, sy = point(x, y, geom)
        ex, ey = point(a["to_x"], a["to_y"], geom)
        px, py = sx, sy
        try:
            await b.hid.send_multitouch([TouchscreenContact(0, sx, sy, True)], b.surface)
            await asyncio.sleep(0.55)
            for i in range(1, 21):
                px, py = round(sx + (ex - sx) * i / 20), round(sy + (ey - sy) * i / 20)
                await asyncio.sleep(a.get("duration_ms", 600) / 20000)
                await b.hid.send_multitouch([TouchscreenContact(0, px, py, True)], b.surface)
        finally:
            await b.hid.send_multitouch([TouchscreenContact(0, px, py, False)], b.surface)
        return
    if name in ("long_press", "double_tap"):
        for i in range(2 if name == "double_tap" else 1):
            if i:
                await asyncio.sleep(0.07)
            await b.hid.multi_tap(
                [point(x, y, geom)],
                service_id=b.surface,
                hold=0.65 if name == "long_press" else 0.025,
            )
        return
    if name == "back":
        chevron = back_button(getattr(b, "guard_screen", None), geometry=geom)
        if chevron:
            await b.hid.multi_tap([point(*chevron, geom)], service_id=b.surface, hold=0.025)
            return
        paths = [(*point(1, y, geom), *point(geom.back_edge_x(), y, geom))]
    elif name in ("zoom_in", "zoom_out"):
        start, end = (20, 95) if name == "zoom_in" else (95, 20)
        paths = [(*point(x + d * start, y, geom), *point(x + d * end, y, geom)) for d in (-1, 1)]
    else:
        raise ValueError("Unknown action")
    await b.hid.multi_drag(paths, service_id=b.surface, steps=18, duration=0.4)
