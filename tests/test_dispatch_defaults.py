import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

from kestrel.bridge import Result
from kestrel.mcp_server import MCPServer
from kestrel.screen import Screen, Line
from kestrel.session import Session
from tests.test_29 import layout


class Defaults(unittest.IsolatedAsyncioTestCase):
    def test_batch(self):
        worker = Mock()
        worker.request.return_value = {"steps": [], "frame": "f"}
        server = MCPServer(worker)
        server.interrupts.create_marker("1")
        self.addCleanup(server.interrupts.finish_marker, "1")
        steps = [{"op": "launch", "app": "Clock"}, {"op": "tap", "label": "Stopwatch"}]
        for extra, expected in [({}, True), ({"op": "batch", "final_only": False}, False)]:
            server.handle_call({"_batch_id": 1, "arguments": dict(steps=steps, **extra)})
            self.assertEqual(worker.request.call_args.args[0]["final_only"], expected)

    def test_short_request_needs_current_proof_and_confirmation(self):
        worker = Mock()
        confirm = Mock(return_value=True)
        server = MCPServer(worker, confirm=confirm)
        server.interrupts.create_marker("1")
        self.addCleanup(server.interrupts.finish_marker, "1")
        worker.request.side_effect = [
            dict(verified=True, session="s", frame="new"),
            dict(executed=True, session="s", frame="done"),
        ]
        def call(args):
            return json.loads(server.handle_call({"_batch_id": 1, "arguments": args})["content"][0]["text"])
        _, args = layout()
        next_action = call(args)["next_after_review"]
        self.assertIn("error", call(dict(next_action, frame="old")))
        confirm.assert_not_called()
        self.assertTrue(call(next_action)["executed"])
        self.assertEqual(worker.request.call_args.args[0]["text"], args["text"])
        self.assertIn("error", call(next_action))
        confirm.assert_called_once()

    async def test_approval_scope(self):
        for change, allowed in [({"noise": "2"}, True), ({"name": "Other"}, False),
                                ({"value": "world!"}, False), ({"icon": "white"}, False)]:
            before, args = layout()
            args["context_box"] = [30, 40, 400, 115]
            after = layout(**change)[0]
            b = AsyncMock()
            b.video = Mock()
            b.video.screen.return_value = b.last = before
            session = Session(b)
            session.token, session.previous = args["frame"], before

            async def tap(locate, **kw):
                self.assertEqual(locate(after), (390, 700))
                self.assertTrue(allowed)
                return Result(1, 2, 3, 1)

            b.tap_on.side_effect = tap
            with patch("kestrel.session.unlocked", new=AsyncMock()), patch(
                    "kestrel.session.preview", new=AsyncMock(return_value=before)):
                proof = await session.run(args)
                self.assertTrue(proof["verified"], proof)
                b.video.screen.return_value = b.last = after
                res = await session.run(dict(args, op="tap", strict=True, frame=proof["frame"],
                                             _engine_approved=True, _reviewed_frame=proof["frame"]))
                self.assertEqual(res["executed"], allowed, res)

    async def test_coordinate_placeholder_focus(self):
        frame = layout()[0].frame
        before = Screen(frame, (Line("Message", (40, 700, 140, 724), 1),))
        after = Screen(frame, (Line("Example", (40, 700, 140, 724), 1),))
        b = AsyncMock()
        b.video = Mock()
        b.video.screen.return_value = before
        b.last = after
        async def focus(at, text, **kw):
            self.assertEqual(at(before), (90, 712))
            self.assertTrue(kw["ready"](after))
            return Result(1, 2, 3, 1)
        b.focus_and_type.side_effect = focus
        session = Session(b)
        session.token, session.previous = "f", before
        with patch("kestrel.session.unlocked", new=AsyncMock()), patch(
                "kestrel.session.preview", new=AsyncMock(return_value=after)):
            res = await session.run(dict(op="type", guard="Message", x=90, y=712, frame="f", text="Example"))
        self.assertTrue(res["verified"], res)
        b.focus_and_type.assert_awaited_once()
        b.type_text.assert_not_awaited()
