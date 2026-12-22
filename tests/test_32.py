"""Mobile Use 3.2: faster waits, live lock state, Wi-Fi recovery and clearer failures."""

import asyncio
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image, ImageDraw

import kestrel.mcp_server as mcp
import kestrel.config as kestrel_config
import kestrel.session as kestrel_session
from kestrel.bridge import Bridge, GuardMiss, Result, StandbyWatch, enter_all
import kestrel.feeds as feeds
import kestrel.readback as readback
from kestrel.screen import Line, Screen
from kestrel.targeting import Match, Miss, Target, resolve_target
from kestrel.video import Frame, PixelFrame, Video
import kestrel.wireless as wireless
def jpeg(img):
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=92)
    return buf.getvalue()


def screen(img, *lines, ns=1):
    return Screen(Frame(ns, jpeg(img)), tuple(Line(t, b, 1.0) for t, b in lines))


def stream(*states):
    async def updates():
        for state in states:
            yield state
        await asyncio.Event().wait()

    return updates


UNLOCKED = {"lockScreenVisible": False, "standByVisible": False}


class Fingerprint(unittest.TestCase):
    def test_engine_modules_are_fingerprinted(self):
        modules = {p.name for p in kestrel_config.ROOT.glob("*.py")} - {"__main__.py"}
        self.assertFalse(modules.difference(kestrel_config.SOURCES))

    def test_warm_calls_skip_hashing_until_a_file_changes(self):
        self.assertEqual(kestrel_config.build_id(), kestrel_config.BUILD)
        with patch("pathlib.Path.read_bytes", side_effect=AssertionError("rehashed")):
            self.assertEqual(kestrel_config.build_id(), kestrel_config.BUILD)
        signature, build = kestrel_config._built
        kestrel_config._built = (("changed",), build)
        self.assertEqual(kestrel_config.build_id(), kestrel_config.BUILD)
        self.assertTrue(kestrel_config.BUILD.startswith(kestrel_config.VERSION + "+"))


class Pixels(unittest.TestCase):
    def test_exact_reduce_and_lazy_jpeg(self):
        raw = Image.new("RGBA", (1320, 2868), (10, 20, 30, 255)).tobytes()
        image = wireless.portrait_image(raw, 1320, 2868)
        self.assertEqual(image.size, (440, 956))
        self.assertEqual(image.getpixel((5, 5)), (30, 20, 10))  # BGRX order
        odd = wireless.portrait_image(Image.new("RGBA", (660, 1434)).tobytes(), 660, 1434)
        self.assertEqual(odd.size, (440, 956))
        with self.assertRaises(ValueError):
            wireless.portrait_image(b"", 956, 440)

        frame = PixelFrame(7, image)
        self.assertIsInstance(frame, Frame)
        self.assertNotIn("jpeg", frame.__dict__)
        self.assertEqual(frame.thumb.size, (110, 239))
        self.assertEqual(frame.half.size, (220, 478))
        from kestrel.targeting import _frame_gray_array

        self.assertEqual(_frame_gray_array(frame)[0].shape, (478, 220))
        self.assertNotIn("jpeg", frame.__dict__)  # comparisons never encoded
        with Image.open(io.BytesIO(frame.jpeg)) as decoded:
            self.assertEqual(decoded.size, (440, 956))
        copy = frame.portrait()
        copy.putpixel((0, 0), (255, 255, 255))
        self.assertEqual(frame.portrait().getpixel((0, 0)), (30, 20, 10))


class Pump(unittest.IsolatedAsyncioTestCase):
    def mirror(self):
        m = wireless.Mirror.__new__(wireless.Mirror)
        m.pending = asyncio.Event()
        m.latest = None
        m.keyframe_requests = 0
        m.stalls = 0
        m._interval = None
        m.REARM_S = 0.02
        m.MIN_GAP_S = 0.01
        m.STALL_S = 0.2
        m._send_rtcp_pli = AsyncMock()
        return m

    async def test_keeps_requesting_keyframes_then_recovers(self):
        m, video = self.mirror(), wireless.WirelessVideo()
        task = asyncio.create_task(m.pump(video))
        await asyncio.sleep(0.09)
        self.assertGreaterEqual(m._send_rtcp_pli.await_count, 3)  # 3.1 asked once, then failed
        raw = Image.new("RGBA", (1320, 2868)).tobytes()
        m.latest = (time.monotonic_ns(), raw, 1320, 2868)
        m.pending.set()
        while video._frame is None:
            await asyncio.sleep(0.001)
        self.assertIsNone(video._error)
        self.assertIsInstance(video._frame, PixelFrame)
        self.assertEqual(m.stalls, 1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_lost_first_request_gets_one_fast_retry(self):
        m, video = self.mirror(), wireless.WirelessVideo()
        m.REARM_S = 0.3
        m.STALL_S = 2
        m._interval = 0.001
        sent = asyncio.Queue()
        m._send_rtcp_pli.side_effect = lambda: sent.put_nowait(time.monotonic())
        task = asyncio.create_task(m.pump(video))
        try:
            first = await asyncio.wait_for(sent.get(), 1)
            second = await asyncio.wait_for(sent.get(), 0.2)
            third = await asyncio.wait_for(sent.get(), 0.5)
            self.assertGreaterEqual(second - first, m.MIN_GAP_S * 0.9)
            self.assertGreaterEqual(third - second, m.REARM_S * 0.9)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_only_a_retryable_read_can_cut_short_complete_packet_loss(self):
        for retryable, moving in [(True, False), (True, True), (False, False)]:
            m, video = self.mirror(), wireless.WirelessVideo()
            video.retryable_read = retryable
            m._rtp_highest_seq = 100
            def packet():
                if moving:
                    m._rtp_highest_seq += 1
            m._send_rtcp_pli.side_effect = packet
            await asyncio.wait_for(m.pump(video), 1)
            self.assertIsInstance(video._error, ConnectionError)
            if retryable and not moving:
                self.assertEqual(m.keyframe_requests, 3)
            else:
                self.assertGreater(m.keyframe_requests, 3)

    async def test_gives_up_after_stall_budget(self):
        m, video = self.mirror(), wireless.WirelessVideo()
        await asyncio.wait_for(m.pump(video), 1)
        self.assertIsInstance(video._error, ConnectionError)
        self.assertGreater(video.wait_s, wireless.Mirror.STALL_S)  # readers outlast recovery


class IdleOcr(unittest.TestCase):
    def test_paces_only_when_nobody_is_waiting(self):
        video = Video()
        video.IDLE_AFTER_S, video.IDLE_INTERVAL_S = 0.0, 0.2
        start = time.monotonic()
        video._idle_pause(time.monotonic())
        self.assertGreaterEqual(time.monotonic() - start, 0.15)
        self.assertGreater(video.throttled, 0)

        video.wake()
        video.IDLE_AFTER_S = 5
        start = time.monotonic()
        video._idle_pause(time.monotonic())
        self.assertLess(time.monotonic() - start, 0.05)

        video.IDLE_AFTER_S = 0.0
        video._waiting = 1
        start = time.monotonic()
        video._idle_pause(time.monotonic())
        self.assertLess(time.monotonic() - start, 0.05)


class LiveLockState(unittest.IsolatedAsyncioTestCase):
    def service(self, updates):
        info = AsyncMock()
        info.standby_state_updates = Mock(side_effect=updates)
        cm = AsyncMock()
        cm.__aenter__.return_value = info
        return cm

    async def test_actions_read_the_watch_without_opening_services(self):
        async with StandbyWatch(self.service(stream(UNLOCKED, {"lockScreenVisible": True, "standByVisible": False}))) as watch:
            b = AsyncMock()
            b.watch = watch
            with patch("kestrel.session.DeviceInfoService", side_effect=AssertionError("opened a service")):
                await asyncio.sleep(0)
                with self.assertRaises(kestrel_session.Refused):
                    await kestrel_session.unlocked(b)
            b._display.assert_not_awaited()

    async def test_display_check_is_forced_only_before_input(self):
        async with StandbyWatch(self.service(stream(UNLOCKED))) as watch:
            b = AsyncMock()
            b.watch = watch
            self.assertFalse(await kestrel_session.unlocked(b))
            b._display.assert_awaited_with(force=True)
            await kestrel_session.unlocked(b, force_display=False)
            b._display.assert_awaited_with(force=False)

    async def test_broken_stream_falls_back_to_one_fresh_read(self):
        async def broken():
            raise ConnectionResetError()
            yield

        async with StandbyWatch(self.service(broken)) as watch:
            await asyncio.sleep(0)
            self.assertIsNone(await watch.state())
            b = AsyncMock()
            b.watch = watch
            with patch("kestrel.session.DeviceInfoService", return_value=self.service(stream({"lockScreenVisible": True, "standByVisible": False}))) as fresh:
                with self.assertRaises(kestrel_session.Refused):
                    await kestrel_session.unlocked(b)
                fresh.assert_called_once()

    async def test_watch_that_cannot_open_is_only_slower(self):
        cm = AsyncMock()
        cm.__aenter__.side_effect = OSError()
        async with StandbyWatch(cm) as watch:
            self.assertIsNone(await watch.state())
        cm.__aexit__.assert_not_awaited()


class Concurrent(unittest.IsolatedAsyncioTestCase):
    async def test_failure_still_closes_the_others(self):
        from contextlib import AsyncExitStack, asynccontextmanager

        closed = []

        @asynccontextmanager
        async def ok(name):
            try:
                yield name
            finally:
                closed.append(name)

        @asynccontextmanager
        async def bad():
            raise OSError("no service")
            yield

        with self.assertRaises(OSError):
            async with AsyncExitStack() as stack:
                await enter_all(stack, ok("apps"), bad(), ok("touch"))
        self.assertEqual(sorted(closed), ["apps", "touch"])


class FreshGuard(unittest.IsolatedAsyncioTestCase):
    def bridge(self, screens):
        info = AsyncMock()
        info.get_display_info.return_value = {"displays": [dict(active=True, nativeSize=[1320, 2868], pointScale=3, currentOrientation="rot0", backlightState="activeOn")]}
        video = Mock(count=0, max_guard_age_ns=50_000_000)
        video.screen.side_effect = screens
        return Bridge(AsyncMock(), info, AsyncMock(), 257, video)

    def at(self, age_ms, text="Home"):
        return Mock(text=text, arrived_ns=time.monotonic_ns() - int(age_ms * 1e6))

    async def test_stale_guard_screen_is_checked_again(self):
        b = self.bridge([self.at(80), self.at(0), self.at(0)])
        ready = lambda s: True
        ready.need = 1
        result = await b.tap(1, 1, guard=lambda s: s.text == "Home", ready=ready)
        self.assertEqual(b.rechecks, 1)
        self.assertLess(result.guard_age_ms, 50)
        b.hid.multi_tap.assert_awaited_once()

    async def test_changed_screen_on_recheck_withholds_input(self):
        b = self.bridge([self.at(80)])
        later = b.video.screen.side_effect
        b.video.screen.side_effect = lambda *a, **k: next(later, None) or (time.sleep(0.01) or self.at(0, "Other"))
        with self.assertRaisesRegex(GuardMiss, "frame_too_old"):
            await b.tap(1, 1, guard=lambda s: s.text == "Home", ready=lambda s: True)
        b.hid.multi_tap.assert_not_awaited()

    async def test_unchecked_ready_needs_one_screen(self):
        b = self.bridge([self.at(0), self.at(0)])
        ready = lambda s: True
        ready.need = 1
        await b.tap(1, 1, guard=lambda s: True, ready=ready)
        self.assertEqual(b.video.screen.call_count, 2)  # guard + one result screen


class Preview(unittest.IsolatedAsyncioTestCase):
    async def test_moving_video_under_still_text_returns_early(self):
        lines = (Line("Caption", (20, 700, 200, 720)), Line("Profile", (360, 900, 420, 920)))

        def shot(ns, shade):
            return Screen(Mock(arrived_ns=ns, thumb=Image.new("L", (110, 239), shade)), lines)

        video = Mock()
        video.screen.side_effect = [shot(60_000_000 * i, 40 * (i % 2) + 20) for i in range(1, 40)]
        start = time.monotonic()
        got = await kestrel_session.preview(video, shot(0, 0))
        self.assertLess(time.monotonic() - start, 0.2)
        self.assertLessEqual(got.arrived_ns, 180_000_000)


def tiktok(caption, ns=1):
    img = Image.new("RGB", (440, 956), (0, 0, 0))
    return screen(img, (caption, (20, 760, 300, 780)), ("Home", (20, 900, 70, 920)), ("Profile", (370, 900, 420, 920)), ns=ns)


class Feed(unittest.IsolatedAsyncioTestCase):
    def test_detection(self):
        before = tiktok("first video caption")
        self.assertTrue(feeds.feed(before))
        self.assertTrue(feeds.advanced(before)(tiktok("another clip entirely")))
        self.assertFalse(feeds.advanced(before)(tiktok("first video caption")))

    async def test_feed_swipe_is_short_and_reports_advance(self):
        b = AsyncMock()
        b.video = Mock()
        session = kestrel_session.Session(b)
        session.previous = tiktok("first video caption")
        after = tiktok("another clip entirely", ns=5)
        calls = {}

        async def swipe(*args, **kwargs):
            calls.update(kwargs)
            self.assertTrue(kwargs["ready"](after))
            b.last = after
            return Result(1, 1, 1, 1)

        b.swipe = swipe
        with patch("kestrel.session.unlocked", new=AsyncMock()), patch("kestrel.session.preview", new=AsyncMock(return_value=after)):
            data = await session.run(dict(op="swipe", direction="up"))
        self.assertEqual(calls["duration"], feeds.SWIPE_MS / 1000)
        self.assertEqual(calls["ready"].need, 1)
        self.assertTrue(data["advanced"])


def sheet(selected=(), names=("alex", "jordan", "Sharifaxoxo"), up=0):
    img = Image.new("RGB", (440, 956), (250, 250, 250))
    d = ImageDraw.Draw(img)
    lines = [("Send to", (20, 560 - up, 120, 580 - up))]
    for i, name in enumerate(names):
        x = 40 + 110 * i
        d.ellipse((x, 620 - up, x + 60, 680 - up), fill=(120, 120, 120))
        if name in selected:
            d.ellipse((x + 38, 656 - up, x + 60, 678 - up), fill=(255, 40, 80))
        lines.append((name, (x, 690 - up, x + 70, 706 - up)))
    return screen(img, *lines)


class Select(unittest.IsolatedAsyncioTestCase):
    def test_validation_and_expansion(self):
        mcp.validate(dict(op="select", labels=["alex", "jordan"], guard="Send to"))
        for bad in (
            dict(op="select", labels=["alex", "ALEX"], guard="Send to"),
            dict(op="select", labels=["alex", "Send"], guard="Send to"),
            dict(op="select", labels=["alex", "jordan"]),
            dict(op="select", labels=["alex"], guard="Send to"),
            dict(op="select", labels=["alex", "jordan"], guard="Send to", x=4),
        ):
            with self.assertRaises(ValueError):
                mcp.validate(bad)
        steps = mcp.expand_select(dict(labels=["a", "b"], guard="g", expect="Send", region="bottom"), mark=True)
        self.assertEqual(steps[-1], dict(op="tap", label="b", guard="g", region="bottom", mark=True, expect="Send"))
        self.assertTrue(mcp.interruptible({"op": "select"}))

    def test_item_change_evidence(self):
        before = sheet()
        match = Match((75, 698), (40.4, 689.7, 110.2, 706.3), "ocr_exact", text="alex")  # OCR boxes are floats
        self.assertTrue(kestrel_session.item_changed(before, sheet(selected=("alex",)), match))
        self.assertFalse(kestrel_session.item_changed(before, sheet(), match))
        self.assertFalse(kestrel_session.item_changed(before, sheet(names=("jordan", "alex", "x")), match))
        # TikTok's sheet grows after the first pick and the whole row rises about 50 pt.
        grown = sheet(selected=("alex",), up=51)  # odd shifts once broke the crop sizes
        self.assertTrue(kestrel_session.item_changed(before, grown, match, "Send to"))
        self.assertFalse(kestrel_session.item_changed(before, sheet(up=51), match, "Send to"))
        self.assertFalse(kestrel_session.item_changed(before, grown, match))

    async def test_unchanged_item_stops_the_selection(self):
        b = AsyncMock()
        b.video = Mock()
        before, after = sheet(), sheet()

        async def tap_on(at, **kwargs):
            self.assertIsNotNone(at(before))
            b.last = after
            return Result(1, 1, 1, 1)

        b.tap_on = tap_on
        session = kestrel_session.Session(b)
        session.previous = before
        with patch("kestrel.session.unlocked", new=AsyncMock()), patch("kestrel.session.preview", new=AsyncMock(return_value=after)):
            data = await session.run(dict(op="tap", label="alex", guard="Send to", mark=True))
        self.assertEqual(data["error"], "selection_unconfirmed")
        self.assertFalse(data["verified"])
        self.assertIn("undo", data["recovery"])


class FieldTap(unittest.TestCase):
    base = dict(frame="f", guard="To", text="hello", field_box=[20, 600, 380, 640], x=410, y=620)

    def test_shortcut_and_geometry(self):
        mcp.validate(dict(op="verified_tap", authorized=True, **self.base))
        self.assertEqual(mcp.simplify(dict(op="verified_tap", **self.base))["strict"], True)
        with self.assertRaisesRegex(ValueError, r"field_box \[20, 600, 380, 604\]|within 16 pt"):
            mcp.validate(dict(op="verify_field", **dict(self.base, x=200, y=621)))
        with self.assertRaisesRegex(ValueError, "Missing \\['guard'\\]"):
            mcp.validate(dict(op="verify_field", **{k: v for k, v in self.base.items() if k != "guard"}))
        with self.assertRaisesRegex(ValueError, "Remove \\['label'\\]"):
            mcp.validate(dict(op="tap", label="To", strict=True, authorized=True, **self.base))


class Diagnosis(unittest.TestCase):
    def field(self, value, confidence=0.6):
        return Screen(None, (Line("Message", (20, 560, 120, 580), 1.0), Line(value, (20, 600, 300, 620), confidence)))

    def test_statuses(self):
        a = dict(text="see you at 5")
        empty = self.field("iMessage")
        self.assertEqual(readback.diagnose(empty, self.field("see you at 5"), a, (100, 610))["status"], "near_match")
        self.assertEqual(readback.diagnose(empty, self.field("see y0u at 5"), a, (100, 610))["status"], "near_match")
        self.assertEqual(readback.diagnose(empty, self.field("iMessage"), a, (100, 610))["status"], "absent")
        moved = Screen(None, (Line("see you at 5", (20, 300, 300, 320), 1.0),))
        self.assertEqual(readback.diagnose(empty, moved, a, (100, 610))["status"], "elsewhere")
        self.assertEqual(readback.diagnose(self.field("see you at 5", 1.0), self.field("see you at 5"), a, (100, 610))["status"], "already_present")
        self.assertEqual(set(readback.RECOVERY), {"already_present", "near_match", "elsewhere", "partial", "absent", "lines_partial"})

    def test_failure_detail(self):
        s = Screen(None, (Line("AlexRivera", (10, 10, 100, 30)), Line("Settings", (10, 50, 100, 70))))
        self.assertEqual(kestrel_session.failure_detail("target_not_found", None, s, dict(label="Alex Rivera"))["closest"][0][0], "AlexRivera")
        old = Screen(None, (Line("Send", (10, 700, 60, 720)),))
        new = Screen(None, (Line("Send", (10, 700, 60, 720)), Line("New message", (10, 90, 200, 110))))
        self.assertEqual(kestrel_session.failure_detail("content_changed", old, new, {}), {"added": ["New message"], "removed": []})


class StrictBanner(unittest.TestCase):
    def pair(self, banner=True, motion=False):
        img1 = Image.new("RGB", (440, 956), (245, 245, 245))
        img2 = img1.copy()
        d = ImageDraw.Draw(img2)
        if banner:
            d.rounded_rectangle((10, 60, 430, 160), radius=20, fill=(60, 60, 60))
        if motion:
            d.rectangle((0, 300, 440, 500), fill=(10, 10, 10))
        body = [("Send", (360, 860, 420, 880)), ("Saved", (20, 240, 120, 260))]
        prev = screen(img1, ("Chats", (20, 100, 100, 120)), *body)
        extra = [("Messages now", (70, 80, 300, 96)), ("Alex: are you coming", (70, 110, 380, 128))] if banner else [("Chats", (20, 100, 100, 120))]
        cur = screen(img2, *extra, *body)
        return prev, cur

    def test_banner_far_from_control_is_tolerated_and_named(self):
        prev, cur = self.pair()
        m = resolve_target(Target(hint=(390, 870), guard="Saved", strict=True), cur, previous=prev)
        self.assertIsInstance(m, Match)
        self.assertEqual(m.method, "strict_banner")

    def test_motion_below_banner_or_body_change_still_refused(self):
        prev, cur = self.pair(motion=True)
        self.assertEqual(resolve_target(Target(hint=(390, 870), guard="Saved", strict=True), cur, previous=prev).reason, "guard_changed")
        prev, cur = self.pair()
        cur = Screen(cur.frame, cur.lines + (Line("Delivered", (300, 820, 420, 840)),))
        self.assertEqual(resolve_target(Target(hint=(390, 870), guard="Saved", strict=True), cur, previous=prev).reason, "content_changed")
        prev, cur = self.pair()
        self.assertEqual(resolve_target(Target(hint=(390, 230), guard="Saved", strict=True), cur, previous=prev).reason, "content_changed")


class IconOverVideo(unittest.TestCase):
    def frames(self, count_y=455):
        img1 = Image.effect_noise((440, 956), 90).convert("RGB")
        img2 = Image.effect_noise((440, 956), 90).convert("RGB")
        prev = screen(img1, ("1234", (380, 445, 420, 465)))
        cur = screen(img2, ("1234", (380, count_y - 10, 420, count_y + 10)))
        return prev, cur

    def test_still_count_label_anchors_the_icon(self):
        prev, cur = self.frames()
        m = resolve_target(Target(hint=(400, 410)), cur, previous=prev)
        self.assertIsInstance(m, Match)
        self.assertEqual((m.method, m.point), ("anchor_static", (400, 410)))

    def test_moved_label_is_not_an_anchor(self):
        prev, cur = self.frames(count_y=520)
        self.assertIsInstance(resolve_target(Target(hint=(400, 410)), cur, previous=prev), Miss)


class AppCache(unittest.IsolatedAsyncioTestCase):
    async def test_saved_names_skip_listing_and_misses_refresh(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"KESTREL_STATE_DIR": root}):
            kestrel_session.write_apps("phone", [("TikTok", "com.zhiliaoapp.musically")])
            device = AsyncMock()
            device.apps.list_apps.return_value = [{"name": "Clock", "bundleIdentifier": "com.apple.mobiletimer"}]
            session = kestrel_session.Session(device, "phone")
            self.assertEqual(await session._resolve_bundle(dict(app="tiktok")), ("com.zhiliaoapp.musically", None))
            device.apps.list_apps.assert_not_awaited()
            self.assertEqual(await session._resolve_bundle(dict(app="Clock")), ("com.apple.mobiletimer", None))
            device.apps.list_apps.assert_awaited_once()
            self.assertEqual(kestrel_session.read_apps("phone"), [("Clock", "com.apple.mobiletimer")])
            self.assertIsNone(kestrel_session.read_apps("other phone"))
            kestrel_session.clear_apps()
            self.assertIsNone(kestrel_session.read_apps("phone"))


class Compact(unittest.TestCase):
    def test_unchanged_lines_are_flagged_once_delivered(self):
        first = {"frame": "a", "lines": [["Home", 1, 2]]}
        key = kestrel_session.compact_lines(first, None)
        self.assertIn("lines", first)
        again = {"frame": "b", "lines": [["Home", 1, 2]]}
        self.assertEqual(kestrel_session.compact_lines(again, key), key)
        self.assertTrue(again["lines_unchanged"])
        self.assertNotIn("lines", again)
        cancelled = {"frame": "c", "lines": [["Other", 1, 2]]}
        self.assertEqual(kestrel_session.compact_lines(cancelled, key, delivered=False), key)


class Adapter(unittest.TestCase):
    def test_short_instructions_without_legacy(self):
        server = mcp.MCPServer(Mock())
        init = server.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init["result"]["instructions"], mcp.SHORT_GUIDE)
        tools = server.handle_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        self.assertEqual(tools["result"]["tools"][0]["name"], mcp.TOOL_NAME)
        self.assertIn("Kestrel", tools["result"]["tools"][0]["description"])

    def test_spare_worker_is_reused_and_timed(self):
        fake = [sys.executable, "-c", "import json,sys; sys.stdin.readline(); print(json.dumps({'frame':'f','jpeg':'j'}), flush=True); sys.stdin.readline()"]
        import subprocess

        def spawn(spare=False):
            return subprocess.Popen(fake, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

        worker = mcp.Worker()
        worker.spare_enabled = True
        worker._spawn = Mock(side_effect=spawn)
        worker._prepare_spare()
        spare = worker.spare
        self.assertIsNotNone(spare)
        data = worker.request({"op": "observe"})
        self.assertIs(worker.proc, spare)
        self.assertTrue(data["startup"]["spare"])
        self.assertIn("worker_ms", data["startup"])
        worker.shutdown()
        self.assertIsNone(worker.spare)
        self.assertEqual(worker._spawn.call_count, 1)

    def test_adapter_start_readies_a_spare_before_the_first_call(self):
        worker = mcp.Worker()
        worker._spawn = Mock(return_value=Mock(poll=Mock(return_value=None)))
        worker.enable_spare()
        self.assertTrue(worker.spare_enabled)
        worker._spawn.assert_called_once_with(spare=True)
        self.assertIsNotNone(worker.spare)


class Guide(unittest.TestCase):
    def test_examples_validate(self):
        examples = [
            {"op": "launch", "app": "Clock", "expect": "World Clock"},
            {"op": "batch", "steps": [{"op": "tap", "label": "World Clock", "guard": "Alarms"}, {"op": "type", "label": "Search", "guard": "World Clock", "text": "Oslo", "expect": "Oslo, Norway"}]},
            {"op": "select", "labels": ["Alice", "Bob"], "guard": "Share"},
            {"op": "wait_for", "expect": "Done", "region": "top", "stable_ms": 500},
        ]
        for block in examples:
            mcp.validate(block)


if __name__ == "__main__":
    unittest.main()


class Fixes321(unittest.TestCase):
    """From the three-model benchmark on 17 Dec 2026."""

    def test_point_on_playing_video_with_still_interface(self):
        ui = (("Home", (20, 900, 70, 920)), ("Profile", (370, 900, 420, 920)), ("Send to", (186, 594, 252, 610)), ("Sam", (370, 690, 395, 704)))
        prev = screen(Image.effect_noise((440, 956), 90).convert("RGB"), *ui)
        cur = screen(Image.effect_noise((440, 956), 90).convert("RGB"), *ui)
        m = resolve_target(Target(hint=(220, 300)), cur, previous=prev)
        self.assertEqual((m.method, m.point), ("layout_static", (220, 300)))
        moved = screen(Image.effect_noise((440, 956), 90).convert("RGB"), *[(t, (b[0], b[1] - 40, b[2], b[3] - 40)) for t, b in ui])
        self.assertIsInstance(resolve_target(Target(hint=(220, 300)), moved, previous=prev), Miss)
        self.assertIsInstance(resolve_target(Target(hint=(219, 602)), cur, previous=prev), (Match, Miss))
        self.assertNotEqual(getattr(resolve_target(Target(hint=(219, 602)), cur, previous=prev), "method", None), "layout_static")

    def test_select_drops_frame(self):
        notes = []
        a = mcp.normalize(dict(op="select", frame="f", labels=["a", "b"], guard="g"), notes)
        self.assertNotIn("frame", a)
        mcp.validate(a)
        self.assertTrue(notes)

    def test_failed_close_keeps_session_when_nothing_ran(self):
        worker = Mock()
        server = mcp.MCPServer(worker, enforce_approvals=False)
        call = lambda **a: json.loads(server.handle_call({"name": mcp.TOOL_NAME, "arguments": a})["content"][0]["text"])
        worker.request.return_value = {"error": "target_moved_or_missing", "executed": False, "recoverable": True}
        data = call(op="tap", label="Home", close=True)
        worker.close.assert_not_called()
        self.assertFalse(data["closed"])
        self.assertIn("close_deferred", data)
        worker.request.return_value = {"error": "expectation_missed", "executed": True, "recoverable": True}
        self.assertTrue(call(op="tap", label="Home", close=True)["closed"])
        worker.close.assert_called_once()
