"""Regression checks for messaging, approval handoff and MCP self-help."""
import io
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image, ImageDraw

from kestrel import mcp_server, readback, validator
from kestrel.screen import Screen, Line
from kestrel.video import Frame
from kestrel.session import GuardMiss, Session, failure_detail
from kestrel.bridge import Result
from kestrel.targeting import parse_target
from tests.test_29 import layout


class MessageTests(unittest.IsolatedAsyncioTestCase):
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

    def composer(self, name="Sam ›", color=130, value="Hello", top=76, mid=83):
        image = Image.new("RGB", (440, 956), "#111133")
        draw = ImageDraw.Draw(image)
        draw.text((118, 75), "Sam", fill="white")
        draw.line([(143, mid - 5), (148, mid), (143, mid + 5)], fill=(color,) * 3)
        draw.rounded_rectangle((377, 875, 426, 909), 17, fill="#0066ef")
        draw.polygon([(393, 886), (411, 884), (403, 900), (400, 893)], fill="white")
        buf = io.BytesIO()
        image.save(buf, format="JPEG", quality=95)
        screen = Screen(Frame(1, buf.getvalue()), (Line(name, (118, top, 150, 90), 1),
                               Line(value, (56, 884, 124, 900), 1)))
        args = dict(self.args, field_box=[48, 872, 360, 912], x=402, y=892)
        return screen, args

    def test_decorated_recipient(self):
        first, args = self.composer()
        second, _ = self.composer("Sam >")
        self.assertIsInstance(readback.protected_target(first, second, args), readback.Match)
        for name, color in [("Sam >", 255), ("Sam >", 20), ("Samuel ›", 130), ("Sam > Jr", 130)]:
            other, _ = self.composer(name, color)
            self.assertEqual(readback.protected_target(other, other, args).reason, "context_unverified")
        duplicate = Screen(first.frame, (*first.lines, Line("Sam", (200, 70, 250, 88), 1)))
        self.assertEqual(readback.protected_target(duplicate, duplicate, args).reason, "context_unverified")
        literal, _ = self.composer("Sam >", 255)
        self.assertIsInstance(readback.protected_target(literal, literal, dict(args, guard="Sam >")), readback.Match)
        partial, _ = self.composer(value="lo")
        self.assertEqual(readback.protected_target(first, partial, args).reason, "field_unverified")

    def test_chevron_above_ocr_midpoint(self):
        first, args = self.composer(top=78, mid=81)
        second, _ = self.composer("Sam >", top=76, mid=81)
        self.assertIsInstance(readback.protected_target(first, second, args), readback.Match)

    def test_partial_input_is_not_absent(self):
        for tail in ("world", "😭"):
            screen, _ = self.composer(value=tail)
            result = readback.diagnose(None, screen, {"text": "Hello " + tail}, (80, 892))
            self.assertEqual(result["status"], "partial")

    def test_unreviewed_send_icon(self):
        screen, args = self.composer()
        session = Session(Mock())
        for strict in (False, True):
            target = parse_target(dict(op="tap", x=402, y=892, strict=strict))
            locate, _ = session._make_locator(target, screen)
            with self.assertRaisesRegex(GuardMiss, "message_verification_required"):
                locate(screen)
        locate, _ = session._make_locator(target, screen, scope=args)
        self.assertEqual(locate(screen), (402, 892))

    def test_composer_controls(self):
        screen, _ = self.composer()
        send = Line("Send", (380, 883, 420, 901), 1)
        labeled = Screen(screen.frame, (*screen.lines, send))
        self.assertTrue(readback.composer_send(labeled, (402, 892)))
        self.assertFalse(readback.composer_send(screen, (402, 90)))
        self.assertFalse(readback.composer_send(Screen(screen.frame, ()), (402, 892)))
        plain = Image.new("RGB", (440, 956), "black")
        ImageDraw.Draw(plain).text((395, 886), "+", fill="white")
        object.__setattr__(screen, "image", plain)
        self.assertFalse(readback.composer_send(screen, (402, 892)))

    async def test_reviewed_send_rechecks_draft(self):
        first, args = self.composer()
        second, _ = self.composer("Sam >")
        for changed in (True, False):
            device = AsyncMock()
            device.video = Mock()
            device.video.screen.return_value = device.last = second
            session = Session(device, require_engine_approval=True)
            session.token, session.previous = args["frame"], first
            tapped = []

            async def tap(locate, **kwargs):
                current = self.composer(value="lo")[0] if changed else second
                tapped.append(locate(current))
                return Result(1, 2, 3, 1)

            device.tap_on.side_effect = tap
            with patch("kestrel.session.unlocked", new=AsyncMock()), patch(
                "kestrel.session.preview", new=AsyncMock(return_value=second)
            ):
                proof = await session.run(args)
                self.assertTrue(proof["verified"])
                action = dict(args, op="tap", strict=True, _engine_approved=True,
                              frame=proof["frame"], _reviewed_frame=proof["frame"])
                result = await session.run(action)
                self.assertEqual(result["executed"], not changed)
                if changed:
                    self.assertEqual(result["error"], "field_unverified")
                self.assertFalse((await session.run(action))["executed"])
                self.assertEqual(tapped, [] if changed else [(402, 892)])
