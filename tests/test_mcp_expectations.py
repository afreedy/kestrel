"""Regression tests for ordinary actions with structured postconditions."""

import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from kestrel import plans, workflow
from kestrel.validator import validate
from tests import test_33 as fixtures


class ExpectationTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.tap = {"op": "tap", "label": "Skip Ad", "region": "top", "expect": {"absent": "Skip Ad"}}

    async def test_dismiss_then_observe_runs_once(self):
        request = {"op": "batch", "steps": [
            self.tap, {"op": "observe", "wait_ms": 1500, "stable_ms": 500},
        ]}
        validate(request)
        session = fixtures.Reaction().session(fixtures.page("Skip Ad", 1), fixtures.page("Product", 2))
        with patch("kestrel.session.unlocked", new=AsyncMock()), patch(
            "kestrel.session.preview", new=AsyncMock(side_effect=lambda video, shot, **k: shot)
        ), patch.object(session.device, "tap_on", wraps=session.device.tap_on) as tap:
            result = await asyncio.wait_for(session.run(self.tap), 2)
            tap.assert_awaited_once()
        self.assertTrue(result["executed"])
        self.assertTrue(result["verified"])
        self.assertFalse(result.get("uncertain"))
        self.assertEqual(self.tap["expect"], {"absent": "Skip Ad"})

    def test_visible_and_empty_screens_do_not_confirm_disappearance(self):
        before = fixtures.page("Skip Ad", 1)
        step = plans.checked_expectation(self.tap)
        self.assertFalse(workflow.satisfied(before, step, before))
        empty = fixtures.screen(before.image, ns=2)
        self.assertFalse(workflow.satisfied(empty, step, before))
        self.assertTrue(workflow.satisfied(fixtures.page("Product", 3), step, before))

    def test_invalid_conditions_rejected_before_any_batch_input(self):
        for extra in ({"expect": {}}, {"expect": {"absent": " "}}, {"absent": "Other"},
                      {"expect": {"role": "sheet"}}, {"expect": {"label": "Home"}}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                validate({"op": "batch", "steps": [{"op": "launch", "app": "Clock"}, {**self.tap, **extra}]})

    def test_semantic_target_keeps_structured_check(self):
        step = {"op": "tap", "ref": "s1:2", "expect": {"role": "sheet"}}
        validate(step)
        self.assertEqual(plans.checked_expectation(step), step)
        with self.assertRaises(ValueError):
            validate(dict(step, x=20, y=60))

    def test_input_binding_and_recipe_keep_condition(self):
        tap = dict(self.tap, label="$1")
        batch = {"op": "batch", "steps": [tap], "inputs": ["Skip Ad"]}
        validate(batch)
        self.assertEqual(plans.bind(batch)["steps"][0], self.tap)
        self.assertEqual(plans.reusable([tap])["steps"][0]["expect"], tap["expect"])

    def test_unsupported_field_operations_cannot_turn_into_plain_typing(self):
        for step in ({"mode": "clear"}, {"mode": "submit", "text": "test"}):
            with self.subTest(step=step), self.assertRaises(ValueError):
                validate({"op": "type", "ref": "s1:3", **step})

    def test_approval_tracks_the_requested_control_and_its_state(self):
        from kestrel.approval import action_fingerprint

        action = {"op": "tap", "role": "button", "label": "Next", "state": {"enabled": True}}
        for override in ({"role": "link"}, {"state": {"enabled": False}}, {"index": 2}):
            with self.subTest(override=override):
                self.assertNotEqual(action_fingerprint(action), action_fingerprint({**action, **override}))
