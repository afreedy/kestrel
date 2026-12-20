"""Regression checks for messaging, approval handoff and MCP self-help."""
import json
import unittest
from unittest.mock import Mock

from PIL import Image, ImageDraw

from kestrel import mcp_server, readback, validator
from kestrel.screen import Screen, Line
from kestrel.session import failure_detail
from tests.test_29 import layout


class MessageTests(unittest.TestCase):
    def setUp(self):
        self.request = dict(op="prepare_message", frame="f", recipient="Sam", text="Hello",
                            field_box=[60, 700, 260, 740], x=330, y=720)
        self.args = validator.simplify(self.request)

    def test_examples_and_single_step(self):
        for example in mcp_server.EXAMPLES.values():
            validator.validate(example)
        validator.validate(dict(op="batch", steps=[dict(op="launch", app="Clock")]))
        for steps in ([], [dict(op="tap", label="Send")], [self.request]):
            with self.assertRaises(ValueError):
                validator.validate(dict(op="batch", steps=steps))

    def test_prepare_and_deny(self):
        worker = Mock()
        worker.request.return_value = dict(verified=True, frame="fresh", session="s")
        server = mcp_server.MCPServer(worker, confirm=Mock(return_value=False))
        server.interrupts.create_marker("msg")
        self.addCleanup(server.interrupts.finish_marker, "msg")

        def call(args):
            return json.loads(server.handle_call({"arguments": args, "_batch_id": "msg"})["content"][0]["text"])
        prepared = call(self.request)
        server.confirm.assert_not_called()
        self.assertEqual(worker.request.call_args.args[0]["op"], "verify_field")
        self.assertEqual(worker.request.call_args.args[0]["guard"], "Sam")
        self.assertFalse(call(prepared["next_after_review"])["executed"])
        server.confirm.assert_called_once()
        worker.request.assert_called_once()

    def test_bad_box(self):
        with self.assertRaisesRegex(ValueError, r"field_box.*left, top, right, bottom.*260, 740"):
            validator.validate(dict(self.request, field_box=[60, 700, 200, 40]))
        for bad in (dict(close=True), dict(guard="online"), dict(context_box=[0, 400, 300, 500])):
            with self.assertRaises(ValueError):
                validator.validate(dict(self.request, **bad))

    def test_header_evidence(self):
        s, _ = layout(name="Other")
        detail = failure_detail("context_unverified", s, s, self.args)
        self.assertEqual(detail["observed_header"][0]["text"], "Other")
        self.assertEqual(detail["guard_matches"], 0)

    def test_mute_requires_visual_evidence(self):
        for suffix in (" x", " *"):
            line = Line("Sam" + suffix, (170, 72, 230, 86), 1)
            s = Screen(None, (line,))
            im = Image.new("L", (440, 956), 20)
            object.__setattr__(s, "image", im)
            draw = ImageDraw.Draw(im)
            draw.line((220, 76, 228, 84), fill=200, width=2)
            draw.line((228, 76, 220, 84), fill=200, width=2)
            self.assertIsNone(readback.header_anchor(s, self.args))
            self.assertEqual(readback.header_anchor(s, dict(self.args, guard=line.text)), line)
            draw.rectangle((218, 72, 232, 86), fill=20)
            draw.line((220, 76, 228, 84), fill=200)
            draw.polygon([(220, 80), (221, 80), (225, 84), (224, 84), (220, 82)], fill=200)
            draw.polygon([(224, 78), (225, 76), (225, 81)], fill=200)
            self.assertEqual(readback.header_anchor(s, self.args), line)
            self.assertIsNone(readback.header_anchor(s, dict(self.args, guard=line.text)))
            self.assertIsNone(readback.header_anchor(s, dict(self.args, guard="Sa")))
