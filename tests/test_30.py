"""Regressions taken from real Dispatch failures on 16 and 17 Dec 2026."""

import unittest
from unittest.mock import AsyncMock, Mock, patch

import kestrel.actions as actions
from kestrel.session import Session
from kestrel.readback import field_matches
from kestrel.screen import Line, Screen
from kestrel.targeting import same_content
import kestrel.workflow as workflow
def screen(*rows):
    return Screen(None, tuple(Line(t, box, 1) for t, box in rows))


def feed(n=10, banner="Flash sale 1", y0=100):
    rows = [("9:41", (60, 25, 100, 45)), (banner, (20, y0, 300, y0 + 20))]
    rows += [(f"Listing {i} S${100 + i}", (20, y0 + 40 * (i + 1), 300, y0 + 40 * (i + 1) + 20)) for i in range(n - 1)]
    return screen(*rows)


class Wait(unittest.TestCase):
    def key(self, s):
        return workflow.stability_key(s, {})

    def test_rotating_banner_still_settles(self):
        self.assertTrue(workflow.stable(self.key(feed()), self.key(feed(banner="Flash sale 2"))))

    def test_status_bar_clock_is_ignored(self):
        a = feed()
        b = Screen(None, (Line("9:42", (60, 25, 100, 45), 1), *a.lines[1:]))
        self.assertTrue(workflow.stable(self.key(a), self.key(b)))

    def test_loading_page_does_not_settle(self):
        self.assertFalse(workflow.stable(self.key(screen(("Loading", (20, 300, 200, 320)))), self.key(feed())))
        self.assertFalse(workflow.stable(self.key(feed()), self.key(feed(y0=160))))

    def test_small_screens_stay_exact(self):
        a = screen(("Edit Alarm", (20, 80, 200, 100)), ("7:30", (20, 300, 200, 320)))
        b = screen(("Edit Alarm", (20, 80, 200, 100)), ("7:40", (20, 300, 200, 320)))
        self.assertFalse(workflow.stable(self.key(a), self.key(b)))


class SearchReadback(unittest.TestCase):
    def test_icon_glyphs_seen_in_real_searches(self):
        a = dict(label="Search listings", text="Longchamp Le Pliage")
        for glyph in ("(", "-", "Q", "L-", "•"):
            s = screen((f"{glyph} Longchamp Le Pliage", (40, 70, 300, 92)), ("Q longchamp bag", (40, 115, 300, 135)))
            self.assertTrue(field_matches(s, a, (134, 80)), glyph)

    def test_wrong_or_partial_text_still_fails(self):
        a = dict(label="Search listings", text="Longchamp Le Pliage")
        for seen in ("( Longchamp", "( Longchamp Le Pliage bag", "Longchamp Le Pliage x"):
            self.assertFalse(field_matches(screen((seen, (40, 70, 300, 92))), a, (134, 80)), seen)

    def test_glyph_only_for_named_search_fields(self):
        s = screen(("( Hello there", (40, 70, 300, 92)))
        self.assertFalse(field_matches(s, dict(label="Message", text="Hello there"), (134, 80)))

    def test_field_box_with_glyph(self):
        s = screen(("( longchamp le pliage", (25, 80, 320, 105)))
        a = dict(label="Search", text="longchamp le pliage", field_box=[19, 76, 330, 111])
        self.assertTrue(field_matches(s, a, (100, 92)))
        self.assertFalse(field_matches(s, dict(a, label="Note"), (100, 92)))


class StrictContent(unittest.TestCase):
    def chat(self, *extra, last="heyyy 8:46 PM", spacing="I have haul", price="S$200"):
        return screen(
            ("9:41 A", (60, 25, 100, 45)),
            ("Saved Messages", (120, 70, 320, 92)),
            (spacing, (40, 600, 200, 620)),
            (last, (40, 660, 240, 680)),
            (f"Total {price}", (40, 720, 240, 740)),
            ("draft text", (60, 900, 300, 920)),
            *extra,
        )

    def test_ocr_noise_on_identical_pixels_passes(self):
        noisy = self.chat(last="пеУУУ 8:46 PM", spacing="Ihave haul")
        noisy = Screen(None, (Line("9:41A", (60, 25, 100, 45), 1), *noisy.lines[1:]))
        self.assertTrue(same_content(self.chat(), noisy))

    def test_real_changes_fail(self):
        base = self.chat()
        self.assertFalse(same_content(base, self.chat(("new message", (40, 800, 240, 820)))))
        self.assertFalse(same_content(base, self.chat(price="S$900")))
        self.assertFalse(same_content(base, self.chat(last="call me now")))
        moved = Screen(None, tuple(Line(l.text, (l.box[0], l.box[1] + 40, l.box[2], l.box[3] + 40), 1) for l in base.lines))
        self.assertFalse(same_content(base, moved))


class Paste(unittest.IsolatedAsyncioTestCase):
    async def run_with(self, snapshot):
        service = AsyncMock()
        service.get.return_value = snapshot
        service.get_text.side_effect = ["你好", "你好"]
        cm = AsyncMock()
        cm.__aenter__.return_value = service
        with patch("kestrel.actions.PasteboardService", return_value=cm), patch("kestrel.actions.asyncio.sleep", new=AsyncMock()):
            async with actions.temporary_text(None, "你好"):
                pass
        return service

    async def test_reply_shapes(self):
        item = {"types": ["public.utf8-plain-text"], "data": {"public.utf8-plain-text": {"data": b"old"}}}
        for snap, restored in [
            ({"pasteboard": {"items": [item]}}, [item]),
            ({"items": [item]}, [item]),
            ({"command": "PULL_REPLY"}, []),
        ]:
            service = await self.run_with(snap)
            service.set_text.assert_awaited_once_with("你好")
            service.set.assert_awaited_once_with(restored)


class KeyboardFirst(unittest.IsolatedAsyncioTestCase):
    def session(self, still=False, keyboard=None):
        b = AsyncMock()
        b.keyboard = keyboard
        b.video = Mock(still=still)
        b.video.screen.return_value = feed()
        s = Session(b)
        s.snapshot = AsyncMock(return_value={})
        return s, b

    async def observe(self, s, **extra):
        with patch("kestrel.session.unlocked", new=AsyncMock()), patch(
            "kestrel.session.preview", new=AsyncMock(return_value=feed())
        ), patch("kestrel.session.KEYBOARD_SETTLE_S", 0):
            await s.run(dict(op="observe", **extra))

    async def test_attaches_before_first_frame(self):
        s, b = self.session()
        await self.observe(s)
        b.prepare_keyboard.assert_awaited_once()

    async def test_never_between_frame_and_input_or_in_still(self):
        for kw, extra in [(dict(still=True), {}), (dict(keyboard=7), {}), ({}, dict(frame="abc"))]:
            s, b = self.session(**kw)
            s.token = "abc"
            await self.observe(s, **extra)
            b.prepare_keyboard.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()


class Normalize(unittest.TestCase):
    def fix(self, args):
        import kestrel.mcp_server as mcp
        notes = []
        out = mcp.normalize(args, notes)
        mcp.validate(out)
        return out, notes

    def test_real_near_misses_now_validate(self):
        out, notes = self.fix(dict(op="tap", x=116, y=213, frame="f", wait_ms=3000))
        self.assertNotIn("wait_ms", out)
        out, _ = self.fix(dict(op="control", action="back", guard="Make Offer", frame="f"))
        self.assertEqual((out["x"], out["y"], out["strict"]), (1, 475, True))
        out, _ = self.fix(dict(op="swipe", direction="left", x=220, y=250))
        self.assertEqual((out["to_x"], out["to_y"]), (0, 250))
        out, _ = self.fix(dict(op="inspect", codes=True, context_box=[143, 84, 305, 263]))
        self.assertEqual((out["x"], out["to_y"]), (143, 263))
        self.assertTrue(notes)

    def test_never_adds_authority(self):
        import kestrel.mcp_server as mcp
        for bad in [
            dict(op="control", action="back", guard="Home"),  # still needs a frame
            dict(op="tap", label="Send", wait_ms=500),  # consequential label still needs strict
            dict(op="batch", steps=[dict(op="observe"), dict(op="tap", x=1, y=2, wait_ms=9)]),
        ]:
            with self.assertRaises(ValueError):
                mcp.validate(mcp.normalize(bad, []))


class LockFirst(unittest.IsolatedAsyncioTestCase):
    async def test_locked_phone_refused_before_video(self):
        import kestrel.session as kestrel_session
        info = AsyncMock()

        async def states():
            yield {"lockScreenVisible": True, "standByVisible": False}

        info.standby_state_updates = Mock(return_value=states())
        cm = AsyncMock()
        cm.__aenter__.return_value = info
        dev = Mock(serial="abc", is_usb=True)
        with patch("kestrel.session.device_lock"), patch("kestrel.session.usb_devices", new=AsyncMock(return_value=[dev])), patch(
            "kestrel.session.UserspaceRsdTunnel"
        ), patch("kestrel.session.DeviceInfoService", return_value=cm):
            with self.assertRaisesRegex(kestrel_session.Refused, "Unlock"):
                await kestrel_session.ready_to_capture("abc")


class ChineseText(unittest.IsolatedAsyncioTestCase):
    async def test_non_ascii_pastes_and_restores_clipboard(self):
        from contextlib import asynccontextmanager
        from kestrel.bridge import Bridge

        hid = AsyncMock()
        hid.create_keyboard_service.return_value = 17
        b = Bridge(AsyncMock(), Mock(rsd="rsd"), hid, 1, Mock())
        b.keyboard = 17
        events = []

        @asynccontextmanager
        async def temporary_text(rsd, text):
            events.append(("set", text))
            yield
            events.append("restore")

        sent = AsyncMock(side_effect=lambda hid, kb, keys: events.append(("keys", keys)))
        with patch("kestrel.actions.temporary_text", temporary_text), patch("kestrel.bridge.type_reports", sent):
            await b._entry("莫桑石项链 设计感", paste=True)()
        self.assertEqual(events, [("set", "莫桑石项链 设计感"), ("keys", [(227, 25)]), "restore"])

    def test_ocr_switches_only_for_chinese_requests(self):
        import kestrel.session as kestrel_session
        self.assertTrue(kestrel_session.wants_cjk(dict(op="launch", app="淘宝")))
        self.assertTrue(kestrel_session.wants_cjk(dict(op="batch", steps=[dict(op="tap", label="查看全部")])))
        self.assertFalse(kestrel_session.wants_cjk(dict(op="type", label="Search listings", text="airpods")))

    def test_chinese_readback_ignores_ocr_spacing(self):
        s = screen(("Q 莫桑石项链女设计感", (40, 70, 300, 92)))
        self.assertTrue(field_matches(s, dict(label="Search", text="莫桑石项链女 设计感"), (134, 80)))
        self.assertFalse(field_matches(s, dict(label="Search", text="莫桑石手链"), (134, 80)))
        english = screen(("Q airpodspro", (40, 70, 300, 92)))
        self.assertFalse(field_matches(english, dict(label="Search", text="airpods pro"), (134, 80)))


class SystemScreens(unittest.IsolatedAsyncioTestCase):
    def test_gestures_validate_with_frame_and_guard_only(self):
        import kestrel.mcp_server as mcp
        for action in ("control_center", "notifications", "app_switcher", "spotlight"):
            a = mcp.normalize(dict(op="control", action=action, frame="f", guard="Home"), [])
            mcp.validate(a)
            with self.assertRaises(ValueError):
                mcp.validate(mcp.normalize(dict(op="control", action=action, guard="Home"), []))

    async def test_swipe_lifts_finger_at_the_end(self):
        b = Mock(hid=AsyncMock(), surface=1)
        with patch("kestrel.actions.asyncio.sleep", new=AsyncMock()):
            await actions.perform(b, dict(action="control_center"))
        contacts = [c.args[0][0] for c in b.hid.send_multitouch.await_args_list]
        self.assertTrue(all(c.touching for c in contacts[:-1]))
        self.assertFalse(contacts[-1].touching)
        self.assertLess(contacts[0].y, contacts[-1].y)


class Picker(unittest.IsolatedAsyncioTestCase):
    def wheel(self, centre):
        rows = [("Edit Alarm", (150, 60, 290, 80))]
        rows += [(str(h), (90, centre + 34 * (h - 6) - 10, 110, centre + 34 * (h - 6) + 10)) for h in range(4, 9)]
        return screen(*rows)

    async def test_drags_visible_value_into_band_then_verifies(self):
        b = AsyncMock()
        frames = [self.wheel(300), self.wheel(300), self.wheel(266)]  # 7 sits at 334, then at 300
        b.video = Mock()
        b.video.screen.side_effect = frames
        s = Session(b)
        s.previous = frames[0]
        s.snapshot = AsyncMock(return_value={})
        with patch("kestrel.session.asyncio.sleep", new=AsyncMock()):
            data = await s._pick(dict(x=100, y=300, value="7", guard="Edit Alarm", frame="f"), 0)
        self.assertTrue(data["verified"])
        (x1, y1, x2, y2), _ = b.swipe.await_args
        self.assertEqual((x1, y1, x2, y2), (100, 334, 100, 300))

    async def test_wrong_screen_withholds_input(self):
        b = AsyncMock()
        b.video = Mock()
        s = Session(b)
        s.previous = screen(("Timer", (150, 60, 290, 80)))
        s.withheld = AsyncMock(return_value={"error": "guard_changed"})
        data = await s._pick(dict(x=100, y=300, value="7", guard="Edit Alarm", frame="f"), 0)
        self.assertEqual(data["error"], "guard_changed")
        b.swipe.assert_not_awaited()


class Switches(unittest.TestCase):
    def frame(self, bg, track_off, states):
        import io
        from PIL import Image, ImageDraw
        from kestrel.video import Frame

        im = Image.new("RGB", (440, 956), bg)
        d = ImageDraw.Draw(im)
        rows = []
        for i, on in enumerate(states):
            y = 200 + 100 * i
            d.rounded_rectangle((360, y - 15, 422, y + 15), 15, fill=(52, 199, 89) if on else track_off)
            kx = 407 if on else 375
            d.ellipse((kx - 13, y - 13, kx + 13, y + 13), fill="white")
            rows.append(Line(f"Setting {i}", (20, y - 10, 150, y + 10), 1))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=92)
        return Screen(Frame(1, buf.getvalue()), tuple(rows))

    def test_light_and_dark(self):
        for bg, off in (((255, 255, 255), (233, 233, 235)), ((28, 28, 30), (57, 57, 61))):
            got = workflow.switches(self.frame(bg, off, [True, False, True]))
            self.assertEqual([(g["state"], g["near"]) for g in got], [("on", "Setting 0"), ("off", "Setting 1"), ("on", "Setting 2")])
            self.assertGreater(got[0]["green"], 0.5)

    def test_no_switches_on_plain_rows(self):
        self.assertEqual(workflow.switches(self.frame((255, 255, 255), (0, 0, 0), [])), [])


class CoverSheet(unittest.IsolatedAsyncioTestCase):
    async def check(self, state, cover_ok):
        import kestrel.session as kestrel_session
        async def states():
            yield state

        info = AsyncMock()
        info.standby_state_updates = Mock(return_value=states())
        cm = AsyncMock()
        cm.__aenter__.return_value = info
        b = AsyncMock()
        with patch("kestrel.session.DeviceInfoService", return_value=cm):
            return await kestrel_session.unlocked(b, cover_ok)

    async def test_only_own_notification_center_is_tolerated(self):
        import kestrel.session as kestrel_session
        cover = {"lockScreenVisible": True, "standByVisible": False}
        self.assertTrue(await self.check(cover, True))
        with self.assertRaisesRegex(kestrel_session.Refused, "Notification Center"):
            await self.check(cover, False)
        with self.assertRaises(kestrel_session.Refused):
            await self.check({"lockScreenVisible": False, "standByVisible": True}, True)
        self.assertFalse(await self.check({"lockScreenVisible": False, "standByVisible": False}, False))
