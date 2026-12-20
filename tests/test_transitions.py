import unittest
from unittest.mock import Mock

import kestrel.mcp_server as adapter
from kestrel.config import needs_review
from kestrel.plans import transition
from kestrel.screen import Line, Screen
import kestrel.workflow as workflow
class Transition(unittest.TestCase):
    def test_first_frame(self):
        first = dict(op="tap", frame="new", x=80, y=140)
        plan = dict(op="batch", steps=[first, dict(op="tap", label="Details")])
        notes = []
        result = adapter.normalize(plan, notes)
        adapter.validate(result)
        self.assertEqual(result["frame"], "new")
        self.assertNotIn("frame", result["steps"][0])
        self.assertEqual(first["frame"], "new")
        self.assertTrue(notes)
        for bad in (dict(plan, frame="conflict"), dict(plan, steps=[first, first])):
            with self.assertRaises(ValueError):
                adapter.validate(adapter.normalize(bad, []))

    def test_decorated_handoff(self):
        def page(*names):
            return Screen(Mock(), tuple(Line(t, (20, 400, 200, 430)) for t in names))

        a = dict(op="tap", expect="Details")
        following = dict(op="tap", label="Details")
        symbol = page("• Details")
        self.assertFalse(workflow.satisfied(symbol, a, None))
        transition(a, following)
        self.assertTrue(workflow.satisfied(symbol, a, None))
        for bad in (
            "More Details",
            "Details today",
            "Q Details",
            "- Details",
            "Details...",
        ):
            self.assertFalse(workflow.satisfied(page(bad), a, None))
        self.assertFalse(workflow.satisfied(page("• Details", "• Details"), a, None))
        self.assertFalse(workflow.satisfied(symbol, dict(a, require=["Title"]), None))
        self.assertFalse(workflow.satisfied(symbol, dict(a, wait_region="top"), None))
        for changes in (
            dict(guard="Details"),
            dict(when="Details"),
            dict(label="Other"),
            dict(op="type"),
        ):
            check = dict(op="tap", expect="Details")
            transition(check, dict(following, **changes))
            self.assertFalse(workflow.satisfied(symbol, check, None))

    def test_review(self):
        for name in ("• Send", "✓ Delete", "› Pay now"):
            self.assertTrue(needs_review(name))


class Sources(unittest.IsolatedAsyncioTestCase):
    async def test_batch_reference(self):
        from unittest.mock import AsyncMock
        from PIL import Image
        from kestrel.session import Session

        box = [40, 40, 120, 120]
        steps = [dict(op="launch", app="Clock"), dict(op="observe", verify_box=box)]
        plan = dict(op="batch", frame="current", source_box=box, steps=steps)
        adapter.validate(plan)
        for bad in [
            dict(plan, frame=" "),
            dict(plan, source_box=[10, 40, 550, 500]),
            dict(plan, steps=[steps[0], dict(op="observe")]),
        ]:
            with self.assertRaises(ValueError):
                adapter.validate(bad)
        session = Session(Mock())
        session.previous = Mock(image=Image.new("RGB", (440, 956)))
        session.token = "stale"
        session.withheld = AsyncMock(return_value={})
        session.run = AsyncMock(return_value=dict(jpeg="preview"))
        await session.batch(plan)
        self.assertEqual(session.withheld.await_args.args[0], "stale_frame")
        session.token = "current"
        await session.batch(plan)
        self.assertEqual(
            session.withheld.await_args.args[0], "visual_reference_unusable"
        )
        session.run.assert_not_called()
        session.previous.image = Image.effect_noise((440, 956), 100)
        await session.batch(plan)
        self.assertEqual(session.run.await_count, 2)
        self.assertEqual(session.run.await_args.args[0]["_pixels"].shape, (32, 32, 3))
