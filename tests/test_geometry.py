"""Behavioral tests for dynamic ScreenGeometry across iPhone portrait sizes."""

import io
import unittest
from unittest.mock import AsyncMock, Mock

from PIL import Image

from kestrel import actions, readback, targeting, validator, workflow
from kestrel.bridge import Bridge, point
from kestrel.geometry import DEFAULT_GEOMETRY, ScreenGeometry
from kestrel.screen import Line, Screen
from kestrel.video import Frame, PixelFrame
from kestrel.wireless import portrait_image


def make_jpeg(size, color=(240, 240, 240)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG", quality=92)
    return buf.getvalue()


class GeometryTests(unittest.IsolatedAsyncioTestCase):
    TARGET_SIZES = [
        (393, 852, 3),  # iPhone 15 / 16
        (402, 874, 3),  # iPhone 16 Pro
        (430, 932, 3),  # iPhone 15 Pro Max / 16 Plus
        (440, 956, 3),  # iPhone 16 Pro Max
        (375, 667, 2),  # iPhone SE
    ]

    def test_supported_portrait_geometries_parse_and_scale_hid(self):
        for w, h, scale in self.TARGET_SIZES:
            geom = ScreenGeometry.from_display_info(
                {
                    "backlightState": "activeOn",
                    "currentOrientation": "rot0",
                    "nativeSize": [w * scale, h * scale],
                    "pointScale": scale,
                }
            )
            self.assertEqual(geom.size, (w, h))
            self.assertEqual(geom.native_size, (w * scale, h * scale))
            hx, hy = point(w // 2, h // 2, geom)
            self.assertAlmostEqual(hx, 32767, delta=200)
            self.assertAlmostEqual(hy, 32767, delta=200)
            with self.assertRaises(ValueError):
                point(w, h // 2, geom)
            with self.assertRaises(ValueError):
                point(w // 2, h, geom)

    def test_accepts_float_native_size_from_ios_xpc(self):
        geom = ScreenGeometry.from_display_info(
            {
                "backlightState": "activeOn",
                "currentOrientation": "rot0",
                "nativeSize": [1320.0, 2868.0],
                "pointScale": 3.0,
            }
        )
        self.assertEqual(geom, ScreenGeometry(440, 956, 3))

    def test_refuses_rotation_inactive_and_unknown_geometry(self):
        bad_displays = [
            {"backlightState": "off", "currentOrientation": "rot0", "nativeSize": [1179, 2556], "pointScale": 3},
            {"backlightState": "activeOn", "currentOrientation": "rot90", "nativeSize": [1179, 2556], "pointScale": 3},
            {"backlightState": "activeOn", "currentOrientation": "rot180", "nativeSize": [1179, 2556], "pointScale": 3},
            {"backlightState": "activeOn", "currentOrientation": "rot0", "nativeSize": [1500, 3000], "pointScale": 3},
            {"backlightState": "activeOn", "currentOrientation": "rot0", "nativeSize": [1179, 2556], "pointScale": 2},
        ]
        for display in bad_displays:
            with self.assertRaises(RuntimeError):
                ScreenGeometry.from_display_info(display)

    def test_wireless_portrait_image_and_frames_respect_geometry(self):
        for w, h, scale in self.TARGET_SIZES:
            geom = ScreenGeometry(w, h, scale)
            raw = bytes(w * scale * h * scale * 4)
            img = portrait_image(raw, w * scale, h * scale, geometry=geom)
            self.assertEqual(img.size, (w, h))
            pf = PixelFrame(100, img, geometry=geom)
            self.assertEqual(pf.thumb.size, geom.thumb_size)
            self.assertEqual(pf.half.size, geom.half_size)

            jpg = make_jpeg((w, h))
            f = Frame(100, jpg, geometry=geom)
            self.assertEqual(f.portrait().size, (w, h))

        # Landscape or wrong aspect ratio is rejected
        geom_393 = ScreenGeometry(393, 852, 3)
        with self.assertRaises(ValueError):
            portrait_image(bytes(852 * 393 * 4), 852, 393, geometry=geom_393)
        with self.assertRaises(ValueError):
            PixelFrame(100, Image.new("RGB", (440, 956)), geometry=geom_393)

    def test_validator_enforces_active_geometry_bounds(self):
        small = ScreenGeometry(393, 852, 3)
        # x=420 is valid on 440x956, invalid on 393x852
        action = {"op": "tap", "x": 420, "y": 500, "frame": "f1"}
        validator.validate(action, geometry=DEFAULT_GEOMETRY)
        with self.assertRaises(ValueError):
            validator.validate(action, geometry=small)
        # Box outside 393x852 is rejected
        with self.assertRaises(ValueError):
            validator.validate_box("field_box", [10, 10, 410, 100], geometry=small)
        validator.validate_box("field_box", [10, 10, 380, 100], geometry=small)

    async def test_bridge_locks_detected_geometry_and_rejects_mid_session_change(self):
        info = AsyncMock()
        info.get_display_info.return_value = {
            "displays": [
                {
                    "displayID": 1,
                    "backlightState": "activeOn",
                    "currentOrientation": "rot0",
                    "nativeSize": [1179, 2556],
                    "pointScale": 3,
                }
            ]
        }
        b = Bridge(Mock(), info, AsyncMock(), 1, Mock())
        await b._display(force=True)
        self.assertEqual(b.geometry, ScreenGeometry(393, 852, 3))

        # Mid-session geometry change (e.g. Display Zoom or different display) is refused
        info.get_display_info.return_value = {
            "displays": [
                {
                    "displayID": 1,
                    "backlightState": "activeOn",
                    "currentOrientation": "rot0",
                    "nativeSize": [1320, 2868],
                    "pointScale": 3,
                }
            ]
        }
        with self.assertRaisesRegex(RuntimeError, "Display geometry changed"):
            await b._display(force=True)

    async def test_system_swipes_and_targeting_scale_on_393x852(self):
        geom = ScreenGeometry(393, 852, 3)
        img = Image.new("RGB", geom.size, (240, 240, 240))
        frame = PixelFrame(100, img, geometry=geom)
        screen = Screen(
            frame,
            (
                Line("Clock", (150, 60, 240, 82), 0.99),
                Line("Oslo", (40, 700, 120, 722), 0.99),
            ),
            geometry=geom,
        )
        # Bottom region on 393x852 starts around y=570 and includes Oslo at y=711
        res = targeting.resolve_target(
            targeting.parse_target({"op": "tap", "label": "Oslo", "region": "bottom"}, geometry=geom),
            screen,
        )
        self.assertIsInstance(res, targeting.Match)
        self.assertEqual(res.point, (80, 711))
        self.assertEqual(workflow.read_rows(screen, {}), ["Clock", "Oslo"])

        # Control Center swipe uses geom.width - 20 (373), staying inside 393
        b = Mock(geometry=geom, hid=AsyncMock(), surface=1, info=Mock(rsd=Mock()))
        await actions.perform(b, {"action": "control_center"})
        b.hid.send_multitouch.assert_awaited()

        # Protected target rejects control too close to right edge of 393px screen
        miss = readback.protected_target(
            screen,
            screen,
            {"x": 385, "y": 400, "guard": "Clock", "text": "Oslo", "field_box": [30, 690, 130, 730]},
        )
        self.assertIsInstance(miss, targeting.Miss)
        self.assertEqual(miss.reason, "invalid_control_region")


if __name__ == "__main__":
    unittest.main()
