import io
import time
import unittest

from PIL import Image, ImageDraw

from kestrel.screen import Line, Screen, probe, region_p90_diff, thumbnail
from kestrel.video import Frame, Video
from kestrel import feeds


def jpeg_bytes(img):
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def screen(*lines, image=None):
    s = Screen(None, tuple(Line(t, b) for t, b in lines))
    s.__dict__["image"] = image or Image.new("RGB", (440, 956))
    return s


class ScreenTests(unittest.TestCase):
    def test_find_is_exact_and_unique(self):
        s = screen(("391", (60, 600, 90, 616)), ("391 4:59 PM", (320, 500, 420, 520)))
        self.assertEqual(s.find("391").box, (60, 600, 90, 616))
        self.assertIsNone(screen(("391", (0, 0, 9, 9)), ("391", (0, 20, 9, 29))).find("391"))

    def test_recognizer_skips_to_newest_frame_and_waits_for_barrier(self):
        video, seen = Video(), []
        video._frame = Frame(time.monotonic_ns(), b"a")

        def ocr(jpeg):
            seen.append(jpeg)
            if len(seen) == 2:
                raise EOFError
            video._frame = Frame(max(time.monotonic_ns(), video._frame.arrived_ns + 1), b"c")  # b skipped while busy
            return (Line("x", (0, 0, 1, 1)),)

        video.recognize(ocr)
        self.assertEqual(seen, [b"a", b"c"])
        with self.assertRaises(RuntimeError):
            video.screen(0)

    def test_screen_after_barrier_only(self):
        video = Video()
        video._screen = Screen(Frame(5, b""), ())
        self.assertEqual(video.screen(4).arrived_ns, 5)
        with self.assertRaises(TimeoutError):
            video.screen(5, timeout=0.01)

    def test_recognizer_skips_unchanged_jpeg_and_reruns_on_change(self):
        img1 = Image.new("RGB", (440, 956), (20, 20, 20))
        jpg1 = jpeg_bytes(img1)
        img2 = Image.new("RGB", (440, 956), (20, 20, 20))
        ImageDraw.Draw(img2).rectangle((40, 600, 200, 640), fill=(240, 240, 240))
        jpg2 = jpeg_bytes(img2)

        video = Video()
        calls = []
        t0 = time.monotonic_ns()
        frames = [
            Frame(t0 - 32_000_000, jpg1),
            Frame(t0 - 16_000_000, jpg1),  # identical: should skip OCR
            Frame(t0, jpg2),  # changed: should run OCR
        ]
        idx = 0
        video._frame = frames[0]

        def ocr(jpeg):
            nonlocal idx
            calls.append(jpeg)
            if len(calls) == 1:
                idx = 1
                video._frame = frames[1]
                return (Line("first", (10, 10, 50, 30)),)
            raise EOFError

        # Drive step 2 -> step 3 when the skipped screen publishes
        orig_after = video.after

        def stepped_after(since_ns, timeout=1.0):
            nonlocal idx
            if idx == 1 and since_ns >= frames[1].arrived_ns:
                idx = 2
                video._frame = frames[2]
            return orig_after(since_ns, timeout)

        video.after = stepped_after
        video.recognize(ocr)
        self.assertEqual(calls, [jpg1, jpg2])
        self.assertEqual(video.skipped, 1)
        self.assertEqual(video.recognized, 2)

    def test_probe_records_regions_and_region_diff_isolates_static_ui(self):
        s = screen(
            ("Home", (28, 906, 60, 916)),
            ("Profile", (378, 906, 414, 916)),
            ("7 comments", (180, 356, 274, 368)),
        )
        ok, regions = probe(feeds.feed, s)
        self.assertTrue(ok)
        self.assertEqual(len(regions), 2)
        ok_c, reg_c = probe(lambda sc: sc.has(r"\d+ comments"), s)
        self.assertTrue(ok_c)
        self.assertEqual(reg_c, ((180, 356, 274, 368),))
        ok_im, reg_im = probe(lambda sc: sc.image.size == (440, 956), s)
        self.assertTrue(ok_im)
        self.assertIsNone(reg_im)

        # Video moves in top half, black tab bar stays static -> tab bar p90 ~0, full p90 large
        a = Image.new("RGB", (440, 956), (10, 10, 10))
        b = Image.new("RGB", (440, 956), (10, 10, 10))
        ImageDraw.Draw(b).rectangle((0, 100, 440, 800), fill=(220, 220, 220))
        ta, tb = thumbnail(jpeg_bytes(a)), thumbnail(jpeg_bytes(b))
        self.assertLessEqual(region_p90_diff(ta, tb, regions), 2)
        self.assertGreater(region_p90_diff(ta, tb, None), 50)

        # A blinking text cursor (2x18 pt) inside a text box does not trigger motion
        c = Image.new("RGB", (440, 956), (20, 20, 20))
        d = Image.new("RGB", (440, 956), (20, 20, 20))
        ImageDraw.Draw(d).rectangle((100, 900, 103, 918), fill=(240, 240, 240))
        self.assertLessEqual(
            region_p90_diff(thumbnail(jpeg_bytes(c)), thumbnail(jpeg_bytes(d)), ((62, 898, 110, 920),)),
            4,
        )


class FeedTests(unittest.TestCase):
    def test_advanced_tolerates_shared_chrome_badge(self):
        tabs = (("Home", (28, 906, 60, 916)), ("Profile", (378, 906, 414, 916)))
        first = screen(*tabs, ("• Photo", (162, 774, 212, 786)), ("creator_one", (10, 774, 150, 792)), ("caption one", (10, 800, 150, 816)))
        same = screen(*tabs, ("• Photo", (162, 774, 212, 786)), ("creator_one", (10, 774, 150, 792)), ("caption one", (10, 800, 150, 816)))
        nxt = screen(*tabs, ("• Photo", (162, 774, 212, 786)), ("creator_two", (10, 774, 150, 792)), ("caption two", (10, 800, 150, 816)))
        check = feeds.advanced(first)
        self.assertFalse(check(same))
        self.assertTrue(check(nxt))


if __name__ == "__main__":
    unittest.main()
