"""Paginated vertical feeds recognized from OCR alone.

Only TikTok's feed is recognized: its tab bar sits on black at the bottom with
Home on the left and Profile on the right, while the video above never settles.
A swipe there counts as advanced once most caption lines are new.
"""

from .geometry import DEFAULT_GEOMETRY, resolve_geometry

SWIPE_MS = 200
SWIPE_STEPS = 8


def _geom(s):
    return resolve_geometry(s)


def feed(s):
    """Any TikTok feed card: video, LIVE or shop. The comments sheet hides the tab bar."""
    g = _geom(s)
    y0, y1 = round(g.height * 890 / 956), round(g.height * 930 / 956)
    left_x1 = round(g.width * 100 / 440)
    right_x0 = round(g.width * 340 / 440)
    return (
        s.find("Home", (0, y0, left_x1, y1)) is not None
        and s.find("Profile", (right_x0, y0, g.width, y1)) is not None
    )


def caption(s):
    g = _geom(s)
    reg = (0, round(g.height * 180 / 956), round(g.width * 380 / 440), round(g.height * 880 / 956))
    return {
        l.text
        for l in s.within(reg)
        if len(l.text) >= 4 and "translation" not in l.text
    }


def advanced(before):
    """A check that passes once the feed shows a different card than `before`."""
    old = caption(before)

    def check(s):
        if not feed(s):
            return False
        cur = caption(s)
        return bool(cur) and len(cur - old) > len(cur & old)

    return check
