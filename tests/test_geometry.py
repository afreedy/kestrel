"""Behavioral tests for dynamic ScreenGeometry across iPhone portrait sizes."""

import io
import unittest
from unittest.mock import AsyncMock, Mock, patch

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


class LandscapeAccessibility(unittest.IsolatedAsyncioTestCase):
    """Boxes and hit tests read from an iPad14,6 held in landscape."""

    geom = ScreenGeometry(width=1366, height=1024, point_scale=2, orientation="rot0", hid_orientation="rot270")

    def _tree(self, app, *frames):
        from kestrel.ax_remote import AXNode, AXTreeSnapshot
        from kestrel.ax_archive import AXTranslationObject
        from unittest.mock import Mock
        nodes = [AXNode("n0", (app.pid, 0), app.pid, app.pid, None, (), 0, (0,), is_application=True,
                        frame=(0.0, 0.0, 1366.0, 1024.0))]
        nodes += [AXNode(f"n{i}", (app.pid, i), app.pid, app.pid, "n0", (), 1, (i,), role="button", label="Item",
                         frame=f, translation=Mock(spec=AXTranslationObject, pid=app.pid, key=(app.pid, i)))
                  for i, f in enumerate(frames, 1)]
        return AXTreeSnapshot("subscribed_initial", 1, 0, 1, 1, 0.0, (app,), ((app.pid, 0),), tuple(nodes))

    def test_every_turn_goes_to_the_panel_and_back(self):
        for hid, (w, h) in {"rot0": (1024, 1366), "rot90": (1366, 1024), "rot180": (1024, 1366), "rot270": (1366, 1024)}.items():
            g = ScreenGeometry(width=w, height=h, point_scale=2, hid_orientation=hid)
            there = g.to_panel((100.0, 40.0))
            self.assertEqual(g.from_panel(there), (100.0, 40.0))
            # Hit tests and touches share the panel.
            hx, hy = g.to_hid(100, 40)
            pw = g.panel_width
            ph = g.width + g.height - pw
            self.assertAlmostEqual(there[0] / pw, hx / 65535, places=3)
            self.assertAlmostEqual(there[1] / ph, hy / 65535, places=3)

    def test_system_pages_are_turned_and_apps_are_not(self):
        from kestrel.ax_remote import AXAppInfo, upright_tree
        # The sharing panel's button, seen at (683, 586) on screen.
        share = (411.5, 536.0, 52.0, 294.0)
        tree = upright_tree(self._tree(AXAppInfo(247), share, (817.0, 1230.0, 116.0, 100.0)), self.geom)
        self.assertEqual(tree.nodes[0].frame, (0.0, 0.0, 1366.0, 1024.0))
        x, y, w, h = tree.nodes[1].frame
        self.assertEqual((x + w / 2, y + h / 2, w, h), (683.0, 586.5, 294.0, 52.0))
        app = self._tree(AXAppInfo(1057, "Settings"), (16.0, 140.0, 368.0, 82.0))
        self.assertIs(upright_tree(app, self.geom), app)
        # An app without a name still shows itself by reaching past the panel.
        wide = self._tree(AXAppInfo(9), (1312.0, 32.0, 44.0, 44.0))
        self.assertIs(upright_tree(wide, self.geom), wide)
        phone = self._tree(AXAppInfo(247), share)
        self.assertIs(upright_tree(phone, DEFAULT_GEOMETRY), phone)

    async def test_a_landscape_tap_is_checked_where_it_lands(self):
        from unittest.mock import AsyncMock, Mock
        from kestrel.ax_remote import ATTR_FRAME, AXAppInfo, RemoteAXClient, upright_tree
        client = RemoteAXClient(Mock())
        for app, raw, panel in [(AXAppInfo(1057, "Settings"), (16.0, 140.0, 368.0, 82.0), (843.0, 200.0)),
                                (AXAppInfo(247), (817.0, 150.0, 116.0, 100.0), (875.0, 200.0))]:
            node = upright_tree(self._tree(app, raw), self.geom).nodes[1]
            sent = []

            async def send(code, payload, **_):
                sent.append(payload["point"])
                return node.translation

            client._send_request = send
            client.query_attributes = AsyncMock(return_value={ATTR_FRAME: raw})
            with patch("kestrel.ax_remote.extract_translation_object", side_effect=lambda v: v), \
                 patch("kestrel.ax_remote._extract_rect", side_effect=lambda v: v):
                ok, reason, fresh = await client.revalidate_element(node, geometry=self.geom)
            self.assertTrue(ok, reason)
            self.assertEqual(sent, [panel])
            self.assertEqual(fresh.frame, node.frame)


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

    def test_ipad_portrait_and_landscape_geometries(self):
        ipad_displays = [
            (1024, 1366, 2, "rot0"),   # iPad Pro 12.9" portrait
            (1366, 1024, 2, "rot0"),   # iPad Pro 12.9" landscape (real CoreDevice nativeSize)
            (834, 1194, 2, "rot0"),    # iPad Pro 11" portrait
            (1194, 834, 2, "rot0"),    # iPad Pro 11" landscape
            (820, 1180, 2, "rot0"),    # iPad Air 10.9"/11" portrait
            (744, 1133, 2, "rot0"),    # iPad mini portrait
            (1032, 1376, 2, "rot0"),   # iPad Pro 13" M4 portrait
            (1376, 1032, 2, "rot0"),   # iPad Pro 13" M4 landscape
        ]
        for w, h, scale, ori in ipad_displays:
            geom = ScreenGeometry.from_display_info(
                {
                    "backlightState": "activeOn",
                    "currentOrientation": ori,
                    "nativeSize": [w * scale, h * scale],
                    "pointScale": scale,
                }
            )
            self.assertTrue(geom.is_ipad)
            self.assertEqual(geom.is_landscape, w > h)
            self.assertEqual(geom.size, (w, h))
            self.assertEqual(geom.status_bar_height, 28)
            self.assertTrue(geom.matches_aspect(w * scale, h * scale))
            self.assertFalse(geom.matches_aspect(h * scale, w * scale))
            hx, hy = point(w - 1, h - 1, geom)
            self.assertTrue(0 <= hx <= 65535 and 0 <= hy <= 65535)
            # Validator accepts iPad coordinates in both portrait and landscape
            validator.validate({"op": "tap", "x": w - 20, "y": h - 20, "frame": "f1", "device": "ipad"}, geometry=geom)
            with self.assertRaises(ValueError):
                validator.validate({"op": "tap", "x": w + 10, "y": 50, "frame": "f1"}, geometry=geom)

        # Landscape frame on iPad Pro 12.9" shrinks cleanly via reduce(2)
        geom_land = ScreenGeometry(1366, 1024, 2)
        raw = bytes(2732 * 2048 * 4)
        img = portrait_image(raw, 2732, 2048, geometry=geom_land)
        self.assertEqual(img.size, (1366, 1024))
        pf = PixelFrame(100, img, geometry=geom_land)
        self.assertEqual(pf.thumb.size, geom_land.thumb_size)

        # Rotated iPad orientation (rot90) swaps logical dimensions and transforms HID point
        rot90 = ScreenGeometry.from_display_info(
            {
                "backlightState": "activeOn",
                "currentOrientation": "rot90",
                "nativeSize": [2732, 2048],
                "pointScale": 2,
            }
        )
        self.assertEqual(rot90.size, (1024, 1366))
        self.assertEqual(rot90.orientation, "rot90")
        self.assertEqual(rot90.hid_orientation, "rot90")

        # Real iPad14,6 landscapeLeft: nativeSize=[2732, 2048], currentOrientation=rot0, nativeOrientation=rot270
        ipad_land = ScreenGeometry.from_display_info(
            {
                "backlightState": "activeOn",
                "currentOrientation": "rot0",
                "nativeOrientation": "rot270",
                "nativeSize": [2732.0, 2048.0],
                "pointScale": 2,
            }
        )
        self.assertEqual(ipad_land.size, (1366, 1024))
        self.assertEqual(ipad_land.orientation, "rot0")
        self.assertEqual(ipad_land.hid_orientation, "rot270")
        hx, hy = point(1319, 61, ipad_land)
        self.assertEqual((hx, hy), (int((1 - 61 / 1024) * 65535), int((1319 / 1366) * 65535)))


if __name__ == "__main__":
    unittest.main()
