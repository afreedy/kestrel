"""2.8 regressions. No USB access."""

import unittest
import asyncio
import io
from unittest.mock import Mock, AsyncMock, patch
from PIL import Image
import kestrel.actions as actions
import kestrel.mcp_server as mcp
from kestrel.bridge import Result, GuardMiss, point
from kestrel.session import Session, guard_for
from kestrel.screen import Screen, Line
from kestrel.targeting import resolve_target, Target, Miss
from tests.test_dispatch import sample
from kestrel.video import Frame
import kestrel.workflow as workflow
from kestrel.still import Stills


def page(*texts):
    return Screen(
        sample().frame,
        tuple(Line(text, (25, 70 + 100 * i, 250, 96 + 100 * i)) for i, text in enumerate(texts)),
    )


class Check(unittest.TestCase):
    def test_relations(self):
        for target in (Target(label="Details", near="Seller A"), Target(label="Details", index=2)):
            self.assertIsInstance(resolve_target(target, page("Seller B", "Details")), Miss)

    def test_strict_edit(self):
        check = guard_for(
            page("Name", "Meet at six"), dict(op="tap", x=300, y=207, guard="Name", strict=True)
        )
        self.assertFalse(check(page("Name", "Meet at ten")))
        self.assertTrue(check(page("Name", "Meet at six")))

    def test_multiple(self):
        args = dict(expect="Playing", require=["Jazz"], absent="Offline", changed=True)
        before = page("Paused")
        for s in [page("Not playing", "Jazz"), page("Playing"), page("Playing", "Jazz", "Offline")]:
            self.assertFalse(workflow.satisfied(s, args, before))
        self.assertTrue(workflow.satisfied(page("Playing", "Jazz"), args, before))

    def test_input_schema(self):
        for a in [
            dict(op="control", action="paste"),
            dict(op="control", action="search"),
            dict(op="tap", label="Send"),
            dict(op="swipe", direction="up", count=9),
            dict(op="inspect", x=15),
            dict(op="observe", save="x"),
            dict(op="batch", steps=[dict(op="control", action="home"), dict(op="observe")]),
        ]:
            with self.assertRaises(ValueError):
                mcp.validate(a)
        mcp.validate(dict(op="observe", capture="still", stable_ms=400, require=["Jazz"]))
        mcp.validate(dict(op="swipe", direction="up", count=3, duration_ms=350))
        mcp.validate(
            dict(
                op="control",
                action="paste",
                clipboard=True,
                text="café",
                strict=True,
                frame="1",
                guard="Search",
                x=72,
                y=50,
            )
        )

    def test_units(self):
        self.assertEqual(workflow.difference("S$18.30", "S$9.40"), "8.90")
        for x in ["$17", "S$17/month", "$17.999", "1,700"]:
            with self.assertRaises(ValueError):
                workflow.difference(x, "S$15")


class MockBridge(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.device = Mock(keyboard=1)
        self.s = Session(self.device)
        self.s.previous = page("Search")
        self.device.video.screen.return_value = self.s.previous
        self.enterContext(patch("kestrel.session.unlocked", new=AsyncMock()))
        self.preview = self.enterContext(patch("kestrel.session.preview", new=AsyncMock()))

    async def type_field(self, after, label="Search"):
        async def focus(at, text, **kwargs):
            self.assertIsNotNone(at(self.s.previous))
            return Result(1, 1, 1, 1)

        self.device.focus_and_type = focus
        self.device.last = self.preview.return_value = after
        return await self.s.run(dict(op="type", label=label, text="iPad"))

    async def test_suggestion(self):
        data = await self.type_field(page("Search", "iPad"))
        self.assertFalse(data["verified"])

    async def test_partial_value(self):
        data = await self.type_field(page("Used iPad Pro"))
        self.assertFalse(data["verified"])

    async def test_search_requires_context(self):
        self.s.previous = page("Notes")
        self.device.video.screen.return_value = self.s.previous
        data = await self.type_field(page("iPad"), label="Notes")
        self.assertTrue(data["verified"])
        self.assertNotIn("search_ready", data)
        denied = await self.s.run(
            dict(
                op="control",
                action="search",
                guard="iPad",
                strict=True,
                frame=data["frame"],
                x=100,
                y=80,
                expect="Results",
            )
        )
        self.assertEqual(denied["error"], "search_context_required")
        self.device._act.assert_not_called()

    async def test_search_scoped(self):
        data = await self.type_field(page("iPad"))
        self.assertTrue(data["search_ready"])
        self.device.hid = AsyncMock()

        async def act(perform, ready, guard, **kwargs):
            self.assertTrue(guard(page("iPad")))
            self.assertFalse(guard(page("iPad", "Message")))
            await perform()
            return Result(1, 2, 3, 4)

        self.device._act = act
        self.preview.return_value = page("Results")
        res = await self.s.run(
            dict(
                op="control",
                action="search",
                guard="iPad",
                strict=True,
                frame=data["frame"],
                x=100,
                y=80,
                expect="Results",
            )
        )
        self.assertTrue(res["verified"])
        self.assertIsNone(self.s.search)
        self.assertEqual(self.device.hid.send_keyboard.await_count, 2)

    async def test_interrupted_scroll(self):
        self.device.swipe = AsyncMock(side_effect=[Result(1, 1, 1, 1), GuardMiss()])
        self.preview.return_value = page("Different")
        data = await self.s.run(dict(op="swipe", direction="up", until="Review"))
        self.assertTrue(data["executed"])
        self.assertEqual(data["swipes"], 1)

    async def test_late_result(self):
        self.device.swipe = AsyncMock(return_value=Result(1, 1, 1, 1))
        self.preview.side_effect = [page("Different"), page("Review")]
        data = await self.s.run(dict(op="swipe", direction="up", until="Review", max_swipes=1))
        self.assertTrue(data["verified"])

    async def test_unverified_counts(self):
        self.device.swipe = AsyncMock(return_value=Result(1, 1, 1, 1))
        self.preview.return_value = page("Unchanged")
        data = await self.s.batch(dict(steps=[dict(op="swipe", direction="up")] * 2))
        self.assertEqual((data["executed_steps"], data["completed_steps"]), (2, 0))

    async def test_conditional_batch(self):
        self.device.wait = AsyncMock()
        self.device.last = page("Price S$15")
        steps = [
            dict(op="tap", label="Skip", when="Skip"),
            dict(op="observe", prefix="Price", save="cost"),
        ]
        mcp.validate(dict(op="batch", steps=steps))
        result = await self.s.batch(dict(steps=steps))
        self.assertTrue(result["steps"][0]["skipped"])
        self.assertEqual(result["values"]["cost"]["value"], "S$15")
        self.device.tap_on.assert_not_called()

    async def test_observations(self):
        self.device.wait = AsyncMock()
        self.device.last = page("Time 00:10")
        result = await self.s.run(dict(op="sample", count=2, interval_ms=200))
        self.assertEqual(len(result["previews"]), 1)
        self.assertEqual(len(result["samples"]), 2)

    async def test_zoom(self):
        self.device.hid = AsyncMock()
        await actions.perform(self.device, dict(action="zoom_in", x=210, y=310))
        self.assertEqual(len(self.device.hid.multi_drag.await_args.args[0]), 2)

    async def test_back_taps_the_navigation_chevron(self):
        self.device.hid = AsyncMock()
        self.device.guard_screen = Screen(None, (Line("<", (31, 75, 51, 95)), Line("General", (40, 240, 120, 270))))
        await actions.perform(self.device, dict(action="back", x=1, y=475))
        self.assertEqual(self.device.hid.multi_tap.await_args.args[0], [point(41, 85)])
        self.device.hid.multi_drag.assert_not_called()

    async def test_back_swipes_without_a_navigation_chevron(self):
        for lines in (
            (),
            (Line("<", (300, 75, 320, 95)),),  # not in the top-left back slot
            (Line("<", (31, 475, 51, 495)),),  # page content, not the navigation bar
            (Line("< Back to results", (31, 75, 200, 95)),),
        ):
            self.device.hid = AsyncMock()
            self.device.guard_screen = Screen(None, lines)
            await actions.perform(self.device, dict(action="back", x=1, y=475))
            self.device.hid.multi_tap.assert_not_called()
            self.device.hid.multi_drag.assert_awaited_once()

    async def test_still(self):
        buf = io.BytesIO()
        Image.new("RGB", (440, 956), "white").save(buf, "PNG")
        source = Stills(Mock(get_screenshot=AsyncMock(return_value=buf.getvalue())))
        with patch("kestrel.still.recognize", return_value=()):
            result = await asyncio.to_thread(source.screen)
        self.assertIsInstance(result.frame, Frame)
        self.assertEqual(result.image.size, (440, 956))


class Protocol(unittest.TestCase):
    def test_mcp_entry(self):
        import subprocess, json, sys, os

        requests = [
            ("tools/list", {}),
            ("tools/call", dict(name=mcp.TOOL_NAME, arguments=dict(op="help"))),
            ("tools/call", dict(name=mcp.TOOL_NAME, arguments=dict(op="control", action="search"))),
        ]
        messages = "".join(
            json.dumps(dict(id=i, jsonrpc="2.0", method=method, params=params)) + "\n"
            for i, (method, params) in enumerate(requests)
        )
        env = dict(os.environ, KESTREL_SPARE="0")
        run = subprocess.run(
            [sys.executable, "-B", "-m", "kestrel.mcp_server"],
            input=messages,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
            env=env,
        )
        replies = {r["id"]: r["result"] for r in map(json.loads, run.stdout.splitlines())}
        tool = replies[0]["tools"][0]
        self.assertEqual(tool["name"], mcp.TOOL_NAME)
        self.assertIn("sample", tool["inputSchema"]["properties"]["op"]["enum"])
        self.assertEqual(json.loads(replies[1]["content"][0]["text"])["build"], mcp.BUILD)
        self.assertTrue(replies[2]["isError"])

    def test_progress_and_response_single_read(self):
        import subprocess, sys

        server = mcp.MCPServer()
        worker = server.worker
        worker.proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                """input()
print('{"_progress":0,"total":2,"op":"observe"}')
print('{"done":true}')""",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            with patch.object(mcp, "protocol_print") as output:
                self.assertEqual(worker.request(dict(op="batch", _progress_token=0)), {"done": True})
                output.assert_called_once()
        finally:
            worker.close()

    def test_redaction(self):
        image = Image.new("RGB", (440, 956), "white")
        buf = io.BytesIO()
        image.save(buf, "JPEG")
        s = Screen(Frame(2, buf.getvalue()), page("Secret", "Visible").lines)
        out = workflow.mask_top(s, 125)
        self.assertEqual(out.text(), "Visible")
        self.assertEqual(out.image.getpixel((100, 70)), (0, 0, 0))

    def test_inspect(self):
        result = workflow.inspect_frame(page("Jazz"), {}, page("Pop"))
        self.assertEqual(result["added"], ["Jazz"])
        self.assertEqual(result["removed"], ["Pop"])


class Evidence(unittest.TestCase):
    def test_playback(self):
        def result(*positions):
            return workflow.playback_evidence([["Track", p] for p in positions], "Track")["status"]

        self.assertEqual(result("0:41", "0:41"), "no_progress")
        self.assertEqual(result("0:41", "0:42"), "timer_advanced")
        self.assertEqual(result("0:41", "0:39"), "no_progress")
        self.assertEqual(result("0:41", "Unknown"), "timer_ambiguous")

    def test_interruption(self):
        for text in ["Enter passcode", "DownloadING...", "Discard draft", "Incoming call", "Allow once"]:
            self.assertTrue(workflow.visible_state(page(text)))
        self.assertFalse(guard_for(None, dict(op="swipe", direction="up"))(page("Discard draft")))


class LocalVision(unittest.TestCase):
    def test_native_ocr(self):
        from PIL import ImageDraw
        from kestrel.screen import recognize

        im = Image.new("RGB", (440, 956), "white")
        draw = ImageDraw.Draw(im)
        for y, txt in [(72, "Search listings"), (200, "Not playing"), (350, "Price $129")]:
            draw.text((30, y), txt, fill="black", font_size=26)
        raw = io.BytesIO()
        im.save(raw, "JPEG", quality=95)
        frame = Frame(100, raw.getvalue())
        screen = Screen(frame, recognize(frame.jpeg))
        self.assertTrue(workflow.has(screen, "Search listings"))
        self.assertTrue(workflow.has(screen, "Not playing"))
        self.assertFalse(workflow.has(screen, "Playing"))
        self.assertTrue(all(l.confidence is not None for l in screen.lines))
        result = workflow.inspect_frame(screen, dict(codes=True, x=20, y=50, to_x=340, to_y=150), None)
        self.assertEqual(result["codes"], [])
        self.assertEqual(result["crop_scale"], 1)
        self.assertTrue(result["crop"])


class InputChecks(unittest.IsolatedAsyncioTestCase):
    async def test_drag_cleanup(self):
        b = Mock(hid=AsyncMock(), surface=1)
        b.hid.send_multitouch.side_effect = [None, RuntimeError("drop"), None]
        with patch("kestrel.actions.asyncio.sleep", new=AsyncMock()), self.assertRaises(RuntimeError):
            await actions.perform(b, dict(action="drag", x=200, y=400, to_x=200, to_y=200))
        self.assertFalse(b.hid.send_multitouch.await_args.args[0][0].touching)

    async def test_clipboard(self):
        old = [{"types": ["text"], "data": {"text": {"data": b"hello"}}}]
        for changed in (False, True):
            service = AsyncMock()
            service.get.return_value = {"pasteboard": {"items": old}}
            service.get_text.side_effect = ["ø", "someone else" if changed else "ø"]
            with patch("kestrel.actions.PasteboardService") as factory, patch(
                "kestrel.actions.asyncio.sleep", new=AsyncMock()
            ):
                factory.return_value.__aenter__.return_value = service
                async with actions.temporary_text(Mock(), "ø"):
                    pass
                if changed:
                    service.set.assert_not_called()
                else:
                    service.set.assert_awaited_once_with(old)


class Routines(unittest.TestCase):
    def test_expansion(self):
        for name, params in [
            ("read_pages", {}),
            ("find_text", {"label": "Battery"}),
            ("watch_result", {"label": "Loading"}),
            ("search_field", {"label": "Search", "text": "Oslo"}),
        ]:
            a = dict(op="routine", routine=name, guard="Home", **params)
            mcp.validate(a)
            self.assertEqual(mcp.expand(a)[0]["expect"], "Home")
        with self.assertRaises(ValueError):
            mcp.validate(
                dict(op="routine", routine="search_field", label="Send", guard="Home", text="Oslo")
            )


class StillSafety(unittest.IsolatedAsyncioTestCase):
    async def test_no_touch_session(self):
        from contextlib import asynccontextmanager
        import kestrel.bridge as bridge
        @asynccontextmanager
        async def connection(**args):
            self.assertTrue(args["still"])
            yield Mock(), Mock(), Mock(still=True), bridge.DEFAULT_GEOMETRY

        with patch("kestrel.bridge.connection", connection), patch("kestrel.bridge.AppServiceService"), patch(
            "kestrel.bridge.touch_session"
        ) as touch:
            async with bridge.bridge(still=True) as b:
                self.assertIsNone(b.surface)
                self.assertIsNone(b.keyboard)
            touch.assert_not_called()


class ReleaseErrors(unittest.TestCase):
    def test_public_reason(self):
        from kestrel.session import safe_error
        self.assertEqual(safe_error(RuntimeError("Display inactive")), "Display inactive")
        self.assertEqual(safe_error(RuntimeError("private data")), "RuntimeError")
