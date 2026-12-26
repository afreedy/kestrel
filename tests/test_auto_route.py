"""Plain label and coordinate taps go through the AX world model whatever the agent asks for."""

from __future__ import annotations

from dataclasses import replace
import os
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from kestrel.ax_archive import AXTranslationObject
from kestrel.config import BUILD
from kestrel.mcp_server import MCPServer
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

    async def test_a_tap_the_tree_got_wrong_is_read_again_once(self):
        old = _node("n1", "button", "Search", (20, 120, 180, 40))
        new = _node("n9", "button", "Search", (200, 500, 180, 40))
        self.nodes = (old,)
        await self._read_tree()
        # Revalidation runs because the snapshot is over two seconds old.
        snap = self.sess.refs.latest
        snap.timestamps["ax_arrived_ns"] = time.monotonic_ns() - int(3e9)
        self.nodes = (new,)
        self.sess.ax_reader.revalidate.return_value = (False, "target_covered", old)
        reads = self.sess.live_ax.get_fresh_tree.await_count
        self.sess.live_ax.distrust = Mock(side_effect=lambda world: setattr(
            self.sess.live_ax, "_disproved_ns", snap.timestamps["ax_arrived_ns"]))
        res = await self.sess.run({"op": "tap", "label": "Search"})
        self.assertTrue(res["executed"], res)
        self.assertEqual(self.sess.live_ax.get_fresh_tree.await_count, reads + 1)
        self.assertEqual(self.taps, [(290, 520)])

    async def test_a_tap_that_stays_covered_is_still_withheld(self):
        self.nodes = (_node("n1", "button", "Search", (20, 120, 180, 40)),)
        await self._read_tree()
        self.sess.live_ax.get_fresh_tree.side_effect = lambda *a, **kw: (
            replace(self._tree(), arrived_ns=time.monotonic_ns() - int(3e9)), None)
        self.sess.refs.latest.timestamps["ax_arrived_ns"] = time.monotonic_ns() - int(3e9)
        self.sess.ax_reader.revalidate.return_value = (False, "target_covered", None)
        res = await self.sess.run({"op": "tap", "label": "Search"})
        self.assertFalse(res["executed"])
        self.assertEqual(res["error"], "target_covered")
        self.assertEqual(self.sess.ax_reader.revalidate.await_count, 2)
        self.assertEqual(self.taps, [])

    async def _read_tree(self):
        await self.sess._build_structured_snapshot(_make_screen(), view="elements")

    async def test_coordinate_tap_never_waits_for_a_new_tree(self):
        self.sess.previous, self.sess.token = _make_screen(), "f1"
        route = await self.sess._auto_route({"op": "tap", "x": 300, "y": TAB_Y, "frame": "f1"})
        self.assertEqual(route[1], "ocr:coordinates")
        self.sess.live_ax.get_fresh_tree.assert_not_called()

    async def test_text_visible_once_is_tapped_without_a_tree_unless_it_is_a_list_row(self):
        def shows(*lines):
            self.sess.device.video.screen = Mock(side_effect=lambda *a, **kw: _make_screen(lines))

        shows(Line("Alarms", (140, 890, 220, 915), 0.99))
        self.assertEqual((await self.sess._auto_route({"op": "tap", "label": "Alarms"}))[1], "ocr:visible_text")
        self.sess.live_ax.get_fresh_tree.assert_not_called()
        # A left-aligned row may carry a switch, which only accessibility can find.
        shows(Line("Alarms", (32, 400, 112, 425), 0.99))
        self.assertNotEqual((await self.sess._auto_route({"op": "tap", "label": "Alarms"}))[1], "ocr:visible_text")
        self.sess.live_ax.get_fresh_tree.assert_called()

    async def test_coordinate_tap_routes_at_the_agents_exact_point(self):
        self.sess.previous, self.sess.token = _make_screen(), "f1"
        await self._read_tree()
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
        self.assertEqual((await route({"op": "tap", "label": "Delete All"}))[1], "ax")
        self.assertEqual((await route({"op": "tap", "label": "Bedtime"}))[1], "ocr:target_not_found")
        self.assertEqual((await route({"op": "tap", "label": "Alarms", "near": "x"}))[1], "ocr:args")
        self.assertEqual((await route({"op": "tap", "label": "Alarms", "strict": True}))[1], "ocr:args")
        self.sess.previous, self.sess.token = _make_screen(), "f2"
        await self._read_tree()
        self.assertEqual((await route({"op": "tap", "x": 300, "y": TAB_Y, "frame": "old"}))[1], "ocr:stale_frame")
        self.assertEqual((await route({"op": "tap", "x": 200, "y": 500, "frame": "f2"}))[1], "ocr:no_control_at_point")
        self.assertEqual((await route({"op": "tap", "x": 360, "y": 80, "frame": "f2"}))[1], "ax")
        with patch.dict(os.environ, {"KESTREL_AUTO_AX": "0"}):
            self.assertEqual((await route({"op": "tap", "label": "Alarms"}))[1], "ocr:disabled")
        args, note = await route({"op": "tap", "label": "Stopwatch"})
        self.assertEqual(note, "ax")
        self.assertTrue(args["_auto_routed"])
        self.assertNotIn("label", args)

    def _standalone(self, action):
        worker = Mock()
        worker.request.return_value = {"frame": "f"}
        server = MCPServer(worker, confirm=Mock(return_value=True))
        server.interrupts.create_marker("1")
        self.addCleanup(server.interrupts.finish_marker, "1")
        server.handle_call({"_batch_id": 1, "arguments": action})
        request = worker.request.call_args.args[0]
        self.assertIn("_marker", request)
        return dict(request, _build=BUILD, _progress=False)

    async def test_standalone_dispatch_tap_with_worker_metadata(self):
        req = self._standalone(dict(op="tap", label="World Clock", close=True))
        result = await self.sess.batch(req)
        self.assertEqual(result.get("routed"), "ax", result)
        self.assertTrue(result["verified"])
        self.assertEqual(len(self.taps), 1)

    async def test_marker_remains_active_for_coordinate_taps(self):
        self.sess.previous, self.sess.token = _make_screen(), "f1"
        await self._read_tree()
        req = self._standalone(dict(op="tap", frame="f1", x=300, y=TAB_Y))
        original = self.sess.device.tap_fast

        async def checked(*args):
            self.assertIsNone(self.sess.device.before_input())
            result = await original(*args)
            os.unlink(req["_marker"])
            self.assertEqual(self.sess.device.before_input(), "interrupted")
            return result

        self.sess.device.tap_fast = checked
        result = await self.sess.batch(req)
        self.assertEqual(result.get("routed"), "ax", result)
        self.assertEqual(len(self.taps), 1)

    def _row(self, title, *lines):
        node = replace(_node("row", "button", title, (0, 121, 440, 76)),
                       translation=AXTranslationObject(pid=1, object_id=2))
        self.nodes = (node,)
        self.sess.device.video.screen = Mock(side_effect=lambda *a, **kw: _make_screen(lines))
        self.sess.ax_reader.revalidate.return_value = (True, "ok", node)
        return node

    async def test_row_title_is_not_compared_to_the_entire_row(self):
        self._row("River Park\nmuted", Line("River Park", (80, 130, 170, 150), 0.99),
                  Line("New photo", (80, 155, 180, 175), 0.99),
                  Line("10:41", (350, 130, 410, 150), 0.99))
        snap, _ = await self.sess._build_structured_snapshot(self.sess.device.video.screen())
        self.assertIsNone(snap.controls[0].disagreement)
        self.assertEqual((await self.sess._auto_route(dict(op="tap", label="River Park")))[1], "ax")
        result = await self.sess.run(dict(op="tap", ref=snap.controls[0].ref))
        self.assertTrue(result["executed"])
        self.assertEqual(len(self.taps), 1)

    async def test_whole_ax_title_works_without_matching_ocr_but_not_a_prefix(self):
        self._row("River Park\nmuted", Line("Rlver Pqrk", (80, 130, 170, 150), 0.99))
        for label, expected in (("River Park", "ax"), ("River", "ocr:target_not_found")):
            self.assertEqual((await self.sess._auto_route(dict(op="tap", label=label)))[1], expected)

    async def test_duplicate_ax_titles_are_ambiguous(self):
        self.nodes = (_node("a", "button", "River Park\nopen", (10, 120, 360, 60)),
                      _node("b", "button", "River Park\nclosed", (10, 200, 360, 60)))
        _, route = await self.sess._auto_route(dict(op="tap", label="River Park"))
        self.assertEqual(route, "ocr:ambiguous_target")

    async def test_ax_revalidation_outweighs_misread_text(self):
        self._row("River Park", Line("Rlver Pqrk", (80, 130, 170, 150), 0.99))
        result = await self.sess.run(dict(op="tap", label="River Park"))
        self.assertEqual(result.get("routed"), "ax")
        self.sess.ax_reader.revalidate.assert_awaited_once()
        self.assertEqual(len(self.taps), 1)

    async def test_moved_row_with_mismatched_text_is_withheld(self):
        node = self._row("River Park", Line("Rlver Pqrk", (80, 130, 170, 150), 0.9))
        self.sess.ax_reader.revalidate.return_value = (True, "ok", replace(node, frame=(0, 260, 440, 76)))
        result = await self.sess.run(dict(op="tap", label="River Park"))
        self.assertEqual(result.get("error"), "source_disagreement")
        self.assertFalse(self.taps)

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
                field = replace(field, value=typed[-1])
            return self._tree_with((field,)), None

        self.sess.device.focus_and_type_fast = enter
        self.sess.device.video.screen = Mock(side_effect=lambda *a, **kw: _make_screen((hint,) if not typed else ()))
        self.sess.live_ax.get_fresh_tree = AsyncMock(side_effect=tree)
        request = self._standalone(dict(op="type", label="Find products", region="top", text="coffee"))
        res = await self.sess.batch(request)
        self.assertEqual(res.get("routed"), "ax", res)
        self.assertTrue(res["verified"])
        self.assertEqual(res["verification"]["source"], "ax_state")
        self.assertEqual(typed, ["coffee"])
        self.sess.ax_reader.revalidate.assert_awaited_once()
        self.assertEqual(self.sess.live_ax.get_fresh_tree.await_count, 2)

    async def test_truncated_transition_recovers_composer_and_types_once(self):
        old = _node("row", "button", "Inbox", (0, 881, 308, 75))
        stale = replace(self._tree_with((old,)), truncated=True)
        self.sess.live_ax.get_fresh_tree = AsyncMock(return_value=(stale, None))
        await self.sess._build_structured_snapshot(_make_screen())
        typed = []
        hint = Line("Message", (81, 902, 155, 920), 1.0)
        field = _node("composer", "text_field", None, (84, 893, 273, 31))

        def updated(*args, **kw):
            node = replace(field, value=typed[0]) if typed else field
            return replace(self._tree_with((node,)), mode="subscribed_full"), None

        async def enter(x, y, text, **kw):
            typed.append(text)
            return Result(0.0, 1.0, 2.0, 1, 0.0)

        self.sess.device.video.screen = Mock(side_effect=lambda *a, **kw: _make_screen(() if typed else (hint,)))
        self.sess.device.focus_and_type_fast = enter
        self.sess.live_ax.get_fresh_tree = AsyncMock(side_effect=updated)
        req = self._standalone(dict(op="type", label="Message", region="bottom", text="example"))
        result = await self.sess.batch(req)
        self.assertEqual(result.get("routed"), "ax", result)
        self.assertTrue(result["verified"])
        self.assertEqual(typed, ["example"])
        self.sess.ax_reader.revalidate.assert_awaited_once()
        first = self.sess.live_ax.get_fresh_tree.await_args_list[0].kwargs
        self.assertEqual(first["mode"], "dump")
        self.assertEqual(first["after_ns"], stale.arrived_ns)

    async def test_refresh_is_bounded_and_app_change_stops_input(self):
        self.nodes = (_node("a", "button", "Inbox", (10, 120, 90, 40)),)
        await self.sess._build_structured_snapshot(_make_screen())
        self.sess.device.video.screen = Mock(return_value=_make_screen((Line("Reply", (92, 108, 147, 130), 1.0),)))
        action = dict(op="type", label="Reply", text="example")
        _, note = await self.sess._auto_route(action)
        self.assertEqual(note, "ocr:vision_only")
        self.assertEqual(self.sess.live_ax.get_fresh_tree.await_count, 2)
        other = replace(self._tree(), apps=(AXAppInfo(pid=2, bundle_id="other"),))
        self.sess.live_ax.get_fresh_tree = AsyncMock(return_value=(other, None))
        result = await self.sess.run(action)
        self.assertEqual(result.get("error"), "source_disagreement")
        self.sess.device.focus_and_type_fast.assert_not_awaited()

    async def test_hint_disappearing_before_input_withholds(self):
        self.nodes = (_node("f", "text_field", None, (80, 100, 300, 40)),)
        frames = iter([_make_screen((Line("Reply", (92, 108, 147, 130), 1.0),))])
        self.sess.device.video.screen = Mock(side_effect=lambda *a, **kw: next(frames, _make_screen()))
        res = await self.sess.run(dict(op="type", label="Reply", text="draft"))
        self.assertEqual(res.get("error"), "guard_changed", res)
        self.sess.device.focus_and_type_fast.assert_not_awaited()

    async def test_hint_does_not_guess_ambiguous_secure_or_occupied_fields(self):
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
