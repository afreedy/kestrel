import io
import unittest

from PIL import Image, ImageDraw

from kestrel.screen import Line, Screen
from kestrel.targeting import Match, Miss, Target, resolve_target
from kestrel.video import Frame


def make_jpeg(img):
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def make_screen(img, *lines, ns=1):
    return Screen(Frame(ns, make_jpeg(img)), tuple(Line(t, b) for t, b in lines))


def draw_icon(draw, cx, cy, kind="plus"):
    if kind == "plus":
        draw.rounded_rectangle((cx - 18, cy - 18, cx + 18, cy + 18), radius=8, fill=(220, 220, 220), outline=(40, 40, 40), width=2)
        draw.line((cx - 10, cy, cx + 10, cy), fill=(20, 20, 20), width=4)
        draw.line((cx, cy - 10, cx, cy + 10), fill=(20, 20, 20), width=4)
    elif kind == "search":
        draw.ellipse((cx - 14, cy - 14, cx + 6, cy + 6), outline=(25, 25, 25), width=3)
        draw.line((cx + 3, cy + 3, cx + 15, cy + 15), fill=(25, 25, 25), width=4)
    elif kind == "heart":
        draw.polygon([(cx, cy + 14), (cx - 14, cy - 2), (cx - 6, cy - 12), (cx, cy - 4), (cx + 6, cy - 12), (cx + 14, cy - 2)], fill=(30, 30, 30))


class TargetingTests(unittest.TestCase):
    def test_text_tiers_and_short_word_boundary(self):
        img = Image.new("RGB", (440, 956), (250, 250, 250))
        s = make_screen(
            img,
            ("Q Search", (40, 120, 140, 144)),
            ("Read more...", (20, 387, 110, 407)),
            ("Dyson Airwrap Complete Long", (20, 500, 300, 524)),
            ("Next", (360, 80, 410, 100)),
        )
        m_norm = resolve_target(Target(label="search"), s)
        self.assertIsInstance(m_norm, Match)
        self.assertEqual(m_norm.method, "ocr_normalized")
        self.assertEqual(m_norm.point, (90, 132))

        m_read = resolve_target(Target(label="Read More"), s)
        self.assertIsInstance(m_read, Match)
        self.assertEqual(m_read.point, (65, 397))

        m_sub = resolve_target(Target(label="Dyson Airwrap"), s)
        self.assertIsInstance(m_sub, Match)
        self.assertEqual(m_sub.method, "ocr_substring")
        self.assertEqual(m_sub.point, (160, 512))

        m_short = resolve_target(Target(label="X"), s)
        self.assertIsInstance(m_short, Miss)
        self.assertEqual(m_short.reason, "target_not_found")

    def test_text_disambiguation_by_near_hint_region_and_index(self):
        img = Image.new("RGB", (440, 956), (250, 250, 250))
        s = make_screen(
            img,
            ("Dyson S$200", (20, 200, 160, 220)),
            ("Details", (300, 200, 380, 220)),
            ("Dyson S$450", (20, 740, 160, 760)),
            ("Details", (300, 740, 380, 760)),
        )
        amb = resolve_target(Target(label="Details"), s)
        self.assertIsInstance(amb, Miss)
        self.assertEqual(amb.reason, "ambiguous_target")
        self.assertEqual(len(amb.candidates), 2)

        by_near = resolve_target(Target(label="Details", near="S$450"), s)
        self.assertIsInstance(by_near, Match)
        self.assertEqual(by_near.point, (340, 750))

        by_region = resolve_target(Target(label="Details", region=(0, 0, 440, 320)), s)
        self.assertIsInstance(by_region, Match)
        self.assertEqual(by_region.point, (340, 210))

        by_index = resolve_target(Target(label="Details", index=1), s)
        self.assertIsInstance(by_index, Match)
        self.assertEqual(by_index.point, (340, 750))

        by_hint = resolve_target(Target(label="Details", hint=(335, 225)), s)
        self.assertIsInstance(by_hint, Match)
        self.assertEqual(by_hint.point, (340, 210))

    def test_coordinate_tap_relocates_when_underlying_ocr_line_moves(self):
        img1 = Image.new("RGB", (440, 956), (250, 250, 250))
        img2 = Image.new("RGB", (440, 956), (250, 250, 250))
        ImageDraw.Draw(img2).rectangle((0, 480, 440, 620), fill=(30, 30, 30))
        prev = make_screen(img1, ("Listing", (20, 80, 120, 100)), ("Read more", (20, 496, 88, 516)))
        cur = make_screen(img2, ("Listing", (20, 80, 120, 100)), ("Read more", (20, 387, 88, 407)))

        m = resolve_target(Target(hint=(54, 506), guard="Listing"), cur, previous=prev)
        self.assertIsInstance(m, Match)
        self.assertEqual(m.method, "ocr_relocated")
        self.assertEqual(m.point, (54, 397))
        self.assertEqual(m.shifted, (0, -109))

    def test_unlabeled_icon_relocates_via_full_frame_patch_matching(self):
        img1 = Image.new("RGB", (440, 956), (245, 245, 245))
        draw_icon(ImageDraw.Draw(img1), 390, 240, "search")
        prev = make_screen(img1, ("ShopApp", (20, 60, 140, 84)))

        img2 = Image.new("RGB", (440, 956), (245, 245, 245))
        ImageDraw.Draw(img2).rectangle((20, 160, 420, 320), fill=(60, 110, 180))
        draw_icon(ImageDraw.Draw(img2), 390, 410, "search")
        cur = make_screen(img2, ("ShopApp", (20, 60, 140, 84)))

        m = resolve_target(Target(hint=(390, 240), guard="ShopApp"), cur, previous=prev)
        self.assertIsInstance(m, Match)
        self.assertEqual(m.method, "visual_patch")
        self.assertLessEqual(abs(m.point[0] - 390), 3)
        self.assertLessEqual(abs(m.point[1] - 410), 3)

    def test_duplicate_icons_use_anchor_shift_and_refuse_blind_jump(self):
        img1 = Image.new("RGB", (440, 956), (245, 245, 245))
        d1 = ImageDraw.Draw(img1)
        draw_icon(d1, 390, 300, "heart")
        draw_icon(d1, 390, 520, "heart")
        prev = make_screen(img1, ("Item A", (30, 290, 120, 310)), ("Item B", (30, 510, 120, 530)))

        img2 = Image.new("RGB", (440, 956), (245, 245, 245))
        d2 = ImageDraw.Draw(img2)
        d2.rectangle((350, 260, 430, 340), fill=(90, 90, 90))
        draw_icon(d2, 390, 390, "heart")
        draw_icon(d2, 390, 610, "heart")
        cur = make_screen(img2, ("Item A", (30, 380, 120, 400)), ("Item B", (30, 600, 120, 620)))

        m = resolve_target(Target(hint=(390, 300), near="Item A"), cur, previous=prev)
        self.assertIsInstance(m, Match)
        self.assertEqual(m.method, "visual_anchor_shift")
        self.assertLessEqual(abs(m.point[1] - 390), 3)

        prev_no_ocr = make_screen(img1)
        cur_no_ocr = make_screen(img2)
        miss = resolve_target(Target(hint=(390, 300)), cur_no_ocr, previous=prev_no_ocr)
        self.assertIsInstance(miss, Miss)
        self.assertEqual(miss.reason, "target_moved_or_missing")

    def test_strict_mode_never_relocates_and_rejects_any_motion(self):
        img1 = Image.new("RGB", (440, 956), (245, 245, 245))
        img2 = Image.new("RGB", (440, 956), (245, 245, 245))
        ImageDraw.Draw(img2).rectangle((0, 0, 440, 300), fill=(10, 10, 10))
        prev = make_screen(img1, ("Send", (360, 600, 420, 630)), ("Saved", (20, 60, 120, 80)))
        cur = make_screen(img2, ("Send", (360, 600, 420, 630)), ("Saved", (20, 60, 120, 80)))

        miss = resolve_target(Target(hint=(390, 615), guard="Saved", strict=True), cur, previous=prev)
        self.assertIsInstance(miss, Miss)
        self.assertEqual(miss.reason, "guard_changed")

        ok = resolve_target(Target(hint=(390, 615), guard="Saved", strict=True), prev, previous=prev)
        self.assertIsInstance(ok, Match)
        self.assertEqual(ok.method, "strict_point")

    def test_anchor_offset_locates_icon_relative_to_text_without_coordinates(self):
        img = Image.new("RGB", (440, 956), (245, 245, 245))
        s = make_screen(img, ("Dyson Airwrap", (40, 500, 200, 524)))
        m = resolve_target(Target(near="Dyson Airwrap", offset=(0, -80)), s)
        self.assertIsInstance(m, Match)
        self.assertEqual(m.method, "anchor_offset")
        self.assertEqual(m.point, (120, 432))


if __name__ == "__main__":
    unittest.main()
