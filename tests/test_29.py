"""Offline layout and recovery regressions."""

import io
import unittest
from unittest.mock import AsyncMock, Mock, patch
from PIL import Image, ImageDraw
from kestrel.bridge import Result
import kestrel.mcp_server as mcp
from kestrel.session import Session
from kestrel.readback import field_matches, protected_target
from kestrel.screen import Screen, Line
from kestrel.targeting import Miss, parse_target, resolve_target
from kestrel.video import Frame
import kestrel.workflow as workflow
def layout(y=700, x=390, noise="1", value="world", icon="black", name="Zoë"):
    im = Image.new("RGB", (440, 956), "white")
    draw = ImageDraw.Draw(im)
    draw.rectangle((x - 8, y - 8, x + 8, y + 8), fill=icon)
    draw.text((180, 360), noise, fill="black")
    buf = io.BytesIO()
    im.save(buf, format="JPEG")
    rows = (
        Line(name, (140, 60, 210, 85), 1),
        Line(noise, (170, 350, 220, 370), 1),
        Line("Hello", (90, y - 20, 170, y - 4), 1),
        Line(value, (90, y, 160, y + 16), 1),
    )
    s = Screen(Frame(1, buf.getvalue()), rows)
    a = dict(
        op="verify_field",
        frame="token",
        guard="Zoë",
        field_box=[75, y - 25, 285, y + 25],
        text="Hello world",
        x=x,
        y=y,
    )
    return s, a


class Layout(unittest.IsolatedAsyncioTestCase):
    def test_layouts(self):
        for y, x in [(700, 390), (180, 34), (515, 330)]:
            s, a = layout(y, x)
            other, _ = layout(y, x, "2")
            self.assertEqual(protected_target(s, other, a).point, (x, y))
            self.assertTrue(field_matches(s, dict(text=a["text"]), (110, y)))
            self.assertFalse(field_matches(s, dict(a, text="Hello"), (110, y)))
            for kw in [dict(value="world!"), dict(name="Zoe"), dict(icon="white")]:
                self.assertIsInstance(protected_target(s, layout(y, x, **kw)[0], a), Miss)

    def test_context(self):
        s, a = layout(noise="Zoë")
        self.assertIsInstance(protected_target(s, s, a), Miss)
        self.assertEqual(protected_target(s, s, dict(a, context_box=[0, 40, 300, 99])).point, (390, 700))

    def test_schema(self):
        _, a = layout()
        mcp.validate(a)
        tap = dict(a, op="tap", strict=True, authorized=True)
        mcp.validate(tap)
        for bad in [
            dict(tap, authorized=False),
            dict(tap, strict=False),
            dict(tap, field_box=[1, 2, 500, 600]),
            dict(tap, label="Send"),
            dict(a, field_box=[1, 2, 3]),
        ]:
            with self.assertRaises(ValueError):
                mcp.validate(bad)
        for op in [
            dict(op="wait_for", region="top", expect="Ready"),
            dict(op="read_list", guard="Home"),
            dict(op="search", label="Search", guard="Home", text="test"),
            dict(op="back", guard="Home", frame="token"),
        ]:
            mcp.validate(op)

    async def test_single_use(self):
        s, a = layout()
        device = AsyncMock()
        device.video = Mock()
        device.video.screen.return_value = device.last = s
        session = Session(device)
        session.token = a["frame"]
        session.previous = s

        async def tap(locate, **kw):
            self.assertEqual(locate(s), (390, 700))
            return Result(1, 2, 3, 1)

        device.tap_on.side_effect = tap
        with patch("kestrel.session.unlocked", new=AsyncMock()), patch(
            "kestrel.session.preview", new=AsyncMock(return_value=s)
        ):
            proof = await session.run(a)
            action = dict(a, op="tap", strict=True, authorized=True, frame=proof["frame"])
            self.assertTrue((await session.run(action))["executed"])
            self.assertFalse((await session.run(action))["executed"])
            device.tap_on.assert_awaited_once()

    def test_keyboard_shift(self):
        from kestrel.readback import typed_value

        def form(y, value):
            rows = tuple(
                Line(t, (60, y + d, 200, y + d + 16), 1)
                for d, t in [(-80, "Account"), (-50, "Reference"), (0, value)]
            )
            return Screen(None, rows)

        before = form(720, "Type here")
        after = form(450, "abc")
        self.assertTrue(typed_value(before, after, dict(text="abc"), (130, 728)))
        self.assertFalse(typed_value(before, Screen(None, after.lines[1:]), dict(text="abc"), (130, 728)))

    def test_results_replacing_the_list_do_not_hide_a_landed_value(self):
        from kestrel.readback import typed_value

        def page(*rows):
            return Screen(None, tuple(Line(t, (60, y - 8, 140, y + 8), 1) for t, y in rows))

        before = page(("Language", 800), ("About", 300))
        after = page(("general", 904), ("Language", 920), ("About", 100))
        self.assertTrue(typed_value(before, after, dict(text="general"), (130, 904)))

    def test_focused_search_field_forgives_the_magnifier_read_as_q(self):
        from kestrel.readback import field_matches

        screen = Screen(None, (Line("Q wallpaper", (60, 896, 140, 912), 1),))
        self.assertTrue(field_matches(screen, dict(text="wallpaper"), (130, 904)))
        self.assertFalse(field_matches(screen, dict(text="wallpaper", label="Name"), (130, 904)))

    def test_wait(self):
        s, _ = layout()
        other, _ = layout(noise="2")
        a = dict(wait_box=[0, 40, 420, 100], expect="Zoë")
        self.assertTrue(workflow.satisfied(other, a, s))
        self.assertFalse(workflow.satisfied(other, dict(a, changed=True), s))
        for arg, expected in [(a, True), ({}, False)]:
            self.assertEqual(
                workflow.stable(workflow.stability_key(s, arg), workflow.stability_key(other, arg)),
                expected,
            )

    def test_preference(self):
        s, _ = layout()
        target = parse_target(dict(op="tap", label="world", region="top", prefer_region=True))
        self.assertEqual(resolve_target(target, s, None).point, (125, 708))
        self.assertIsInstance(resolve_target(target, layout(noise="world")[0], None), Miss)

    def test_retry_read_only(self):
        for op in ["observe", "tap", "batch", "type"]:
            worker = mcp.Worker()
            worker._request = Mock(side_effect=[dict(error="TimeoutError"), {}])
            with patch("kestrel.mcp_server.time.sleep"):
                worker.request(dict(op=op, capture="still"))
            self.assertEqual(worker._request.call_count, 2 if op == "observe" else 1)
