import unittest
from unittest.mock import AsyncMock, Mock
import kestrel.mcp_server as m
from kestrel.plans import bind
from kestrel.session import Session


class Plans(unittest.IsolatedAsyncioTestCase):
    def test_validate_after_binding(self):
        plan = dict(
            op="batch",
            inputs=["Clock", "Timers"],
            final_only=True,
            steps=[dict(op="launch", app="$1"), dict(op="tap", label="$2")],
        )
        m.validate(plan)
        self.assertEqual(bind(plan)["steps"][1]["label"], "Timers")
        self.assertEqual(plan["steps"][1]["label"], "$2")
        for inputs in (["Clock", "Send"], ["Clock"], ["Clock", "Timers", "extra"]):
            with self.assertRaises(ValueError):
                m.validate(dict(plan, inputs=inputs))

    async def test_compact(self):
        session = Session(Mock())
        session.run = AsyncMock(side_effect=[dict(jpeg="one"), dict(jpeg="two")])
        d = await session.batch(
            dict(op="batch", final_only=True, steps=[dict(op="observe")] * 2)
        )
        self.assertEqual((d["previews"], d["jpeg"], len(d["steps"])), ([], "two", 2))

    def test_anticipate(self):
        from kestrel.plans import anticipate

        action = dict(op="launch", app="Clock")
        tap = dict(op="tap", label="Timers", region="bottom")
        anticipate(action, dict(tap, when="Timers"))
        self.assertNotIn("expect", action)
        anticipate(action, tap)
        self.assertEqual(
            (action["expect"], action["wait_region"]), ("Timers", "bottom")
        )
        anticipate(action, dict(tap, label="Alarms"))
        self.assertEqual(action["expect"], "Timers")

    def test_alternatives(self):
        from kestrel.screen import Screen, Line
        import kestrel.workflow as workflow
        s = Screen(Mock(), (Line("Next", (20, 70, 90, 100)),))
        a = dict(op="observe", any_of=["Done", "Next"], wait_region="top")
        m.validate(a)
        self.assertTrue(workflow.satisfied(s, a, None))
        self.assertFalse(workflow.satisfied(s, dict(a, wait_region="bottom"), None))
        self.assertFalse(workflow.satisfied(s, dict(a, require=["Ready"]), None))

    def test_visual_validation(self):
        box = [0, 100, 100, 200]
        first = dict(op="launch", app="Clock", expect="Timers", remember_box=box)
        second = dict(op="observe", verify_box=box)
        m.validate(dict(op="batch", steps=[first, second]))
        for steps in (
            [second, first],
            [dict(first, when="Clock"), second],
            [first, dict(second, verify_box=[0, 0, 10, 10])],
        ):
            with self.assertRaises(ValueError):
                m.validate(dict(op="batch", steps=steps))
        with self.assertRaises(ValueError):
            m.validate(dict(op="tap", label="Next", source_box=box, verify_box=box))

    def test_visual(self):
        import kestrel.visual_check as visual
        from PIL import Image, ImageDraw, ImageOps

        box = (0, 0, 160, 160)
        image = Image.new("RGB", (160, 160), "navy")
        self.assertIsNone(visual.reference(Mock(image=image), box, box))
        draw = ImageDraw.Draw(image)
        draw.ellipse((35, 30, 110, 135), fill="orange")
        draw.rectangle((65, 58, 99, 90), fill="black")
        ref = visual.reference(Mock(image=image), (16, 16, 144, 144), box)
        self.assertTrue(visual.compare(ref, Mock(image=image), box)["matched"])
        for other in [
            ImageOps.invert(image),
            ImageOps.mirror(image),
            Image.new("RGB", image.size, "navy"),
        ]:
            self.assertFalse(visual.compare(ref, Mock(image=other), box)["matched"])

    def test_recipe_rebase(self):
        from kestrel.plans import reusable

        recipe = reusable([dict(op="tap", label="$2"), dict(op="observe", expect="$2")])
        self.assertEqual(recipe["required_inputs"], 1)
        plan = dict(op="batch", inputs=["Timers"], steps=recipe["steps"])
        m.validate(plan)
        self.assertEqual(bind(plan)["steps"][1]["expect"], "Timers")
        self.assertIsNone(
            reusable([dict(op="tap", label="Next", verify_box=[1, 1, 50, 50])])
        )
