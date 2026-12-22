"""Plain label and coordinate taps go through the AX world model whatever the agent asks for."""

from __future__ import annotations

import os
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from kestrel.ax_remote import AXAppInfo, AXNode, AXTreeSnapshot
from kestrel.bridge import Result
from kestrel.screen import Line
from kestrel.session import Session

from test_world_model_architecture import _FakeAlarmDevice, _make_screen

TAB_Y = 904


def _node(node_id, role, label, frame, *, selected=None, idx=0):
    return AXNode(
        node_id=node_id, key=f"1:{node_id}", pid=1, app_pid=1, parent_id="n0", children=(), depth=1,
        path=(idx,), role=role, label=label, enabled=True, selected=selected, visible=True, frame=frame,
        element_data_token=node_id.encode(),
    )


class AutoRoute(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tab = ["Alarms"]
        self.taps = []
        dev = _FakeAlarmDevice()
        dev.video.screen = Mock(side_effect=lambda *a, **kw: _make_screen())
        dev.info = Mock(rsd=Mock())

        async def tap_fast(x, y):
            self.taps.append((x, y))
            self.tab[0] = "World Clock" if x < 120 else ("Stopwatch" if x > 215 else "Alarms")
            return Result(0.0, 1.0, 2.0, 1, 0.0)

        dev.tap_fast = tap_fast
        dev.focus_and_type_fast = AsyncMock(return_value={"fast": True})
        self.sess = Session(dev)
        self.sess.route_memory = Mock()
        self.sess.ax_reader.revalidate = AsyncMock(return_value=(True, None, None))
        self.nodes = None
        self.sess.live_ax.get_fresh_tree = AsyncMock(side_effect=lambda *a, **kw: (self._tree(), None))
        self.unlocked = patch("kestrel.session.unlocked", new=AsyncMock(return_value=True))
        self.unlocked.start()
        self.addCleanup(self.unlocked.stop)

    def _tree(self):
        nodes = self.nodes if self.nodes is not None else (
            _node("n1", "header", self.tab[0], (20, 120, 180, 40), idx=0),
            _node("n2", "tab", "World Clock", (15, 877, 104, 54), selected=self.tab[0] == "World Clock", idx=1),
            _node("n3", "tab", "Alarms", (120, 877, 104, 54), selected=self.tab[0] == "Alarms", idx=2),
            _node("n4", "tab", "Stopwatch", (225, 877, 104, 54), selected=self.tab[0] == "Stopwatch", idx=3),
            _node("n5", "button", "Delete All", (300, 60, 120, 40), idx=4),
        )
        return AXTreeSnapshot(
            mode="explicit_snapshot", generation=1, input_generation=self.sess.world.input_generation,
            requested_ns=1, arrived_ns=time.monotonic_ns(), latency_ms=5.0,
            apps=(AXAppInfo(pid=1, bundle_id="com.apple.mobiletimer"),), root_keys=("1:n0",), nodes=nodes,
        )

    async def test_unchecked_tap_is_dispatched_only(self):
        self.nodes = (_node("n1", "button", "Open", (20, 120, 180, 40)),)
        res = await self.sess.run({"op": "tap", "label": "Open"})
        self.assertEqual(res["routed"], "ax")
        self.assertFalse(res["verified"])
        self.assertEqual(res["outcome"], "dispatched")

    async def test_label_tap_routes_through_ax_and_checks_the_tab(self):
        res = await self.sess.run({"op": "tap", "label": "World Clock"})
        self.assertEqual(res["routed"], "ax")
        self.assertTrue(res["executed"])
        self.assertTrue(res["verified"])
        self.assertEqual(res["verification"]["source"], "ax_state")
        self.assertEqual(self.tab[0], "World Clock")

    async def test_coordinate_tap_routes_at_the_agents_exact_point(self):
        self.sess.previous, self.sess.token = _make_screen(), "f1"
        res = await self.sess.run({"op": "tap", "x": 300, "y": TAB_Y, "frame": "f1"})
        self.assertEqual(res["routed"], "ax")
        self.assertEqual(self.taps, [(300, TAB_Y)])
        self.assertEqual(self.tab[0], "Stopwatch")
        self.assertTrue(res["verified"])

    async def test_routed_tap_waits_for_text_that_appears_a_frame_later(self):
        frames = iter([_make_screen(), _make_screen(), _make_screen((Line("Lap", (40, 700, 90, 730), 0.99),))])
        last = [_make_screen()]

        def screen(*a, **kw):
            last[0] = next(frames, last[0])
            return last[0]

        self.sess.device.video.screen = Mock(side_effect=screen)
        res = await self.sess.run({"op": "tap", "label": "Stopwatch", "expect": "Lap"})
        self.assertEqual(res["routed"], "ax")
        self.assertTrue(res["verified"])
        self.assertNotIn("error", res)

    async def test_routed_type_is_verified_through_the_ax_value(self):
        typed = []

        async def focus_and_type_fast(x, y, text, **kw):
            typed.append(text)
            return Result(0.0, 1.0, 2.0, 1, 0.0)

        self.sess.device.focus_and_type_fast = focus_and_type_fast

        def tree_nodes():
            return (
                AXNode(
                    node_id="f1", key="1:f1", pid=1, app_pid=1, parent_id="n0", children=(), depth=1, path=(0,),
                    role="text_field", label="Search", value=typed[-1] if typed else None, enabled=True,
                    visible=True, frame=(20, 100, 400, 40), element_data_token=b"f1",
                ),
            )

        self.sess.live_ax.get_fresh_tree = AsyncMock(
            side_effect=lambda *a, **kw: (self._tree_with(tree_nodes()), None)
        )
        res = await self.sess.run({"op": "type", "label": "Search", "text": "Oslo"})
        self.assertEqual(res["routed"], "ax")
        self.assertEqual(typed, ["Oslo"])
        self.assertTrue(res["verified"])
        self.assertEqual(res["verification"]["source"], "ax_state")

    def _tree_with(self, nodes):
        self.nodes = nodes
        return self._tree()

    async def test_fallbacks_keep_the_ocr_path(self):
        route = self.sess._auto_route
        self.assertEqual((await route({"op": "tap", "label": "Delete All"}))[1], "ocr:review_label")
        self.assertEqual((await route({"op": "tap", "label": "Bedtime"}))[1], "ocr:target_not_found")
        self.assertEqual((await route({"op": "tap", "label": "Alarms", "near": "x"}))[1], "ocr:args")
        self.assertEqual((await route({"op": "tap", "label": "Alarms", "strict": True}))[1], "ocr:args")
        self.sess.previous, self.sess.token = _make_screen(), "f2"
        self.assertEqual((await route({"op": "tap", "x": 300, "y": TAB_Y, "frame": "old"}))[1], "ocr:stale_frame")
        self.assertEqual((await route({"op": "tap", "x": 200, "y": 500, "frame": "f2"}))[1], "ocr:no_control_at_point")
        self.assertEqual((await route({"op": "tap", "x": 360, "y": 80, "frame": "f2"}))[1], "ocr:review_label")
        with patch.dict(os.environ, {"KESTREL_AUTO_AX": "0"}):
            self.assertEqual((await route({"op": "tap", "label": "Alarms"}))[1], "ocr:disabled")
        args, note = await route({"op": "tap", "label": "Stopwatch"})
        self.assertEqual(note, "ax")
        self.assertTrue(args["_auto_routed"])
        self.assertNotIn("label", args)

    async def test_empty_screen_does_not_disable_an_app(self):
        self.nodes = ()
        self.sess.last_launch = "com.example.canvas"
        action = {"op": "tap", "label": "Play"}
        self.assertEqual((await self.sess._auto_route(action))[1], "ocr:no_ax_controls")
        self.nodes = (_node("play", "button", "Play", (20, 180, 90, 40)),)
        self.assertEqual((await self.sess._auto_route(action))[1], "ax")

    async def test_unlabeled_field_routes_and_verifies_once(self):
        typed = []
        hint = Line("Find products", (92, 108, 174, 129), 0.99)

        async def enter(x, y, text, **kw):
            typed.append(text)
            return Result(0.0, 1.0, 2.0, 1, 0.0)

        def tree(*args, **kwargs):
            field = _node("f", "search_field", None, (80, 100, 300, 40))
            if typed:
                from dataclasses import replace
                field = replace(field, value=typed[-1])
            return self._tree_with((field,)), None

        self.sess.device.focus_and_type_fast = enter
        self.sess.device.video.screen = Mock(side_effect=lambda *a, **kw: _make_screen((hint,) if not typed else ()))
        self.sess.live_ax.get_fresh_tree = AsyncMock(side_effect=tree)
        res = await self.sess.run(dict(op="type", label="Find products", text="coffee"))
        self.assertEqual(res.get("routed"), "ax", res)
        self.assertTrue(res["verified"])
        self.assertEqual(res["verification"]["source"], "ax_state")
        self.assertEqual(typed, ["coffee"])
        self.sess.ax_reader.revalidate.assert_awaited_once()
        self.assertEqual(self.sess.live_ax.get_fresh_tree.await_count, 2)

    async def test_hint_disappearing_before_input_withholds(self):
        self.nodes = (_node("f", "text_field", None, (80, 100, 300, 40)),)
        frames = iter([_make_screen((Line("Reply", (92, 108, 147, 130), 1.0),))])
        self.sess.device.video.screen = Mock(side_effect=lambda *a, **kw: next(frames, _make_screen()))
        res = await self.sess.run(dict(op="type", label="Reply", text="draft"))
        self.assertEqual(res.get("error"), "guard_changed", res)
        self.sess.device.focus_and_type_fast.assert_not_awaited()

    async def test_hint_does_not_guess_ambiguous_secure_or_occupied_fields(self):
        from dataclasses import replace
        from kestrel.session import _field_for_hint
        field = _node("f", "text_field", None, (80, 100, 300, 40))
        hint = Line("Reply", (92, 108, 147, 130), 1.0)
        for node, lines in ((field, (hint, hint)), (replace(field, secure=True), (hint,)),
                            (replace(field, value="draft"), (hint,)), (field, (replace(hint, confidence=0.3),))):
            self.nodes = (node,)
            screen = _make_screen(lines)
            snap, _ = await self.sess._build_structured_snapshot(screen)
            self.assertIsNone(_field_for_hint(snap, screen, "Reply", None))


if __name__ == "__main__":
    unittest.main()
