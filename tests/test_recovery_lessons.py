"""Replay synthetic verification failures through the phone session without device input."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import kestrel.mcp_server as mcp
from kestrel.bridge import Result
from kestrel.session import Session
from kestrel.recovery_lessons import Lessons, TTL
from tests.test_29 import layout


class Recovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "lessons.sqlite3"
        self.screen, self.args = layout(name="PrivateLabel *", value="PrivateValue", y=900)
        self.args["text"] = "Hello PrivateValue"
        self.args["guard"] = "PrivateLabel *"
        self.patch = patch("kestrel.session.unlocked", new=AsyncMock(return_value=True))
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def session(self, app="com.example.test"):
        b = AsyncMock()
        b.video = Mock()
        b.video.screen.return_value = b.last = self.screen
        b.focus_and_type.return_value = Result(1, 1, 1, 1)
        s = Session(b)
        s.previous = self.screen
        s.token = "token"
        s.lessons = Lessons(self.path)
        s.lessons.launch(app)
        return s

    async def check(self, session, **kwargs):
        return await session.run(dict(self.args, frame=session.token, **kwargs))

    async def hints(self, session):
        with patch("kestrel.session.preview", new=AsyncMock(return_value=self.screen)):
            result = await session.run(dict(op="type", text=self.args["text"], label="Message"))
        self.assertTrue(result["executed"])
        return result.get("verification_hints", {})

    async def train(self, count=2):
        session = self.session()
        for _ in range(count):
            missed = await self.check(session, guard="PrivateLabel")
            self.assertEqual(missed["error"], "context_unverified")
            self.assertFalse(missed["executed"])
        self.assertTrue((await self.check(session))["verified"])
        session.device.tap_on.assert_not_awaited()

    async def test_verified_recovery_survives_restart_but_cannot_authorize(self):
        await self.train()
        self.assertFalse(await self.hints(self.session("other.app")))
        session = self.session()
        self.assertIn("header", await self.hints(session))
        for fragment in [b"PrivateLabel", b"PrivateValue", b"com.example.test"]:
            self.assertNotIn(fragment, self.path.read_bytes())
        action = dict(self.args, frame=session.token, op="tap", strict=True, authorized=True)
        self.assertEqual((await session.run(action))["error"], "field_verification_required")
        session.device.tap_on.assert_not_awaited()

    async def test_threshold_expiry_and_unlearning(self):
        await self.train(1)
        self.assertFalse(await self.hints(self.session()))
        await self.train(1)
        with patch("kestrel.recovery_lessons.time.time", return_value=2000000000 + TTL):
            self.assertFalse(await self.hints(self.session()))
        s = self.session()
        self.assertIn("header", await self.hints(s))
        for _ in range(2):
            self.assertFalse((await self.check(s, guard="PrivateLabel"))["executed"])
        self.assertFalse(await self.hints(self.session()))

    async def test_bad_bounds_get_current_full_box(self):
        s = self.session()
        for _ in range(2):
            result = await self.check(s, field_box=[95, 875, 280, 925])
            self.assertEqual(result["error"], "field_unverified")
        self.assertTrue((await self.check(s))["verified"])
        self.assertIn("[90, 880, 170, 916]", (await self.hints(self.session()))["bounds"])
        self.screen, _ = layout(name="PrivateLabel *", y=500)
        self.assertFalse(await self.hints(self.session()))

    async def test_changed_expected_value_and_failed_checks_do_not_teach(self):
        s = self.session()
        for _ in range(2):
            self.assertFalse((await self.check(s, text="Hello privatevalue"))["executed"])
        self.assertFalse(self.path.exists())
        self.assertTrue((await self.check(s))["verified"])
        self.assertFalse(await self.hints(self.session()))

    async def test_readback_recovery_requires_unchanged_intent(self):
        self.screen, _ = layout(name="PrivateLabel *", value="Ill", y=900)
        self.args["text"] = "Hello i'll"
        s = self.session()
        for _ in range(2):
            self.assertEqual((await self.check(s))["error"], "field_unverified")
        self.screen, _ = layout(name="PrivateLabel *", value="i'll", y=900)
        s.device.video.screen.return_value = self.screen
        # Both the previous and current frame must match the original text.
        self.assertFalse((await self.check(s))["executed"])
        self.assertTrue((await self.check(s))["verified"])
        self.assertIn("readback", await self.hints(self.session()))

    async def test_storage_failure_does_not_break_verification(self):
        self.path.mkdir()
        await self.train()
        self.assertFalse(await self.hints(self.session()))

    def test_strict_shortcut_still_requires_authorization(self):
        args = dict(self.args, op="verified_tap", strict=True, authorized=True)
        normalized = mcp.normalize(args, [])
        mcp.validate(normalized)
        self.assertTrue(mcp.simplify(normalized)["strict"])
        for bad in (dict(args, strict=False), dict(args, authorized=False)):
            with self.assertRaises(ValueError):
                mcp.validate(mcp.normalize(bad, []))
