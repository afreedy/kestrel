import asyncio
import io
import struct
import time
import unittest
from unittest.mock import AsyncMock, Mock
from kestrel.video import Frame, Video, packets
from importlib.util import find_spec


class VideoTests(unittest.TestCase):
    def test_packet(self):
        self.assertEqual(
            list(packets(io.BytesIO(struct.pack(">QQ", 1, 3) + b"abc"))),
            [Frame(1, b"abc")],
        )
        self.assertNotIn("abc", repr(Frame(1, b"abc")))

    def test_rejects_damaged_packets(self):
        for data in (
            b"short",
            struct.pack(">QQ", 1, 20) + b"x",
            struct.pack(">QQ", 1, 4000001),
            (struct.pack(">QQ", 1, 1) + b"x") * 2,
        ):
            with self.assertRaises(ValueError):
                list(packets(io.BytesIO(data)))

    def test_stale_frames_and_disconnection(self):
        video = Video()
        when = time.monotonic_ns()
        video._frame = Frame(when, b"new")
        self.assertEqual(video.after(when - 1).jpeg, b"new")
        with self.assertRaises(TimeoutError):
            video.after(when, timeout=0.002)
        video._frame = Frame(when - 500000000, b"expired")
        with self.assertRaises(TimeoutError):
            video.after(0, timeout=0.002)
        video.receive(io.BytesIO())
        with self.assertRaises(RuntimeError):
            video.after(0)


@unittest.skipUnless(find_spec("pymobiledevice3"), "Use the bridge virtual environment")
class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):

        self.info = AsyncMock()
        self.info.get_display_info.return_value = {
            "displays": [
                dict(
                    active=True,
                    nativeSize=[1320, 2868],
                    pointScale=3,
                    currentOrientation="rot0",
                    backlightState="activeOn",
                )
            ]
        }
        self.hid = AsyncMock()
        self.video = Mock(count=0)
        self.video.screen.side_effect = [
            Mock(text=t, arrived_ns=i) for i, t in enumerate(["before", "after", "before", "after", "after"])
        ]

    def device(self):
        from kestrel.bridge import Bridge

        return Bridge(AsyncMock(), self.info, self.hid, 257, self.video)

    async def test_single_tap_requires_two_consecutive_matches(self):
        device = self.device()
        await device.tap(
            220,
            478,
            guard=lambda s: s.text == "before",
            ready=lambda s: s.text == "after",
        )
        self.hid.multi_tap.assert_awaited_once_with(
            [(32767, 32767)], service_id=257, hold=0.015
        )
        self.assertEqual(self.video.screen.call_count, 5)

    async def test_stable_next_frame_confirms_without_second_ocr(self):
        from PIL import Image
        from kestrel.screen import Line, Screen

        buf = io.BytesIO()
        Image.new("RGB", (440, 956), (30, 30, 30)).save(buf, format="JPEG", quality=90)
        jpg = buf.getvalue()
        f0, f1, f2 = Frame(1, jpg), Frame(2, jpg), Frame(3, jpg)
        self.video.screen.side_effect = [
            Screen(f0, (Line("before", (10, 10, 80, 30)),)),
            Screen(f1, (Line("after", (10, 10, 80, 30)),)),
        ]
        self.video.after.return_value = f2
        device = self.device()
        await device.tap(
            220,
            478,
            guard=lambda s: s.find("before") is not None,
            ready=lambda s: s.find("after") is not None,
        )
        self.assertEqual(self.video.screen.call_count, 2)  # 1 guard + 1 post-tap OCR
        self.video.after.assert_called_once_with(2)

    async def test_session_attaches_keyboard_only_once(self):
        device = self.device()
        device.attach_on_launch = True
        device._until = AsyncMock()
        self.hid.create_keyboard_service.return_value = 19
        await device.launch("first", bool)
        self.assertEqual(device.keyboard, 19)
        await device.launch("second", bool)
        self.hid.create_keyboard_service.assert_awaited_once_with()

    async def test_launch_waits_for_crossfade_to_settle(self):
        from PIL import Image
        from kestrel.screen import Line, Screen

        def solid(val):
            buf = io.BytesIO()
            Image.new("RGB", (440, 956), (val, val, val)).save(buf, format="JPEG", quality=90)
            return buf.getvalue()

        # Simulate a cross-fade (40 -> 90 -> 140 -> 140) where OCR passes early at 40
        f_mid1, f_mid2, f_set1, f_set2 = (
            Frame(10, solid(40)),
            Frame(20, solid(90)),
            Frame(30, solid(140)),
            Frame(40, solid(140)),
        )
        self.video.screen.side_effect = [
            Screen(f_mid1, (Line("Saved Messages", (152, 79, 288, 97)),)),
            Screen(f_set2, (Line("Saved Messages", (152, 79, 288, 97)),)),
        ]
        self.video.after.side_effect = [f_mid2, f_set1, f_set2]
        self.hid.create_keyboard_service.return_value = 19
        device = self.device()
        await device.launch(
            "ph.telegra.Telegraph",
            lambda s: s.find("Saved Messages") is not None,
            attach_keyboard=True,
        )
        self.assertEqual(device.last.arrived_ns, 40)
        self.assertEqual(device.keyboard, 19)
        self.assertEqual(self.video.screen.call_count, 2)
        self.assertEqual(self.video.after.call_count, 3)

    async def test_focus_and_type_attaches_before_tap_and_rejects_bad_text(self):
        device = self.device()
        with self.assertRaises(ValueError):
            await device.focus_and_type(lambda s: (100, 500), "bad\n", ready=bool)
        self.hid.create_keyboard_service.assert_not_awaited()
        self.hid.multi_tap.assert_not_awaited()

        self.hid.create_keyboard_service.return_value = 17
        order = []
        self.hid.create_keyboard_service.side_effect = lambda: (order.append("kb"), 17)[1]
        self.hid.multi_tap.side_effect = lambda *a, **kw: order.append("tap")
        self.hid.send_keyboard.side_effect = lambda *a, **kw: order.append("key")
        self.video.screen.side_effect = [
            Mock(text=t, arrived_ns=i)
            for i, t in enumerate(["ready", "ready", "ready", "typed", "typed"])
        ]
        await device.focus_and_type(
            lambda s: (100, 600) if s.text == "ready" else None,
            "Hi",
            ready=lambda s: s.text == "typed",
            focus_delay=0,
        )
        self.assertEqual(order[:3], ["kb", "tap", "key"])

    async def test_wrong_screen_blocks_gesture(self):
        device = self.device()
        with self.assertRaises(RuntimeError):
            await device.swipe(100, 800, 100, 200, guard=lambda _: False, ready=bool)
        self.hid.multi_drag.assert_not_called()

    async def test_dispatch_recovers_only_from_guard_miss(self):
        from kestrel.bridge import GuardMiss
        device = self.device()
        device.interactive_mode = True
        async def check(guard):
            if not guard(True):
                raise GuardMiss()
        device._guard = check
        device._until = AsyncMock()
        with self.assertRaises(GuardMiss):
            await device.tap(100, 100, guard=lambda _: False, ready=bool)
        self.hid.multi_tap.assert_not_awaited()
        await device.tap(100, 100, guard=bool, ready=bool)
        self.hid.multi_tap.assert_awaited_once()
        self.hid.multi_tap.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            await device.tap(100, 100, guard=bool, ready=bool)
        self.assertTrue(device.stopped)
        self.assertEqual(device.phase,"input")

    async def test_uncertain_action_stops_session(self):
        device = self.device()
        self.hid.multi_tap.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            await device.tap(100, 100, guard=bool, ready=bool)
        with self.assertRaises(RuntimeError):
            await device.tap(100, 100, guard=bool, ready=bool)
        self.hid.multi_tap.assert_awaited_once()

    async def test_foreign_task_cannot_act(self):
        device = self.device()
        with self.assertRaises(RuntimeError):
            await asyncio.create_task(device.tap(100, 100, guard=bool, ready=bool))
        self.hid.multi_tap.assert_not_called()

    async def test_keyboard_revalidates_focus_after_attach(self):
        device = self.device()
        with self.assertRaises(RuntimeError):
            await device.type_text("Oslo", guard=lambda s: s.text == "before", ready=bool)
        self.hid.create_keyboard_service.assert_awaited_once()
        self.hid.send_keyboard.assert_not_awaited()

    async def test_unsupported_text_never_sends_prefix(self):
        device = self.device()
        for value in ("", "hi\n", "hi\t", "hi☃\n", "a" * 257, "莫" * 257):
            with self.assertRaises(ValueError):
                await device.type_text(value, guard=bool, ready=bool)
        self.hid.create_keyboard_service.assert_not_awaited()
        self.hid.send_keyboard.assert_not_awaited()

    async def test_shift_and_repeated_keys(self):
        self.hid.create_keyboard_service.return_value = 17
        await self.device().type_text("Ooo", guard=bool, ready=lambda s: s.text == "after")
        reports = [c.args for c in self.hid.send_keyboard.await_args_list]
        self.assertEqual(
            reports,
            [(17, k) for k in [(225,), (225, 18), (225,), (), (18,), (), (18,), ()]],
        )

    async def test_keyboard_timeout_releases_keys_and_stops(self):
        device = self.device()
        self.hid.create_keyboard_service.return_value = 17
        self.hid.send_keyboard.side_effect = [TimeoutError(), None]
        with self.assertRaises(TimeoutError):
            await device.type_text("oslo", guard=bool, ready=bool)
        self.assertEqual(self.hid.send_keyboard.await_args.args, (17, ()))
        with self.assertRaises(RuntimeError):
            await device.type_text("oslo", guard=bool, ready=bool)

    async def test_ax_match_is_exact_and_bounded(self):
        from unittest.mock import patch

        audit = AsyncMock()

        async def nodes():
            for _ in range(3):
                yield Mock()

        audit.iter_elements = nodes
        audit.element_attribute.side_effect = ["Cancel order", "Not Cancel", "Cancel"]
        with patch("kestrel.bridge.AccessibilityAudit") as factory:
            factory.return_value.__aenter__.return_value = audit
            device = self.device()
            self.assertFalse(await device.has_label("Cancel", limit=2))
            self.assertTrue(await device.has_label("Cancel"))
        self.assertEqual(audit.element_attribute.await_count, 3)
        audit.set_app_monitoring_enabled.assert_awaited_with(False)
        self.hid.multi_tap.assert_not_awaited()

    async def test_ax_failure_stops_session(self):
        from unittest.mock import patch

        with patch("kestrel.bridge.AccessibilityAudit") as factory:
            audit = factory.return_value.__aenter__.return_value
            audit.set_show_visuals.side_effect = TimeoutError()
            device = self.device()
            with self.assertRaises(TimeoutError):
                await device.has_label("Cancel")
            audit.set_app_monitoring_enabled.assert_awaited_with(False)
            with self.assertRaises(RuntimeError):
                await device.tap(11, 11, guard=bool, ready=bool)


class IndicatorTests(unittest.TestCase):
    def test_only_home_indicator_can_change(self):
        from PIL import Image
        from kestrel.screen import Line
        from kestrel.video import PixelFrame, indicator_only

        base = Image.new("RGB", (440,956), (60,60,60))
        visible = base.copy()
        visible.paste((255,255,255),(141,942,299,948))
        old = PixelFrame(1,visible)
        new = PixelFrame(2,base)
        self.assertTrue(indicator_only(old,new,()))
        self.assertTrue(indicator_only(new,old,()))
        self.assertFalse(indicator_only(old,new,(Line("Text",(150,921,210,943)),)))
        for point in ((120,80),(277,394),(390,907),(130,944)):
            changed = base.copy()
            changed.putpixel(point,(240,60,60))
            self.assertFalse(indicator_only(old,PixelFrame(3,changed),()))
