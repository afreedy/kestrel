"""Mobile Use 3.3: input that changes nothing on screen is reported."""

import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image, ImageDraw

from kestrel.bridge import Result
import kestrel.session as kestrel_session
from tests.test_32 import screen


def page(title, ns):
    img = Image.new("RGB", (440, 956), "white")
    ImageDraw.Draw(img).rectangle((20, 100, 420, 140), fill="black" if title == "General" else "gray")
    return screen(img, (title, (20, 100, 200, 140)), ("Wi-Fi", (20, 300, 120, 320)), ns=ns)


class Reaction(unittest.IsolatedAsyncioTestCase):
    def session(self, before, after):
        b = AsyncMock()
        b.info = Mock(rsd=None)
        b.video = Mock()
        b.video.screen.side_effect = lambda *a, **k: after
        b.keyboard = object()
        b.keyboard_ready_at = None
        b.guard_screen = None

        async def tap_on(at, *, ready, guard_timeout=None):
            self.assertIsNotNone(at(before))
            b.guard_screen = before
            while not ready(after):
                await asyncio.sleep(0.005)
            b.last = after
            return Result(1, 1, 1, 1)

        b.tap_on = tap_on
        s = kestrel_session.Session(b)
        s.previous = before
        return s

    async def run_tap(self, session):
        with patch("kestrel.session.unlocked", new=AsyncMock()), patch(
            "kestrel.session.preview", new=AsyncMock(side_effect=lambda video, shot, **k: shot)
        ), patch("kestrel.session.REACTION_S", 0.1):
            return await session.run(dict(op="tap", label="Wi-Fi"))

    async def test_tap_that_changes_nothing_is_reported(self):
        before, same = page("Settings", 1), page("Settings", 2)
        data = await self.run_tap(self.session(before, same))
        self.assertTrue(data["executed"])
        self.assertIs(data["no_visible_change"], True)

    async def test_checked_tap_keeps_its_expectation_wait(self):
        before, after = page("Settings", 1), page("General", 2)
        s = self.session(before, after)
        with patch("kestrel.session.unlocked", new=AsyncMock()), patch(
            "kestrel.session.preview", new=AsyncMock(side_effect=lambda video, shot, **k: shot)
        ):
            data = await s.run(dict(op="tap", label="Wi-Fi", expect="General"))
        self.assertTrue(data["verified"])
        self.assertNotIn("no_visible_change", data)


if __name__ == "__main__":
    unittest.main()
