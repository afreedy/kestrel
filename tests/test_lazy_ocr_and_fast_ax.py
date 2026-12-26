"""Regressions for lazy OCR, pixel-triggered overlay checks, AX-first send verification, and fast AX."""

from __future__ import annotations

from dataclasses import replace
from io import BytesIO
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image, ImageDraw

from kestrel.ax_archive import AXRect, AXTranslationObject
from kestrel.ax_remote import (
    ATTR_ELEMENT_TOKEN,
    ATTR_ENABLED,
    ATTR_FRAME,
    ATTR_LABEL,
    ATTR_VALUE,
    ATTR_VISIBLE,
    AXAppInfo,
    AXNode,
    AXTreeSnapshot,
    RemoteAXClient,
)
from kestrel.bridge import Result
from kestrel.execution import LiveAXManager
from kestrel.geometry import DEFAULT_GEOMETRY
from kestrel import readback
from kestrel.screen import Line, Screen
from kestrel.session import Session
from kestrel.video import PixelFrame, Video
from kestrel.world_model import WorldModel

from test_world_model_architecture import _FakeAlarmDevice


def _make_chat_image(*, cursor_on: bool = False, button_color=(0, 122, 255), banner: bool = False):
    img = Image.new("RGB", (440, 956), (245, 245, 247))
    draw = ImageDraw.Draw(img)
    # Header bar
    draw.rectangle((0, 50, 440, 120), fill=(255, 255, 255))
    # Composer box
    draw.rectangle((72, 888, 330, 932), fill=(255, 255, 255), outline=(200, 200, 205))
    if cursor_on:
        draw.rectangle((190, 896, 192, 922), fill=(0, 122, 255))
    # Distinct Send button at (391, 908)
    draw.ellipse((375, 892, 407, 924), fill=button_color)
    draw.polygon([(386, 908), (397, 900), (397, 916)], fill=(255, 255, 255))
    if banner:
        draw.rectangle((12, 60, 428, 155), fill=(30, 30, 35))
    return img


def _pixel_frame(img, *, arrived_ns=None):
    return PixelFrame(arrived_ns or time.monotonic_ns(), img, geometry=DEFAULT_GEOMETRY)


def _node(
    node_id,
    role,
    label,
    frame,
    *,
    value=None,
    secure=False,
    translation=None,
    idx=0,
):
    return AXNode(
        node_id=node_id,
        key=f"1:{node_id}",
        pid=1,
        app_pid=1,
        parent_id="n0",
        children=(),
        depth=1,
        path=(idx,),
        role=role,
        label=label,
        value=value,
        enabled=True,
        visible=True,
        secure=secure,
        frame=frame,
        translation=translation,
        element_data_token=node_id.encode(),
    )


class LazyOCRVideoAndWorldModel(unittest.TestCase):
    def test_lazy_video_raw_screen_never_runs_ocr_and_caches_on_demand(self):
        video = Video(geometry=DEFAULT_GEOMETRY, lazy_ocr=True)
        img = _make_chat_image()
        frame = _pixel_frame(img)
        video.publish(frame)

        raw = video.raw_screen()
        self.assertFalse(raw.ocr_ran)
        self.assertEqual(raw.lines, ())
        self.assertEqual(raw.ocr_ms, 0.0)
        self.assertEqual(video.recognized, 0)

        calls = []

        def fake_ocr(jpeg, geometry=None):
            calls.append(len(jpeg))
            return (Line("Message", (80, 900, 150, 920), 0.99),)

        s1 = video.recognize_frame(frame, ocr=fake_ocr)
        self.assertTrue(s1.ocr_ran)
        self.assertEqual(len(calls), 1)

        # Identical second frame reuses cached OCR lines without invoking Vision again.
        frame2 = _pixel_frame(img.copy(), arrived_ns=frame.arrived_ns + 10_000_000)
        s2 = video.recognize_frame(frame2, ocr=fake_ocr)
        self.assertTrue(s2.ocr_ran)
        self.assertEqual(s2.ocr_ms, 0.0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(video.skipped, 1)

    def test_world_model_pixel_trigger_detects_banner_without_eager_ocr(self):
        wm = WorldModel(DEFAULT_GEOMETRY)
        calm_img = _make_chat_image(banner=False)
        banner_img = _make_chat_image(banner=True)
        calm_frame = _pixel_frame(calm_img, arrived_ns=1_000_000)
        calm_screen = Screen(calm_frame, (), 0.0, geometry=DEFAULT_GEOMETRY, ocr_ran=False)

        nodes = tuple(_node(f"n{i}", "button", f"Btn {i}", (20, 200 + i * 50, 120, 40), idx=i) for i in range(5))
        tree = AXTreeSnapshot(
            mode="subscribed_full",
            generation=1,
            input_generation=0,
            requested_ns=1,
            arrived_ns=1_000_000,
            latency_ms=5.0,
            apps=(AXAppInfo(pid=1, bundle_id="ph.telegra.Telegraph"),),
            root_keys=("1:n0",),
            nodes=nodes,
        )
        wm.ingest_frame(calm_screen, frame_id="f1", ocr_ran=False)
        wm.ingest_ax(tree, mode="live_subscription", rebuild_snapshot=True)
        # Calm screen with full AX coverage needs no OCR.
        self.assertIsNone(wm.needs_lazy_ocr())

        # A notification banner drops into the top strip without input advancing.
        banner_frame = _pixel_frame(banner_img, arrived_ns=2_000_000)
        banner_screen = Screen(banner_frame, (), 0.0, geometry=DEFAULT_GEOMETRY, ocr_ran=False)
        vis = wm.ingest_frame(banner_screen, frame_id="f2", ocr_ran=False)
        self.assertGreaterEqual(vis.top_banner_p90, 24)
        self.assertEqual(wm.needs_lazy_ocr(), "unexpected_banner_pixels")


class AXFirstPrepareMessageAndVerifiedTap(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.taps = []
        self.video = Video(geometry=DEFAULT_GEOMETRY, lazy_ocr=True)
        self.dev = _FakeAlarmDevice()
        self.dev.video = self.video
        self.dev.info = Mock(rsd=Mock())

        async def tap_fast(x, y):
            self.taps.append((x, y))
            return Result(0.0, 1.0, 2.0, 1, 0.0)

        self.dev.tap_fast = tap_fast
        self.sess = Session(self.dev, require_engine_approval=True)
        self.sess.route_memory = Mock()
        self.unlocked = patch("kestrel.session.unlocked", new=AsyncMock(return_value=True))
        self.unlocked.start()
        self.addCleanup(self.unlocked.stop)

    def _chat_tree(self, *, draft="oooooooo nice", include_header=True, secure=False):
        tok = AXTranslationObject(pid=1, object_id=42)
        nodes = []
        if include_header:
            nodes.append(_node("hdr", "button", "Alex\nlast seen recently", (120, 62, 200, 36), idx=0))
        nodes.append(
            _node(
                "composer",
                "text_field",
                None,
                (75, 892, 255, 36),
                value=draft,
                secure=secure,
                translation=tok,
                idx=1,
            )
        )
        nodes.append(_node("send", "button", "Send", (375, 892, 32, 32), idx=2))
        nodes.append(_node("msg1", "text", "hello", (30, 300, 150, 30), idx=3))
        return AXTreeSnapshot(
            mode="subscribed_full",
            generation=1,
            input_generation=self.sess.world.input_generation,
            requested_ns=1,
            arrived_ns=time.monotonic_ns(),
            latency_ms=5.0,
            apps=(AXAppInfo(pid=1, bundle_id="ph.telegra.Telegraph"),),
            root_keys=("1:n0",),
            nodes=tuple(nodes),
        ), nodes[1 if include_header else 0]

    async def test_prepare_message_and_verified_tap_succeed_via_ax_when_ocr_would_misread_zeros(self):
        # Publish calm frame + cursor-blink frame. Vision OCR is patched to blow up if called!
        img1 = _make_chat_image(cursor_on=False)
        img2 = _make_chat_image(cursor_on=True)
        f1 = _pixel_frame(img1, arrived_ns=time.monotonic_ns())
        self.video.publish(f1)
        self.sess.previous = self.video.raw_screen()
        self.sess.token = "frame1"

        tree, field_node = self._chat_tree(draft="oooooooo nice")
        self.sess.live_ax.get_fresh_tree = AsyncMock(return_value=(tree, None))
        self.sess.ax_reader.read_element_state = AsyncMock(return_value=(field_node, None))

        args = {
            "op": "verify_field",
            "frame": "frame1",
            "guard": "Alex",
            "context_box": [0, 50, 440, 136],
            "text": "oooooooo nice",
            "field_box": [72, 888, 330, 932],
            "x": 391,
            "y": 908,
        }

        with patch.object(self.video, "recognize_frame", side_effect=AssertionError("OCR must not run")):
            res = await self.sess.run(args)
            self.assertTrue(res["verified"], res)
            self.assertEqual(res["evidence"], "field_and_control_stable")
            self.assertEqual(res["verify_source"], "ax_state")
            self.assertNotIn("no_readable_text", res["warnings"])

            # Cursor blinks inside the composer before verified_tap arrives.
            f2 = _pixel_frame(img2, arrived_ns=time.monotonic_ns() + 50_000_000)
            self.video.publish(f2)

            async def _raw_after(since_ns=None, timeout=None):
                return Screen(f2, (), 0.0, geometry=DEFAULT_GEOMETRY, ocr_ran=False)

            self.sess._raw_screen = _raw_after
            tap_args = dict(
                args,
                op="tap",
                strict=True,
                frame=res["frame"],
                _reviewed_frame=res["frame"],
                _engine_approved=True,
            )
            tap_res = await self.sess.run(tap_args)
            self.assertTrue(tap_res["executed"], tap_res)
            self.assertEqual(self.taps, [(391, 908)])
            self.assertEqual(tap_res["resolved"]["method"], "scoped_point_ax")

    async def test_ax_mismatch_and_draft_drift_fail_closed(self):
        img = _make_chat_image()
        f1 = _pixel_frame(img, arrived_ns=time.monotonic_ns())
        self.video.publish(f1)
        self.sess.previous = self.video.raw_screen()
        self.sess.token = "frame1"

        tree, field_node = self._chat_tree(draft="wrong draft")
        self.sess.live_ax.get_fresh_tree = AsyncMock(return_value=(tree, None))
        self.sess.ax_reader.read_element_state = AsyncMock(return_value=(field_node, None))

        args = {
            "op": "verify_field",
            "frame": "frame1",
            "guard": "Alex",
            "context_box": [0, 50, 440, 136],
            "text": "oooooooo nice",
            "field_box": [72, 888, 330, 932],
            "x": 391,
            "y": 908,
        }
        res = await self.sess.run(args)
        self.assertFalse(res.get("verified"))
        self.assertEqual(res["error"], "field_unverified")

        # Now verify matching draft, then mutate AX value before verified_tap.
        tree_ok, ok_node = self._chat_tree(draft="oooooooo nice")
        self.sess.live_ax.get_fresh_tree = AsyncMock(return_value=(tree_ok, None))
        self.sess.ax_reader.read_element_state = AsyncMock(return_value=(ok_node, None))
        self.sess.token = "frame2"
        self.sess.previous = self.video.raw_screen()
        res_ok = await self.sess.run(dict(args, frame="frame2"))
        self.assertTrue(res_ok["verified"])

        # Live AX read before Send reveals draft was edited -> must withhold!
        edited_node = replace(ok_node, value="oooooooo nope")
        self.sess.ax_reader.read_element_state = AsyncMock(return_value=(edited_node, None))
        self.sess._raw_screen = AsyncMock(return_value=Screen(f1, (), 0.0, geometry=DEFAULT_GEOMETRY, ocr_ran=False))
        tap_res = await self.sess.run(
            dict(args, op="tap", strict=True, frame=res_ok["frame"], _reviewed_frame=res_ok["frame"], _engine_approved=True)
        )
        self.assertEqual(tap_res["error"], "approval_context_changed")
        self.assertFalse(tap_res["executed"])
        self.assertEqual(self.taps, [])

    async def test_hybrid_ocr_header_plus_ax_draft_still_beats_zeros_ocr_bug(self):
        img = _make_chat_image()
        f1 = _pixel_frame(img, arrived_ns=time.monotonic_ns())
        self.video.publish(f1)
        self.sess.previous = self.video.raw_screen()
        self.sess.token = "frame1"

        # Header missing from AX, composer has exact "oooooooo nice", while OCR misreads composer as zeros.
        tree, field_node = self._chat_tree(draft="oooooooo nice", include_header=False)
        self.sess.live_ax.get_fresh_tree = AsyncMock(return_value=(tree, None))
        self.sess.ax_reader.read_element_state = AsyncMock(return_value=(field_node, None))

        bad_ocr = Screen(
            f1,
            (
                Line("Alex", (150, 72, 230, 92), 0.99),
                Line("00000000 nice", (80, 900, 210, 920), 1.0),
            ),
            50.0,
            geometry=DEFAULT_GEOMETRY,
            ocr_ran=True,
        )
        self.video.recognize_frame = Mock(return_value=bad_ocr)
        args = {
            "op": "verify_field",
            "frame": "frame1",
            "guard": "Alex",
            "context_box": [0, 50, 440, 136],
            "text": "oooooooo nice",
            "field_box": [72, 888, 330, 932],
            "x": 391,
            "y": 908,
        }
        res = await self.sess.run(args)
        self.assertTrue(res["verified"], res)
        self.assertEqual(res["verify_source"], "ax_state")

    async def test_prepare_message_reuses_ax_snapshot_after_think_gap_and_handles_typing_subtitle(self):
        img1 = _make_chat_image()
        # Simulate an animated "typing..." subtitle changing pixels in the lower header band.
        img2 = _make_chat_image()
        draw = ImageDraw.Draw(img2)
        draw.rectangle((160, 96, 260, 114), fill=(90, 90, 95))

        f1 = _pixel_frame(img1, arrived_ns=time.monotonic_ns())
        f2 = _pixel_frame(img2, arrived_ns=time.monotonic_ns() + 10_000_000)
        self.video.publish(f1)
        self.sess.previous = self.video.raw_screen()
        self.sess.token = "frame1"

        hdr_tok = AXTranslationObject(pid=1, object_id=10)
        fld_tok = AXTranslationObject(pid=1, object_id=42)
        hdr_node = _node("hdr", "button", "Alex\nlast seen recently", (120, 62, 200, 36), translation=hdr_tok, idx=0)
        fld_node = _node("composer", "text_field", None, (75, 892, 255, 36), value="you\u2019re on time", translation=fld_tok, idx=1)
        send_node = _node("send", "button", "Send", (375, 892, 32, 32), idx=2)
        # Snapshot is 4.5s old (> previous 2s limit, < 15s quiet window) at same input_generation.
        old_ns = time.monotonic_ns() - int(4_500 * 1e6)
        tree = AXTreeSnapshot(
            mode="subscribed_full",
            generation=1,
            input_generation=self.sess.world.input_generation,
            requested_ns=old_ns,
            arrived_ns=old_ns,
            latency_ms=5.0,
            apps=(AXAppInfo(pid=1, bundle_id="ph.telegra.Telegraph"),),
            root_keys=("1:n0",),
            nodes=(hdr_node, fld_node, send_node),
        )
        self.sess.live_ax.get_fresh_tree = AsyncMock(return_value=(tree, None))
        await self.sess._build_structured_snapshot(self.sess.previous, view="elements")
        self.sess.live_ax.get_fresh_tree.reset_mock()

        self.video.publish(f2)
        self.sess._raw_screen = AsyncMock(return_value=Screen(f2, (), 0.0, geometry=DEFAULT_GEOMETRY, ocr_ran=False))
        # The header is re-read live; a "typing..." subtitle must not matter.
        live = {"header": replace(hdr_node, label="Alex\ntyping...")}

        async def read_state(rsd, node, **kw):
            return (live["header"] if node is hdr_node or node.node_id == "hdr" else fld_node), None

        self.sess.ax_reader.read_element_state = AsyncMock(side_effect=read_state)

        args = {
            "op": "verify_field",
            "frame": "frame1",
            "guard": "Alex",
            "context_box": [0, 50, 440, 136],
            "text": "you're on time",
            "field_box": [72, 888, 330, 932],
            "x": 391,
            "y": 908,
        }
        with patch.object(self.video, "recognize_frame", side_effect=AssertionError("OCR must not run")):
            res = await self.sess.run(args)
        self.assertTrue(res["verified"], res)
        self.assertEqual(res["verify_source"], "ax_state")
        # Reused cached AX snapshot without polling a full tree!
        self.sess.live_ax.get_fresh_tree.assert_not_awaited()
        self.assertEqual(self.sess.ax_reader.read_element_state.await_count, 2)

        # If header actually switched to a different recipient, must still fail closed.
        live["header"] = replace(hdr_node, label="Jordan\ntyping...")
        self.sess.token = "frame2"
        self.sess.previous = Screen(f1, (), 0.0, geometry=DEFAULT_GEOMETRY, ocr_ran=False)
        res_bad = await self.sess.run(dict(args, frame="frame2"))
        self.assertEqual(res_bad.get("error"), "context_unverified")


class FastAXOptimizations(unittest.IsolatedAsyncioTestCase):
    async def test_smart_punctuation_verifies_in_one_rtt_without_ocr(self):
        video = Video(geometry=DEFAULT_GEOMETRY, lazy_ocr=True)
        img = _make_chat_image()
        f1 = _pixel_frame(img, arrived_ns=time.monotonic_ns())
        video.publish(f1)

        dev = _FakeAlarmDevice()
        dev.video = video
        dev.info = Mock(rsd=Mock())
        dev.focus_and_type_fast = AsyncMock(return_value=Result(0.0, 1.0, 2.0, 1, 0.0))
        sess = Session(dev)
        sess.route_memory = Mock()

        tok = AXTranslationObject(pid=1, object_id=78)
        before_field = _node("f1", "text_field", "Message", (75, 892, 255, 36), value=None, translation=tok)
        # iOS Smart Punctuation converts ASCII apostrophe to curly right single quote.
        after_field = replace(before_field, value="you\u2019re on time")
        tree = AXTreeSnapshot(
            mode="subscribed_full",
            generation=1,
            input_generation=0,
            requested_ns=1,
            arrived_ns=time.monotonic_ns(),
            latency_ms=5.0,
            apps=(AXAppInfo(pid=1, bundle_id="ph.telegra.Telegraph"),),
            root_keys=("1:n0",),
            nodes=(before_field,),
        )
        sess.live_ax.get_fresh_tree = AsyncMock(return_value=(tree, None))
        sess.ax_reader.read_element_state = AsyncMock(return_value=(after_field, None))
        sess._raw_screen = AsyncMock(return_value=Screen(f1, (), 0.0, geometry=DEFAULT_GEOMETRY, ocr_ran=False))

        with patch("kestrel.session.unlocked", new=AsyncMock(return_value=True)), \
             patch.object(video, "recognize_frame", side_effect=AssertionError("OCR must not run")):
            res = await sess.run({"op": "type", "label": "Message", "text": "you're on time"})

        self.assertEqual(res.get("routed"), "ax")
        self.assertTrue(res["verified"])
        self.assertEqual(res["verification"]["source"], "ax_state")
        self.assertEqual(sess.live_ax.get_fresh_tree.await_count, 1)
        sess.ax_reader.read_element_state.assert_awaited_once()
    async def test_single_rtt_post_type_verification_skips_full_tree_poll_and_ocr(self):
        video = Video(geometry=DEFAULT_GEOMETRY, lazy_ocr=True)
        img = _make_chat_image()
        f1 = _pixel_frame(img, arrived_ns=time.monotonic_ns())
        video.publish(f1)

        dev = _FakeAlarmDevice()
        dev.video = video
        dev.info = Mock(rsd=Mock())
        typed = []

        async def focus_and_type_fast(x, y, text, **kw):
            typed.append(text)
            return Result(0.0, 1.0, 2.0, 1, 0.0)

        dev.focus_and_type_fast = focus_and_type_fast
        sess = Session(dev)
        sess.route_memory = Mock()

        tok = AXTranslationObject(pid=1, object_id=77)
        before_field = _node("f1", "text_field", "Message", (75, 892, 255, 36), value=None, translation=tok)
        after_field = replace(before_field, value="see you at noon?")
        tree = AXTreeSnapshot(
            mode="subscribed_full",
            generation=1,
            input_generation=0,
            requested_ns=1,
            arrived_ns=time.monotonic_ns(),
            latency_ms=5.0,
            apps=(AXAppInfo(pid=1, bundle_id="ph.telegra.Telegraph"),),
            root_keys=("1:n0",),
            nodes=(before_field,),
        )
        sess.live_ax.get_fresh_tree = AsyncMock(return_value=(tree, None))
        sess.ax_reader.revalidate = AsyncMock(return_value=(True, "ok", before_field))
        sess.ax_reader.read_element_state = AsyncMock(return_value=(after_field, None))
        sess._raw_screen = AsyncMock(return_value=Screen(f1, (), 0.0, geometry=DEFAULT_GEOMETRY, ocr_ran=False))

        with patch("kestrel.session.unlocked", new=AsyncMock(return_value=True)), \
             patch.object(video, "recognize_frame", side_effect=AssertionError("OCR must not run")):
            res = await sess.run({"op": "type", "label": "Message", "text": "see you at noon?"})

        self.assertEqual(res.get("routed"), "ax")
        self.assertTrue(res["verified"])
        self.assertEqual(res["verification"]["source"], "ax_state")
        self.assertEqual(typed, ["see you at noon?"])
        # Only 1 tree fetch (initial route), 0 redundant pre-action revalidation, 1 single-RTT state read!
        self.assertEqual(sess.live_ax.get_fresh_tree.await_count, 1)
        sess.ax_reader.revalidate.assert_not_awaited()
        sess.ax_reader.read_element_state.assert_awaited_once()

    async def test_revalidate_element_skips_third_rtt_when_hit_key_matches(self):
        tok = AXTranslationObject(pid=1, object_id=9)
        node = _node("btn", "button", "Send", (375, 892, 32, 32), translation=tok)
        client = RemoteAXClient(Mock())
        attrs = {
            ATTR_LABEL: "Send",
            ATTR_ENABLED: True,
            ATTR_VISIBLE: True,
            ATTR_FRAME: AXRect(375, 892, 32, 32),
            ATTR_VALUE: None,
            ATTR_ELEMENT_TOKEN: b"btn",
        }
        client.query_attributes = AsyncMock(return_value=attrs)
        client.raw_hit_test = AsyncMock(return_value=tok)

        ok, reason, fresh = await client.revalidate_element(node, geometry=DEFAULT_GEOMETRY)
        self.assertTrue(ok)
        self.assertEqual(reason, "ok")
        self.assertIsNotNone(fresh)
        # Only 1 query_attributes + 1 raw_hit_test (2 RTTs instead of 3).
        self.assertEqual(client.query_attributes.await_count, 1)
        self.assertEqual(client.raw_hit_test.await_count, 1)

    async def test_live_ax_quiet_reuse_adaptive_dump_and_stale_fallback(self):
        wm = WorldModel(DEFAULT_GEOMETRY)
        img = _make_chat_image()
        frame = _pixel_frame(img, arrived_ns=time.monotonic_ns())
        wm.ingest_frame(Screen(frame, (), 0.0, geometry=DEFAULT_GEOMETRY, ocr_ran=False), ocr_ran=False)

        nodes = (_node("n1", "button", "Chat", (20, 200, 120, 40)),)
        # Tree is 7s old (> 5s stale_subscription_ms, < 15s quiet_subscription_ms) on a calm screen.
        old_ns = time.monotonic_ns() - int(7_000 * 1e6)
        tree = AXTreeSnapshot(
            mode="subscribed_full",
            generation=1,
            input_generation=0,
            requested_ns=old_ns,
            arrived_ns=old_ns,
            latency_ms=5.0,
            apps=(AXAppInfo(pid=1, bundle_id="ph.telegra.Telegraph"),),
            root_keys=("1:n0",),
            nodes=nodes,
        )
        wm.ingest_ax(tree, mode="live_subscription", rebuild_snapshot=True)

        reader = Mock(read_timeout_s=3.5)
        reader.read_snapshot = AsyncMock(return_value=(None, "timed_out"))
        reader.retire = AsyncMock()
        mgr = LiveAXManager(reader)
        mgr._sub_client = Mock(subscription_active=True, notification_count=1)
        mgr._world = wm
        mgr._tree_ready.set()

        # Quiet screen serves directly from subscription with zero polls!
        got, err = await mgr.get_fresh_tree(Mock(), wm)
        self.assertIs(got, tree)
        self.assertIsNone(err)
        self.assertEqual(mgr.last_decision, "subscription")
        reader.read_snapshot.assert_not_awaited()

        # Even if older than quiet window and poll times out, fall back to valid subscribed tree instead of ax_unavailable.
        ancient_ns = time.monotonic_ns() - int(25_000 * 1e6)
        ancient_tree = replace(tree, arrived_ns=ancient_ns)
        wm.ingest_ax(ancient_tree, mode="live_subscription", rebuild_snapshot=True)
        got2, err2 = await mgr.get_fresh_tree(Mock(), wm, mode="snapshot")
        self.assertIs(got2, ancient_tree)
        self.assertIsNone(err2)
        self.assertEqual(mgr.last_decision, "subscription_stale_fallback")

        # Adaptive dump preference: after explicit snapshot timed_out, next snapshot call jumps straight to dump.
        self.assertIn("ph.telegra.Telegraph", mgr._prefer_dump_bundles)
        reader.read_snapshot.reset_mock()
        reader.read_snapshot.return_value = (tree, None)
        mgr._sub_client = Mock(subscription_active=False, notification_count=0)
        got3, err3 = await mgr.get_fresh_tree(Mock(), wm, mode="snapshot")
        self.assertIs(got3, tree)
        self.assertIsNone(err3)
        self.assertEqual(reader.read_snapshot.await_count, 1)
        self.assertEqual(reader.read_snapshot.await_args.kwargs["mode"], "dump")

    async def test_still_screen_with_another_page_is_read_again(self):
        """iPad App Store: a page opened after its tree was pushed, then nothing moved for 13 s."""
        wm = WorldModel(DEFAULT_GEOMETRY)
        before = _pixel_frame(_make_chat_image(), arrived_ns=time.monotonic_ns())
        w, h = DEFAULT_GEOMETRY.size
        page = _make_chat_image()
        page.paste((30, 60, 160), (0, h // 3, w, h))
        after = _pixel_frame(page, arrived_ns=time.monotonic_ns())
        old_ns = time.monotonic_ns() - int(13_600 * 1e6)
        tree = AXTreeSnapshot(
            mode="subscribed_full", generation=1, input_generation=0, requested_ns=old_ns, arrived_ns=old_ns,
            latency_ms=5.0, apps=(AXAppInfo(pid=1, bundle_id="com.apple.AppStore"),), root_keys=("1:n0",),
            nodes=(_node("n1", "button", "Search", (20, 200, 120, 40)),),
        )
        reader = Mock(read_timeout_s=3.5)
        fresh = replace(tree, arrived_ns=time.monotonic_ns())
        reader.read_snapshot = AsyncMock(return_value=(fresh, None))
        mgr = LiveAXManager(reader)
        mgr._sub_client = Mock(subscription_active=True, notification_count=1)
        mgr._world = wm
        mgr._tree_ready.set()
        showing = [before]
        mgr.picture = lambda: showing[0]
        mgr._remember_picture(tree)
        wm.ingest_ax(tree, mode="live_subscription", rebuild_snapshot=True)
        wm.ingest_frame(Screen(after, (), 0.0, geometry=DEFAULT_GEOMETRY, ocr_ran=False), ocr_ran=False)

        # The same picture still costs nothing.
        self.assertIsNone(mgr._cache_refusal(wm))
        showing[0] = after
        self.assertEqual(mgr._cache_refusal(wm), "picture_changed_since_tree")
        got, err = await mgr.get_fresh_tree(Mock(), wm)
        self.assertIs(got, fresh)
        self.assertIsNone(err)
        # The poll is remembered with its own picture.
        self.assertFalse(mgr.picture_moved_on(wm))
        mgr.distrust(wm)
        self.assertTrue(mgr.disproved(fresh.arrived_ns))

    async def test_long_ascii_never_triggers_clipboard_paste(self):
        from kestrel.execution import plan_text_entry
        from kestrel.keyboard_hid import prefer_paste
        from kestrel.mcp_server import MCPServer

        msg = "you're neglecting me by not coming to see me"
        self.assertFalse(prefer_paste(msg))
        self.assertFalse(plan_text_entry(text=msg, clipboard_authorized=False).use_paste)

        worker = Mock()
        worker.request.return_value = {"frame": "f", "executed": True}
        confirm = Mock(return_value=True)
        server = MCPServer(worker, confirm=confirm)
        server.interrupts.create_marker("1")
        self.addCleanup(server.interrupts.finish_marker, "1")
        server.handle_call({"_batch_id": 1, "arguments": {"op": "type", "label": "Message", "text": msg}})
        confirm.assert_not_called()
        self.assertFalse(worker.request.call_args.args[0].get("clipboard", False))

    async def test_ax_reader_opens_a_new_connection_for_each_dump_and_closes_cleanly(self):
        from kestrel.execution import IsolatedAXReader

        reader = IsolatedAXReader()
        fake_client = Mock(connected=True)
        fake_client.connect = AsyncMock(return_value=26)
        tree = AXTreeSnapshot(
            mode="subscribed_initial",
            generation=1,
            input_generation=0,
            requested_ns=1,
            arrived_ns=time.monotonic_ns(),
            latency_ms=10.0,
            apps=(AXAppInfo(pid=1, bundle_id=None),),
            root_keys=("1:n0",),
            nodes=(_node("n1", "button", "Chat", (20, 200, 120, 40)),),
        )
        fake_client.capture_subscribed_dump = AsyncMock(return_value=tree)
        fake_client.close = AsyncMock()

        with patch("kestrel.execution.RemoteAXClient", return_value=fake_client):
            t1, e1 = await reader.read_snapshot(Mock(), mode="dump")
            t2, e2 = await reader.read_snapshot(Mock(), mode="dump")
            t3, e3 = await reader.read_snapshot(Mock(), mode="dump")
        self.assertIs(t1, tree)
        self.assertIs(t2, tree)
        self.assertIs(t3, tree)
        self.assertIsNone(e1)
        self.assertIsNone(e2)
        self.assertIsNone(e3)
        # iOS ignores a repeat request on one connection, so every dump reconnects.
        self.assertEqual(fake_client.connect.await_count, 3)
        self.assertEqual(fake_client.close.await_count, 2)

        # Verify RemoteAXClient.close(fast=True) still invokes clientNeedsAccessibility: False.
        raw_client = RemoteAXClient(Mock())
        raw_client._subscribed = True
        ctrl_chan = Mock(invoke=AsyncMock())
        raw_client._dtx = Mock(_ctrl_channel=ctrl_chan, aclose=AsyncMock())
        raw_client._conn = Mock(close=AsyncMock())
        await raw_client.close(fast=True)
        ctrl_chan.invoke.assert_awaited_once_with("clientNeedsAccessibility:", False)
        self.assertEqual(raw_client.cleanup["subscriptionStop"], "acknowledged")

    async def test_live_video_laggy_preview_does_not_double_type(self):
        video = Video(geometry=DEFAULT_GEOMETRY, lazy_ocr=True)
        img = _make_chat_image()
        f1 = _pixel_frame(img, arrived_ns=time.monotonic_ns())
        video.publish(f1)
        empty = Screen(f1, (Line("Message", (84, 896, 200, 926), 0.99),), 10.0, geometry=DEFAULT_GEOMETRY, ocr_ran=True)
        typed_text = "you're on time today"
        landed = Screen(
            _pixel_frame(img, arrived_ns=f1.arrived_ns + 500_000_000),
            (Line(typed_text, (84, 896, 260, 926), 0.99),),
            10.0,
            geometry=DEFAULT_GEOMETRY,
            ocr_ran=True,
        )

        b = AsyncMock()
        b.keyboard = 17
        b.video = video
        b.info = Mock(rsd=None)
        calls = []

        async def focus(at, text, *, ready, focus_delay=0.02, guard_timeout=None, paste=False):
            at(empty)
            calls.append(text)
            # Simulate laggy Mirror frame right after HID completes.
            b.last = empty
            return Result(1, 2, 3, 1)

        b.focus_and_type = AsyncMock(side_effect=focus)
        sess = Session(b)
        sess.previous = empty
        sess._next_screen = AsyncMock(return_value=landed)
        with patch("kestrel.session.unlocked", new=AsyncMock()), \
             patch("kestrel.session.preview", new=AsyncMock(side_effect=lambda *_a, **_k: b.last)), \
             patch("kestrel.session.asyncio.sleep", new=AsyncMock()):
            res = await sess.run({"op": "type", "label": "Message", "text": typed_text})
        self.assertEqual(calls, [typed_text])
        self.assertTrue(res["verified"])
        self.assertNotIn("refocused", res)


if __name__ == "__main__":
    unittest.main()
