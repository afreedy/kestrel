import unittest
from unittest.mock import patch
from PIL import Image, ImageDraw
from kestrel.screen import Screen, Line
from kestrel.video import PixelFrame
from kestrel.targeting import Target, resolve_target, Miss


class Detail(unittest.TestCase):
    def setUp(self):
        self.target = Target(hint=(388, 905), guard="Test destination", strict=True)
        self.image = Image.new("RGB", (440, 956), "white")
        ImageDraw.Draw(self.image).text((55, 455), "A graphic", fill="black")
        self.before = self.page("Graphlc")

    def page(self, text, top=450, header="Test destination", image=None):
        return Screen(
            PixelFrame(1, image or self.image),
            (Line(header, (140, 66, 300, 98)), Line(text, (50, top, 170, top + 24))),
        )

    def resolve(self, after):
        return resolve_target(self.target, after, self.before)

    def test_matching_detail(self):
        with patch("kestrel.targeting._read_detail", return_value=("A graphic",)) as read:
            self.assertEqual(self.resolve(self.page("Grap")).method, "strict_detail")
            self.assertEqual(read.call_count, 2)

    def test_block(self):
        with patch("kestrel.targeting._read_detail", return_value=("A graphic",)) as read:
            for change in (
                dict(text="123"),
                dict(text="Grap", top=460),
                dict(text="Grap", header="Other"),
            ):
                self.assertIsInstance(self.resolve(self.page(**change)), Miss)
            for pt in [(380, 907), (212, 86), (62, 458), (400, 300)]:
                image = self.image.copy()
                image.putpixel(pt, (0, 0, 0))
                self.assertIsInstance(
                    self.resolve(self.page("Grap", image=image)), Miss
                )
            after = self.page("Grap")
            self.assertIsInstance(
                self.resolve(Screen(after.frame, after.lines[:1])), Miss
            )
            read.assert_not_called()

    def test_conflict(self):
        for reads in [[(), ()], [("old",), ("new",)], [RuntimeError()]]:
            with patch("kestrel.targeting._read_detail", side_effect=reads):
                self.assertIsInstance(self.resolve(self.page("Grap")), Miss)
