import asyncio
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

from kestrel.bridge import GuardMiss, Result
from kestrel.consent import configured_without_prompts
from kestrel.mcp_server import MCPServer
from kestrel.screen import Line, Screen
from kestrel.session import Session
from tests.test_29 import layout


class FullAccess(unittest.TestCase):
    def test_delete_with_ocr_noise(self):
        frame = layout(noise="Example")[0].frame
        delete = Line("Delete", (260, 820, 324, 846), 1)
        message = Line("Example", (170, 350, 220, 370), 1)
        before = Screen(frame, (message, delete))
        noisy = Screen(frame, (Line("Ex", message.box, 1), delete))
        for confirm, current, allowed in [
            (configured_without_prompts, noisy, True),
            (lambda record: True, noisy, False),
            (configured_without_prompts, Screen(frame, (message, Line("Delete", (260, 700, 324, 726)))), False),
            (configured_without_prompts, Screen(frame, (Line("Item 2", message.box), delete)), False),
        ]:
            with self.subTest(current=current, allowed=allowed):
                device = AsyncMock()
                device.video = Mock()
                device.video.screen.return_value = device.last = current
                session = Session(device, require_engine_approval=True)
                session.previous, session.token = before, "frame"
                taps = []

                async def tap(locate, **kwargs):
                    point = locate(current)
                    if point is None:
                        raise GuardMiss("guard_changed")
                    taps.append(point)
                    return Result(1, 2, 3, 1)

                device.tap_on.side_effect = tap
                worker = Mock()
                worker.request.side_effect = lambda args: asyncio.run(session.run(args))
                server = MCPServer(worker, confirm=confirm)
                server.last_frame_id, server.last_session_id = "frame", session.session_id
                server.interrupts.create_marker("1")
                self.addCleanup(server.interrupts.finish_marker, "1")
                args = dict(op="tap", strict=True, guard="Delete", label="Delete", frame="frame", x=292, y=833)
                with patch("kestrel.session.unlocked", new=AsyncMock()), patch(
                    "kestrel.session.preview", new=AsyncMock(return_value=current)
                ), patch("kestrel.targeting._read_detail", return_value=("Example",)):
                    response = server.handle_call({"_batch_id": 1, "arguments": args})
                result = json.loads(response["content"][0]["text"])
                self.assertEqual(result["executed"], allowed, result)
                self.assertEqual(taps, [(292, 833)] if allowed else [])
