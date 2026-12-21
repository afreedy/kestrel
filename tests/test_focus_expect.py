"""Regressions from the Telegram run on 9d83c241a4a3: a prefix expect and a missed focus."""

import unittest
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image

from kestrel import readback, workflow
from kestrel.bridge import Result
from kestrel.screen import Line, Screen
from kestrel.session import Session


def frame():
    return Mock(arrived_ns=0, jpeg=b"img", thumb=Image.new("L", (110, 239), 0))


def page(*lines):
    return Screen(frame(), tuple(Line(t, box) for t, box in lines))


ROW = ("Archived Chats", (40, 190, 250, 216))
HEADER = ("Archived Chats", (130, 60, 310, 86))
FIELD = (84, 896, 200, 926)


class PrefixExpect(unittest.TestCase):
    def test_header_after_tapping_row(self):
        a = dict(op="tap", expect="Archived")
        before = page(ROW, ("my baby", (40, 260, 140, 284)))
        self.assertTrue(workflow.satisfied(page(HEADER, ("afraahz", (40, 120, 140, 144))), a, before))

    def test_unchanged_row_does_not_count(self):
        a = dict(op="tap", expect="Archived")
        before = page(ROW, ("my baby", (40, 260, 140, 284)))
        self.assertFalse(workflow.satisfied(before, a, before))

    def test_prefix_must_end_on_a_word(self):
        a = dict(op="tap", expect="Archive")
        self.assertFalse(workflow.satisfied(page(HEADER), a, page()))
        self.assertFalse(workflow.satisfied(page(("Not archived", (40, 60, 200, 86))), dict(a, expect="archived"), page()))

    def test_derived_expect_stays_exact(self):
        a = dict(op="tap", expect="Archived", _anticipated=True)
        self.assertFalse(workflow.satisfied(page(HEADER), a, page()))


class Refocus(unittest.IsolatedAsyncioTestCase):
    text = "hello this was sent with kestrel"

    async def run_type(self, first_after, clipboard=False):
        empty = page(("afraahz", (180, 66, 260, 92)), ("Message", FIELD))
        done = page(("afraahz", (180, 66, 260, 92)), (self.text, (84, 896, 360, 926)))
        b = AsyncMock()
        b.keyboard = 17
        b.video = Mock()
        b.video.screen.return_value = empty
        calls = []

        async def focus(at, text, *, ready, focus_delay=0.02, guard_timeout=None, paste=False):
            at(empty)
            calls.append(paste if clipboard else focus_delay)
            b.last = first_after if len(calls) == 1 else done
            return Result(1, 2, 3, 1)

        b.focus_and_type = AsyncMock(side_effect=focus)
        session = Session(b)
        session.previous = empty
        with patch("kestrel.session.unlocked", new=AsyncMock()), patch(
            "kestrel.session.preview", new=AsyncMock(side_effect=lambda *_a, **_k: b.last)
        ):
            res = await session.run(dict(op="type", label="Message", text=self.text, clipboard=clipboard))
        return res, calls

    async def test_refocuses_once_when_nothing_landed(self):
        empty_again = page(("afraahz", (180, 66, 260, 92)), ("Message", FIELD))
        res, calls = await self.run_type(empty_again)
        self.assertEqual(len(calls), 2)
        self.assertGreater(calls[1], calls[0])
        self.assertTrue(res["verified"])
        self.assertTrue(res["refocused"])
        self.assertNotIn("error", res)

    async def test_paste_fallback_only_for_untouched_field(self):
        same = page(("afraahz", (180, 66, 260, 92)), ("Message", FIELD))
        result, calls = await self.run_type(same, clipboard=True)
        self.assertEqual(calls, [True, False])
        self.assertEqual(result["input_method"], "paste_then_hid")
        self.assertTrue(result["verified"])
        partial = page(("afraahz", (180, 66, 260, 92)), ("hello th", FIELD))
        result, calls = await self.run_type(partial, clipboard=True)
        self.assertEqual(calls, [True])
        self.assertFalse(result["verified"])

    async def test_partial_text_never_retypes(self):
        partial = page(("afraahz", (180, 66, 260, 92)), ("hello th", (84, 896, 170, 926)))
        res, calls = await self.run_type(partial)
        self.assertEqual(len(calls), 1)
        self.assertEqual(res["error"], "expectation_missed")
        self.assertNotIn("refocused", res)
        self.assertEqual(res["readback"]["status"], "partial")

    async def test_text_elsewhere_never_retypes(self):
        moved = page(("afraahz", (180, 66, 260, 92)), ("Message", FIELD), (self.text, (40, 300, 300, 326)))
        res, calls = await self.run_type(moved)
        self.assertEqual(len(calls), 1)
        self.assertEqual(res["error"], "expectation_missed")

    def test_untouched_requires_identical_field(self):
        before = page(("Message", FIELD))
        self.assertTrue(readback.untouched(before, page(("Message", FIELD)), (119, 911)))
        self.assertFalse(readback.untouched(before, page(("Messag", FIELD)), (119, 911)))
        self.assertFalse(readback.untouched(before, page(("Message", (84, 880, 200, 910))), (119, 911)))
        self.assertFalse(readback.untouched(page(), page(), (119, 911)))
        self.assertFalse(readback.untouched(None, before, (119, 911)))


if __name__ == "__main__":
    unittest.main()
