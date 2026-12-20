import io
import json
import queue
import threading
import unittest
from unittest.mock import Mock, patch

from kestrel.mcp_server import MCPServer, confirm_on_mac
from kestrel.protocol import EngineServer, QueuedCommand
from kestrel.wireless import FastHevcTranscoder
from kestrel.video import PixelFrame
from kestrel.geometry import DEFAULT_GEOMETRY
from PIL import Image


class ReleaseChecks(unittest.TestCase):
    def test_stop_while_preparing(self):
        for stop in ({"type": "task.stop"}, {"type": "task.stop", "turn_id": "a"}):
            execute = Mock()
            def screen():
                engine._handle_immediate(stop)
            engine = EngineServer(executor=execute, get_screen=screen, out=io.StringIO())
            item = QueuedCommand(dict(type="action.execute", turn_id="a", action={"op": "observe"}), 0)
            engine._pending.append(item)
            engine._execute_item(item)
            execute.assert_not_called()

    def test_stop_only_selected_turn(self):
        engine = EngineServer(executor=Mock(), out=io.StringIO())
        for name in ("a", "b"):
            engine._queue.put(QueuedCommand(dict(type="action.execute", turn_id=name), 0))
        engine._handle_immediate(dict(type="task.stop", turn_id="a"))
        self.assertEqual(engine._queue.get_nowait().cmd["turn_id"], "b")
        self.assertTrue(engine._queue.empty())

    def test_native_approval_and_denial(self):
        for answer in (True, False):
            worker = Mock()
            worker.request.return_value = {"executed": True, "frame": "new"}
            server = MCPServer(worker, confirm=lambda record: answer)
            server.last_session_id, server.last_frame_id = "s", "f"
            args = dict(op="tap", label="Send", strict=True, x=350, y=700, frame="f", guard="Chat")
            server.interrupts.create_marker("1")
            self.addCleanup(server.interrupts.finish_marker, "1")
            response = server.handle_call({"arguments":args, "_batch_id": 1})
            self.assertEqual(json.loads(response["content"][0]["text"])["executed"], answer)
            if answer:
                self.assertTrue(worker.request.call_args.args[0]["_engine_approved"])
                server.handle_call({"arguments":args})
                worker.request.assert_called_once()
            else:
                worker.request.assert_not_called()

    def test_verified_tap_requests_real_approval(self):
        worker = Mock()
        confirm = Mock(return_value=False)
        server = MCPServer(worker, confirm=confirm)
        server.last_session_id, server.last_frame_id = "s", "f"
        args = dict(op="verified_tap", frame="f", guard="To", text="hello",
                    field_box=[20, 600, 380, 640], x=410, y=620)
        for supplied in (False, True):
            if supplied:
                args["authorized"] = True
            result = server.handle_call({"arguments": args})
            self.assertEqual(json.loads(result["content"][0]["text"])["error"], "approval_denied")
        self.assertEqual(confirm.call_count, 2)
        worker.request.assert_not_called()

    def test_dialog_failure_denies(self):
        with patch("subprocess.run", side_effect=OSError):
            self.assertFalse(confirm_on_mac(Mock(summary="Approve", content=None)))

    def test_source_time_kept(self):
        frame = PixelFrame(1, Image.new("RGB", DEFAULT_GEOMETRY.size))
        self.assertEqual(frame.at(2).at(3).source_ns, 1)

    def test_overload_stops_without_blocking(self):
        decoder = object.__new__(FastHevcTranscoder)
        decoder._inq = queue.Queue(1)
        decoder._stop = threading.Event()
        decoder._on_decode_error = Mock()
        decoder.peak_queue = 0
        decoder.feed(b'a')
        decoder.feed(b'b')
        self.assertTrue(decoder._stop.is_set())
        decoder._on_decode_error.assert_called_once()
        self.assertEqual(decoder.peak_queue, 1)
