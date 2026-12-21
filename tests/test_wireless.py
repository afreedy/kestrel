import asyncio
from collections import deque
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image

import kestrel.mcp_server as kestrel_mcp
import kestrel.session as kestrel_session
import kestrel.wireless as wireless
from kestrel.video import Frame


class Pairing(unittest.IsolatedAsyncioTestCase):
    async def test_prefer_cable_but_never_guess_identity(self):
        phone = SimpleNamespace(is_usb=True, serial="paired")
        nearby = SimpleNamespace(is_usb=False, serial="other")
        with patch("kestrel.wireless.list_devices", side_effect=[[nearby], [phone, nearby], [phone], [phone, phone]]):
            self.assertEqual(await wireless.select_transport("paired"), "wifi")
            self.assertEqual(await wireless.select_transport("paired"), "usb")
            with self.assertRaises(RuntimeError):
                await wireless.select_transport("other")
            with self.assertRaises(RuntimeError):
                await wireless.select_transport("paired")

    async def test_wrong_or_changed_phone_closes_tunnel(self):
        for returned, devices in [("other", []), ("paired", [SimpleNamespace(is_usb=True, serial="paired")])]:
            tunnel = AsyncMock()
            tunnel.aopen.return_value = SimpleNamespace(udid=returned)
            with patch("kestrel.wireless.NativeRemotedTunnel", return_value=tunnel), patch(
                "kestrel.wireless.list_devices", return_value=devices
            ):
                with self.assertRaises(wireless.WirelessUnavailable):
                    async with wireless.paired_wifi("paired"):
                        self.fail("wrong phone reached capture")
                tunnel.aclose.assert_awaited_once()

    def test_spare_warms_only_the_paired_wifi_tunnel(self):
        wifi = [SimpleNamespace(is_usb=False, serial="paired")]
        usb = [SimpleNamespace(is_usb=True, serial="paired")]
        for devices, held in [(wifi, True), (usb, False)]:
            session = Mock()
            with patch("kestrel.wireless.list_devices", return_value=devices), patch(
                "kestrel.wireless.native_tunnel._RemotePairingSession", return_value=session
            ), patch("kestrel.wireless.native_tunnel._libxpc"):
                result = wireless.warm_wifi_tunnel("paired")
            self.assertIs(result, session if held else None)
            if held:
                session.browse.assert_called_once_with("paired")
                session.open_tunnel.assert_called_once_with()
            else:
                session.browse.assert_not_called()

    def test_failed_warm_tunnel_releases_and_falls_back(self):
        session = Mock()
        session.open_tunnel.side_effect = RuntimeError("remotepairingd refused")
        with patch("kestrel.wireless.list_devices", return_value=[SimpleNamespace(is_usb=False, serial="paired")]), patch(
            "kestrel.wireless.native_tunnel._RemotePairingSession", return_value=session
        ), patch("kestrel.wireless.native_tunnel._libxpc"):
            self.assertIsNone(wireless.warm_wifi_tunnel("paired"))
        session.close.assert_called_once_with()

    async def test_locked_wifi_phone_never_starts_capture(self):
        async def states():
            yield {"lockScreenVisible": True, "standByVisible": False}
            await asyncio.Event().wait()  # a real standby stream stays open

        info = AsyncMock()
        info.standby_state_updates = Mock(return_value=states())
        with patch("kestrel.wireless.list_devices", return_value=[]), patch("kestrel.session.device_lock"), patch(
            "kestrel.wireless.NativeRemotedTunnel", return_value=AsyncMock(aopen=AsyncMock(return_value=SimpleNamespace(udid="paired")))
        ), patch("kestrel.session.DeviceInfoService") as service, patch("kestrel.session.wifi_video") as capture:
            service.return_value.__aenter__.return_value = info
            with self.assertRaises(kestrel_session.Refused):
                async with kestrel_session.open_phone("paired", False):
                    self.fail("opened a locked device")
            capture.assert_not_called()


class Recovery(unittest.TestCase):
    def test_no_cached_frame_after_disconnect(self):
        video = wireless.WirelessVideo()
        video.publish(Frame(1, b"old"))
        video.fail(ConnectionError())
        with self.assertRaises(RuntimeError):
            video.after(0)
        with self.assertRaises(RuntimeError):
            video.screen(0)

    def test_disconnect_does_not_replay_or_accept_more_input(self):
        for op in ("tap", "type", "control", "batch", "swipe", "launch"):
            worker = kestrel_mcp.Worker()
            worker._request = Mock(side_effect=[
                {"transport": "wifi", "error": "ConnectionResetError", "uncertain": True},
                {"frame": "new", "jpeg": "fresh", "transport": "wifi"},
                {"executed": True},
            ])
            self.assertTrue(worker.request(dict(op=op))["uncertain"])
            self.assertFalse(worker.request(dict(op="tap", frame="old"))["executed"])
            self.assertFalse(worker.request(dict(op="observe", changed=True))["executed"])
            self.assertEqual(worker.request(dict(op="observe"))["frame"], "new")
            self.assertTrue(worker.request(dict(op="swipe"))["executed"])
            self.assertEqual([c.args[0]["op"] for c in worker._request.call_args_list], [op, "observe", "swipe"])

    @patch("kestrel.mcp_server.time.sleep")
    def test_one_reconnect_for_plain_observe_only(self, sleep):
        worker = kestrel_mcp.Worker()
        worker._request = Mock(side_effect=[
            {"transport": "wifi", "error": "wifi_stream_lost"},
            {"transport": "wifi", "frame": "new", "jpeg": "image"},
        ])
        result = worker.request(dict(op="observe"))
        self.assertEqual(result["frame"], "new")
        self.assertTrue(result["capture_retried"])
        self.assertEqual(worker._request.call_args.args[0], dict(op="observe", capture="video"))

    def test_bad_aspect_ratio_rejected(self):
        with self.assertRaises(ValueError):
            wireless.portrait_jpeg(b"", 956, 440)


class _FakeUdp:
    def __init__(self):
        self._queue = asyncio.Queue()

    def push(self, packet):
        self._queue.put_nowait(packet)

    async def recv(self, bufsize=65535):
        return await self._queue.get()


_RTCP_SR = b"\x80\xc8\x00\x06" + b"\x00" * 24


class StaticStream(unittest.IsolatedAsyncioTestCase):
    def mirror(self):
        m = wireless.Mirror.__new__(wireless.Mirror)
        m._loop = asyncio.get_running_loop()
        m.pending = asyncio.Event()
        m.latest = None
        m.keyframe_requests = 0
        m.stalls = 0
        m._interval = None
        m._keyframe_required = False
        m._refresh_pending = False
        m._rtp_highest_seq = 100
        m._frames_emitted = 0
        m._transcoder = None
        m._au_byte_window = deque()
        m._rps_tracker = Mock()
        m._feed_task = None
        m._rtcp_task = None
        m.STALL_S = 0.25
        m.HEARTBEAT_S = 0.14
        m.STATIC_REFRESH_S = 0.02
        m.REARM_S = 0.05
        m.MIN_GAP_S = 0.025
        m._send_rtcp_pli = AsyncMock()
        return m

    async def test_stopped_decoder_recovers_from_new_keyframe(self):
        m, video = self.mirror(), wireless.WirelessVideo()
        m._clients = set()
        m._pli_tasks = set()
        m._transcoder = Mock(spec=wireless.FastHevcTranscoder)
        m._transcoder._stop = Mock()
        m._transcoder._stop.is_set.return_value = True
        m._ready = asyncio.Event()
        fresh = Image.new("RGB", (440, 956), "red")

        async def keyframe():
            if m._refresh_pending:
                m._transcoder = None
                m._refresh_pending = False
                m._idr_observed = True
                m.accept_image(time.monotonic_ns(), fresh)

        m._send_rtcp_pli.side_effect = keyframe
        task = asyncio.create_task(m.pump(video))
        try:
            frame = await asyncio.to_thread(video.after, 0, 0.5)
            self.assertEqual(frame.portrait().getpixel((0, 0)), (255, 0, 0))
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_static_screen_with_rtcp_heartbeats_stays_alive_without_plis(self):
        m, video, udp = self.mirror(), wireless.WirelessVideo(), _FakeUdp()
        raw1 = Image.new("RGBA", (1320, 2868), (10, 20, 30, 255)).tobytes()
        raw2 = Image.new("RGBA", (1320, 2868), (200, 100, 50, 255)).tobytes()
        feed = asyncio.create_task(m._udp_recv_and_pipe(udp))
        m._feed_task = feed
        udp.push(_RTCP_SR)
        await asyncio.sleep(0.01)
        m.latest = (time.monotonic_ns(), raw1, 1320, 2868)
        m.pending.set()
        task = asyncio.create_task(m.pump(video))
        try:
            first = await asyncio.to_thread(video.after, 0, 0.5)
            for _ in range(9):
                await asyncio.sleep(0.04)
                udp.push(_RTCP_SR)
            self.assertIsNone(video._error)
            self.assertEqual(m.keyframe_requests, 0)
            self.assertEqual(m.stalls, 0)
            refreshed = await asyncio.to_thread(video.after, first.arrived_ns, 0.2)
            self.assertGreater(refreshed.arrived_ns, first.arrived_ns)
            self.assertEqual(refreshed.portrait().getpixel((0, 0)), (30, 20, 10))
            m._rtp_highest_seq = 105
            udp.push(_RTCP_SR)
            m.latest = (time.monotonic_ns(), raw2, 1320, 2868)
            m.pending.set()
            changed = await asyncio.to_thread(video.after, refreshed.arrived_ns, 0.2)
            while changed.portrait().getpixel((0, 0)) != (50, 100, 200):
                changed = await asyncio.to_thread(video.after, changed.arrived_ns, 0.2)
            self.assertEqual(m.keyframe_requests, 0)
        finally:
            task.cancel()
            feed.cancel()
            await asyncio.gather(task, feed, return_exceptions=True)

    async def test_static_screen_fails_when_heartbeats_stop(self):
        m, video, udp = self.mirror(), wireless.WirelessVideo(), _FakeUdp()
        raw = Image.new("RGBA", (1320, 2868)).tobytes()
        feed = asyncio.create_task(m._udp_recv_and_pipe(udp))
        m._feed_task = feed
        task = asyncio.create_task(m.pump(video))
        try:
            udp.push(_RTCP_SR)
            await asyncio.sleep(0.01)
            m.latest = (time.monotonic_ns(), raw, 1320, 2868)
            m.pending.set()
            await asyncio.to_thread(video.after, 0, 0.5)
            await asyncio.wait_for(task, 1.0)
            self.assertIsInstance(video._error, ConnectionError)
            self.assertGreater(m.keyframe_requests, 0)
            with self.assertRaises(RuntimeError):
                video.after(0)
        finally:
            task.cancel()
            feed.cancel()
            await asyncio.gather(task, feed, return_exceptions=True)

    async def test_decode_error_still_requests_pli_despite_rtcp_heartbeats(self):
        m, video, udp = self.mirror(), wireless.WirelessVideo(), _FakeUdp()
        raw = Image.new("RGBA", (1320, 2868)).tobytes()
        feed = asyncio.create_task(m._udp_recv_and_pipe(udp))
        m._feed_task = feed
        task = asyncio.create_task(m.pump(video))
        try:
            udp.push(_RTCP_SR)
            await asyncio.sleep(0.01)
            m.latest = (time.monotonic_ns(), raw, 1320, 2868)
            m.pending.set()
            await asyncio.to_thread(video.after, 0, 0.5)
            m._keyframe_required = True
            for _ in range(8):
                await asyncio.sleep(0.04)
                udp.push(_RTCP_SR)
                if task.done():
                    break
            await asyncio.wait_for(task, 1.0)
            self.assertIsInstance(video._error, ConnectionError)
            self.assertGreater(m.keyframe_requests, 0)
        finally:
            task.cancel()
            feed.cancel()
            await asyncio.gather(task, feed, return_exceptions=True)

    async def test_undecoded_rtp_traffic_still_requests_pli_despite_rtcp_heartbeats(self):
        m, video, udp = self.mirror(), wireless.WirelessVideo(), _FakeUdp()
        raw = Image.new("RGBA", (1320, 2868)).tobytes()
        feed = asyncio.create_task(m._udp_recv_and_pipe(udp))
        m._feed_task = feed
        task = asyncio.create_task(m.pump(video))
        try:
            udp.push(_RTCP_SR)
            await asyncio.sleep(0.01)
            m.latest = (time.monotonic_ns(), raw, 1320, 2868)
            m.pending.set()
            await asyncio.to_thread(video.after, 0, 0.5)
            m._rtp_highest_seq = 101
            for _ in range(8):
                await asyncio.sleep(0.04)
                udp.push(_RTCP_SR)
                if task.done():
                    break
            await asyncio.wait_for(task, 1.0)
            self.assertIsInstance(video._error, ConnectionError)
            self.assertGreater(m.keyframe_requests, 0)
        finally:
            task.cancel()
            feed.cancel()
            await asyncio.gather(task, feed, return_exceptions=True)

    async def test_series_classifies_preflight_wifi_drop_without_false_uncertainty(self):
        for phase, expected_uncertain in [("preflight", False), ("input", True)]:
            device = Mock(phase=phase)
            session = kestrel_session.Session(device)
            session.run = AsyncMock(side_effect=RuntimeError("Wi-Fi stream unavailable"))
            result = await session.series({"op": "swipe", "direction": "up", "count": 1})
            self.assertEqual(result["error"], "wifi_stream_lost")
            self.assertEqual(result["phase"], phase)
            self.assertEqual(result["uncertain"], expected_uncertain)
            self.assertFalse(result["executed"])
            self.assertEqual(result["swipes"], 0)

    async def test_mirror_accept_image_publishes_without_portrait_resize(self):
        from PIL import Image
        rsd = Mock()
        rsd.service.address = ("fd00::1", 0)
        m = wireless.Mirror(rsd)
        m._keyframe_required = True
        m._idr_observed = False
        img1 = Image.new("RGB", (440, 956), (10, 20, 30))
        m.accept_image(time.monotonic_ns(), img1)
        self.assertFalse(m.pending.is_set())
        m._idr_observed = True
        img2 = Image.new("RGB", (440, 956), (40, 50, 60))
        m.accept_image(time.monotonic_ns(), img2)
        self.assertFalse(m._keyframe_required)
        self.assertTrue(m.pending.is_set())
        video = wireless.WirelessVideo()
        task = asyncio.create_task(m.pump(video))
        try:
            with patch.object(wireless, "portrait_image", side_effect=AssertionError("should not resize")):
                frame = await asyncio.to_thread(video.after, 0, 0.5)
            self.assertIs(frame._image, img2)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def test_fast_transcoder_drains_backlog_and_emits_latest_only(self):
        import queue, threading
        tc = object.__new__(wireless.FastHevcTranscoder)
        tc._inq = queue.Queue()
        tc._stop = threading.Event()
        tc._on_decode_error = None
        fed, converted, released = [], [], []
        outq = queue.Queue()

        class FakeDec:
            def drain(self):
                while not outq.empty():
                    yield outq.get_nowait()

        tc._dec = FakeDec()
        tc._feed_sync = lambda item: (fed.append(item), outq.put((0, f"buf-{item}")))
        tc._convert_and_emit = lambda buf: (converted.append(buf), tc._stop.set())
        tc._inq.put(b"au1")
        tc._inq.put(b"au2")
        tc._inq.put(b"au3")
        with patch.object(wireless.vt_jpeg.cf, "CFRelease", side_effect=released.append):
            tc._run()
        self.assertEqual(fed, [b"au1", b"au2", b"au3"])
        self.assertEqual(converted, ["buf-b'au3'"])
        self.assertEqual(released, ["buf-b'au1'", "buf-b'au2'", "buf-b'au3'"])
