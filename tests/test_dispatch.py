import json
import unittest
from unittest.mock import AsyncMock, Mock, patch
from PIL import Image

from kestrel.bridge import GuardMiss
from kestrel.session import Session, guard_for, preview, target_line
from kestrel.screen import Screen, Line
from kestrel.targeting import parse_target

try:
    import kestrel.mcp_server as mcp
except ModuleNotFoundError as exc:
    if exc.name != "iphone_use":
        raise
    mcp = None


def sample(ns=0, shade=0):
    frame = Mock(arrived_ns=ns, jpeg=b"img", thumb=Image.new("L", (110, 239), shade))
    return Screen(frame, (Line("Search", (10, 10, 70, 40)),))


class USB(unittest.IsolatedAsyncioTestCase):
    def test_target_and_context_guard(self):
        check = guard_for(sample(), dict(x=40, y=30, guard="Search"))
        self.assertTrue(check(sample()))
        self.assertFalse(check(Screen(sample().frame, ())))
        other = sample()
        other.frame.thumb.paste(255, (0, 0, 18, 12))
        self.assertFalse(check(other))

    async def test_motion_waits_for_quiet_frames(self):
        video = Mock()
        video.screen.side_effect = [
            sample(50_000_000, 80),
            sample(100_000_000, 80),
            sample(140_000_000, 80),
        ]
        self.assertEqual((await preview(video, sample())).arrived_ns, 140_000_000)

    async def test_autocomplete_refresh_resets_quiet_period(self):
        video = Mock()
        video.screen.side_effect = [
            sample(100_000_000),
            sample(150_000_000, 80),
            sample(260_000_000, 80),
            sample(400_000_000, 80),
        ]
        result = await preview(video, sample(), typing=True)
        self.assertEqual(result.arrived_ns, 400_000_000)

    async def test_previous_token_never_replays(self):
        device = AsyncMock()
        session = Session(device)
        session.token = "new"
        with patch("kestrel.session.unlocked", new=AsyncMock()):
            device.video = Mock()
            device.video.screen.return_value = sample()
            data = await session.run(dict(op="tap", frame="old"))
            self.assertFalse(data["executed"])
            self.assertTrue(data["recoverable"])
            self.assertNotEqual(data["frame"], "new")
        device.tap.assert_not_called()

    def test_moving_background_preserves_target_only(self):
        a = dict(op="tap", x=40, y=30, guard="Search")
        changed = sample(shade=170)
        changed.frame.thumb.paste(0, (0, 0, 30, 25))
        self.assertTrue(guard_for(sample(), a)(changed))
        self.assertFalse(guard_for(sample(), dict(a, strict=True))(changed))
        self.assertFalse(guard_for(sample(), dict(a, op="type"))(changed))

    def test_moving_media_requires_distinct_overlay(self):
        a = dict(op="tap", x=400, y=305, guard="Search", navigation="Next")

        def feed(val):
            s = sample(shade=val)
            return Screen(s.frame, s.lines + (Line("Next", (10, 5, 70, 12)),))

        self.assertTrue(guard_for(feed(0), a)(feed(200)))
        self.assertFalse(guard_for(feed(0), a)(sample(shade=200)))
        self.assertFalse(guard_for(feed(0), dict(a, navigation="Search"))(feed(200)))

    def test_magnifier_does_not_allow_ambiguous_field(self):
        field = dict(op="type", label="Search")
        s = sample()
        line = Line("Q Search", (40, 80, 100, 100))
        self.assertEqual(target_line(Screen(s.frame, (line,)), field), line)
        self.assertIsNone(target_line(Screen(s.frame, s.lines + (line,)), field))

    async def test_batch_stops_at_missing_target(self):
        b = AsyncMock()
        b.video = Mock()
        b.video.screen.return_value = sample()
        b.last = sample()
        b.launch = AsyncMock(return_value=None)
        b.tap_on = AsyncMock(side_effect=GuardMiss("Unexpected screen"))
        session = Session(b)
        with patch("kestrel.session.unlocked", new=AsyncMock()):
            data = await session.batch(
                {"steps": [{"op": "launch", "bundle": "clock"}, {"op": "tap", "label": "Missing"}]}
            )
        self.assertEqual(data["stopped_at"], 2)
        self.assertEqual(len(data["previews"]), 1)
        self.assertTrue(data["recoverable"])
        b.launch.assert_awaited_once()
        b.tap_on.assert_awaited_once()

    async def test_layout_change_does_not_send(self):
        b = AsyncMock()
        b.keyboard = None
        b.video = Mock()
        b.video.screen.return_value = sample(shade=100)
        session = Session(b)
        session.token, session.previous = "123", sample()
        with patch("kestrel.session.unlocked", new=AsyncMock()), patch(
            "kestrel.session.preview", new=AsyncMock(return_value=sample(shade=100))
        ):
            data = await session.run(
                dict(op="type", frame="123", text="hello", x=40, y=30, guard="Search")
            )
        self.assertEqual(data["error"], "keyboard_layout_changed")
        b.prepare_keyboard.assert_awaited_once()
        b.type_text.assert_not_called()

    async def test_dynamic_plan_progress_and_observe(self):
        b = Mock()
        session = Session(b)
        session.previous = sample()

        async def run(a):
            return dict(jpeg="a", executed=a["op"] != "observe", verified=True)

        session.run = AsyncMock(side_effect=run)
        steps = (
            [{"op": "launch"}]
            + [{"op": "tap", "label": "Search", "guard": "Search"}] * 5
            + [{"op": "observe", "expect": "Search"}]
        )
        data = await session.batch(dict(steps=steps))
        self.assertEqual(data["completed_steps"], 7)
        self.assertEqual(len(data["previews"]), 6)
        self.assertIsNone(b.before_input)

    async def test_expiry_blocks_successor(self):
        b = Mock()
        session = Session(b)
        session.withheld = AsyncMock(return_value={"error": "budget_exhausted", "jpeg": "b"})
        session.run = AsyncMock(return_value=dict(executed=True, verified=True, jpeg="a"))
        with patch("kestrel.session.time") as clock:
            clock.monotonic.side_effect = [0, 0, 0.1, 0.2, 0.2, 0.2]
            result = await session.batch(
                dict(steps=[{"op": "launch"}, {"op": "observe"}], budget_ms=100)
            )
        self.assertEqual(result["stopped_at"], 2)
        self.assertEqual(result["completed_steps"], 1)
        session.run.assert_awaited_once()

    async def test_stop_before_hid_preserves_session(self):
        from kestrel.bridge import Bridge, GuardMiss

        b = Bridge(AsyncMock(), AsyncMock(), AsyncMock(), 257, Mock(count=0))
        b._display = AsyncMock()
        b.before_input = lambda: "interrupted"
        with self.assertRaises(GuardMiss):
            await b.launch("clock", bool)
        b.apps.launch_application.assert_not_awaited()
        self.assertFalse(b.stopped)

    async def test_block_consequential_coordinate(self):
        b = Mock()
        session = Session(b)
        session.previous = Screen(sample().frame, (Line("Send", (20, 10, 70, 40)),))
        session.withheld = AsyncMock(
            return_value={"error": "separate_authorization_required", "jpeg": "a"}
        )
        session.run = AsyncMock()
        await session.batch(dict(steps=[dict(op="tap", x=30, y=22), dict(op="observe")]))
        session.run.assert_not_called()
        session.withheld.assert_awaited_once()

    async def test_swipe_tolerates_loading_feed_pixels(self):
        changed = sample(shade=200)
        self.assertTrue(guard_for(sample(shade=0), dict(op="swipe", direction="up", guard="Search"))(changed))
        self.assertFalse(guard_for(sample(shade=0), dict(op="swipe", x=220, y=700, to_x=220, to_y=260, guard="Search", strict=True))(changed))

    async def test_scroll_until_stops_immediately_when_visible_or_on_end_of_list(self):
        b = AsyncMock()
        b.video = Mock()
        target_screen = Screen(sample().frame, (Line("Read more", (20, 400, 100, 420)),))
        b.video.screen.return_value = target_screen
        session = Session(b)
        with patch("kestrel.session.unlocked", new=AsyncMock()):
            res = await session.run(dict(op="swipe", direction="up", until="Read more"))
        self.assertTrue(res["verified"])
        self.assertEqual(res["swipes"], 0)
        self.assertEqual(res["found_at"], [60, 410])
        b.swipe.assert_not_awaited()

        static = sample(ns=10, shade=40)
        b2 = AsyncMock()
        b2.video = Mock()
        b2.video.screen.return_value = static
        b2.last = static
        b2.swipe = AsyncMock(return_value=None)
        session2 = Session(b2)
        with patch("kestrel.session.unlocked", new=AsyncMock()), patch(
            "kestrel.session.preview", new=AsyncMock(return_value=static)
        ):
            res2 = await session2.run(dict(op="swipe", direction="up", until="Missing", max_swipes=5))
        self.assertEqual(res2["error"], "expectation_missed")
        self.assertTrue(res2["no_progress"])
        self.assertEqual(res2["swipes"], 1)
        b2.swipe.assert_awaited_once()

    async def test_live_tap_relocates_moved_label_and_blocks_consequential_in_batch(self):
        from kestrel.bridge import Result

        moved = Screen(sample().frame, (Line("Read more", (20, 387, 88, 407)),))
        b = AsyncMock()
        b.video = Mock()
        b.video.screen.return_value = moved
        b.last = moved
        tapped = []

        async def fake_tap_on(at, *, ready, guard_timeout=None):
            pt = at(moved)
            self.assertIsNotNone(pt)
            tapped.append(pt)
            return Result(1, 2, 3, 1)

        b.tap_on = AsyncMock(side_effect=fake_tap_on)
        session = Session(b)
        with patch("kestrel.session.unlocked", new=AsyncMock()), patch(
            "kestrel.session.preview", new=AsyncMock(return_value=moved)
        ):
            res = await session.run(dict(op="tap", label="Read more"))
        self.assertEqual(tapped, [(54, 397)])
        self.assertEqual(res["resolved"]["point"], [54, 397])
        self.assertTrue(res["executed"])

        buy_screen = Screen(sample().frame, (Line("Buy now", (100, 500, 200, 540)), Line("Item", (100, 440, 180, 460))))
        b2 = AsyncMock()
        b2.video = Mock()
        b2.video.screen.return_value = buy_screen

        async def run_locator(at, *, ready, guard_timeout=None):
            at(buy_screen)

        b2.tap_on = AsyncMock(side_effect=run_locator)
        session2 = Session(b2)
        with patch("kestrel.session.unlocked", new=AsyncMock()):
            res2 = await session2.batch(
                dict(steps=[dict(op="tap", near="Item", offset_y=70), dict(op="observe")])
            )
        self.assertEqual(res2["error"], "separate_authorization_required")
        self.assertEqual(res2["stopped_at"], 1)

    async def test_auto_focus_type_uses_focus_and_type_in_one_step(self):
        from kestrel.bridge import Result

        before = Screen(sample().frame, (Line("Q Search", (40, 120, 140, 144)),))
        after = Screen(sample().frame, (Line("dyson airwrap", (40, 75, 200, 99)),))
        b = AsyncMock()
        b.keyboard = 17
        b.video = Mock()
        b.video.screen.return_value = before
        b.last = after
        focused_pts = []

        async def fake_focus_and_type(at, text, *, ready, focus_delay=0.02, guard_timeout=None, paste=False):
            pt = at(before)
            self.assertEqual(text, "dyson airwrap")
            focused_pts.append(pt)
            self.assertTrue(ready(after))
            return Result(1, 2, 3, 1)

        b.focus_and_type = AsyncMock(side_effect=fake_focus_and_type)
        session = Session(b)
        session.previous = before
        with patch("kestrel.session.unlocked", new=AsyncMock()), patch(
            "kestrel.session.preview", new=AsyncMock(return_value=after)
        ):
            res = await session.run(dict(op="type", label="Search", text="dyson airwrap"))
        self.assertEqual(focused_pts, [(90, 132)])
        self.assertTrue(res["executed"])
        self.assertTrue(res["verified"])
        self.assertNotIn("error", res)

    async def test_launch_by_app_name_resolves_and_caches(self):
        from kestrel.bridge import Result

        b = AsyncMock()
        b.apps.list_apps = AsyncMock(
            return_value=[
                {"name": "Clock", "bundleIdentifier": "com.apple.mobiletimer"},
                {"name": "ShopApp", "bundleIdentifier": "com.example.shop"},
                {"name": "ShopApp Pro", "bundleIdentifier": "com.example.shop.pro"},
            ]
        )
        b.video = Mock()
        b.last = sample()
        b.launch = AsyncMock(return_value=Result(1, 2, 3, 1))
        session = Session(b)
        with patch("kestrel.session.unlocked", new=AsyncMock()), patch(
            "kestrel.session.preview", new=AsyncMock(return_value=sample())
        ):
            res = await session.run(dict(op="launch", app="ShopApp"))
            self.assertNotIn("error", res)
            b.launch.assert_awaited_once()
            self.assertEqual(b.launch.await_args.args[0], "com.example.shop")

            amb = await session.run(dict(op="launch", app="Shop"))
            self.assertEqual(amb["error"], "ambiguous_app")
            self.assertEqual(len(amb["candidates"]), 2)

            miss = await session.run(dict(op="launch", app="NoSuchApp"))
            self.assertEqual(miss["error"], "app_not_found")
        b.apps.list_apps.assert_awaited_once()

    def test_animating_target_waits_for_80ms_settle_before_tap(self):
        from kestrel.video import Frame

        s = Session(Mock())
        locate, state = s._make_locator(
            parse_target(dict(op="tap", label="Search")), previous=None
        )
        self.assertIsNone(locate(Screen(Frame(0, b"a"), (Line("Q Search", (40, 926, 120, 944)),))))
        self.assertIsNone(locate(Screen(Frame(20_000_000, b"a"), (Line("Q Search", (40, 923, 120, 941)),))))
        self.assertIsNone(locate(Screen(Frame(40_000_000, b"a"), (Line("Q Search", (40, 902, 120, 920)),))))
        self.assertIsNone(locate(Screen(Frame(80_000_000, b"a"), (Line("Q Search", (40, 902, 120, 920)),))))
        self.assertEqual(
            locate(Screen(Frame(125_000_000, b"a"), (Line("Q Search", (40, 902, 120, 920)),))),
            (80, 911),
        )
        self.assertEqual(state["match"].point, (80, 911))


@unittest.skipUnless(mcp, "Local plugin not installed")
class Tools(unittest.TestCase):
    def test_batch_validates_all_steps_before_run(self):
        first = dict(op="tap", guard="World", x=397, y=85, expect="City")
        field = dict(op="tap", label="Q Search", guard="City", expect="Search")
        typing = dict(op="type", label="Search", guard="City", text="Oslo")
        scroll = dict(op="swipe", direction="up", until="Norway", max_swipes=4)
        mcp.validate(dict(op="batch", frame="new", steps=[first, field, typing, scroll]))
        mcp.validate(
            dict(
                op="batch",
                steps=[
                    dict(op="launch", bundle="com.apple.mobiletimer"),
                    dict(op="type", label="Search", text="Oslo"),
                    dict(op="swipe", direction="up", until="Norway"),
                    dict(op="tap", label="Norway"),
                ],
            )
        )
        for bad in [
            dict(op="tap", x=100, y=100),
            dict(typing, text="a\n"),
            dict(field, guard=" "),
            dict(field, label=""),
            dict(op="swipe", direction="up", max_swipes=3),
        ]:
            with self.assertRaises(ValueError):
                mcp.validate(dict(op="batch", frame="new", steps=[first, bad]))

    def test_dynamic_validation_and_review(self):
        self.assertNotIn("maxItems", mcp.SCHEMA["properties"]["steps"])
        launch = dict(op="launch", bundle="clock", expect="City")
        focus = dict(op="tap", label="Search", guard="City", expect="Search")
        typing = dict(op="type", guard="City", label="Search", text="Oslo")
        wait = dict(op="observe", expect="Norway")
        req = dict(op="batch", steps=[launch, focus, typing, wait, dict(focus, label="Back")])
        mcp.validate(req)
        mcp.validate(dict(op="tap", label="Read more"))
        mcp.validate(dict(op="tap", near="S$200", offset_y=-60))
        mcp.validate(dict(op="swipe", direction="up"))
        mcp.validate(dict(op="type", label="Search", text="dyson"))
        for bad in (
            dict(req, budget_ms=0),
            dict(req, budget_ms=26000),
            dict(req, steps=[launch, dict(focus, label="Send")]),
            dict(req, steps=[launch, dict(wait, x=12)]),
            dict(op="tap", x=100, y=200),
            dict(op="tap", label="Buy", strict=True),
        ):
            with self.assertRaises(ValueError):
                mcp.validate(bad)

    def test_interrupt_before_serial_queue(self):
        server = mcp.MCPServer(Mock())

        def call(i, op):
            return json.dumps(
                dict(method="tools/call", id=i, params=dict(name=mcp.TOOL_NAME, arguments=dict(op=op)))
            )

        lines = server._listen_lines(
            [
                call(1, "batch"),
                call(2, "batch"),
                json.dumps(dict(method="notifications/cancelled", params=dict(requestId=1))),
                call(3, "stop"),
            ]
        )
        next(lines)
        next(lines)
        self.assertTrue(server.interrupts.get_marker("1").exists())
        next(lines)
        self.assertFalse(server.interrupts.get_marker("1").exists())
        self.assertTrue(server.interrupts.get_marker("2").exists())
        next(lines)
        self.assertFalse(server.interrupts.get_marker("2").exists())
        lines.close()

    def test_stale_adapter_rejects_input(self):
        with patch("kestrel.worker.build_id", return_value="other"):
            self.assertTrue(mcp.Worker().request({"op": "observe"})["refresh_required"])

    def test_protocol(self):
        worker = Mock()
        server = mcp.MCPServer(worker, enforce_approvals=False)
        self.assertEqual(server.tools_list()[0]["name"], mcp.TOOL_NAME)

        def call(**args):
            return server.handle_call({"name": mcp.TOOL_NAME, "arguments": args})

        self.assertFalse(call(op="help")["isError"])
        self.assertTrue(call(op="tap", x=14, y=120)["isError"])
        self.assertTrue(call(op="type", x=44, y=9, guard="A", frame="x", text="x\n")["isError"])
        worker.request.assert_not_called()
        worker.request.return_value = {"jpeg": "YWJj"}
        self.assertEqual(call(op="observe")["content"][1]["type"], "image")
        worker.request.return_value = {
            "error": "guard_changed",
            "recoverable": True,
            "previews": ["a"],
            "jpeg": "b",
        }
        result = call(op="observe")
        self.assertTrue(result["isError"])
        self.assertEqual([item["data"] for item in result["content"][1:]], ["a", "b"])
        worker.close.assert_not_called()
        worker.request.return_value = {"jpeg": "YWJj"}
        closed = call(op="observe", close=True, capture="still")
        worker.request.assert_called_with({"op": "observe", "capture": "still"})
        self.assertFalse(closed["isError"])
        self.assertTrue(json.loads(closed["content"][0]["text"])["closed"])
        worker.close.assert_called_once()
        worker.close.reset_mock()
        call(op="close")
        worker.close.assert_called_once()
        unknown = server.handle_rpc({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "unknown_tool"}})
        self.assertIn("error", unknown)

    def test_orphan_action_cannot_start_usb(self):
        self.assertIn("error", mcp.Worker().request({"op": "tap", "frame": "old"}))
