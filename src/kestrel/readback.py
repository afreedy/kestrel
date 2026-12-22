"""Field evidence from the current layout, in portrait points."""

from collections import Counter
import re

from PIL import ImageChops, ImageStat

from .geometry import DEFAULT_GEOMETRY, resolve_geometry
from .screen import CJK
from .targeting import Match, Miss
from .workflow import visible_state


def overlaps(a, b):
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def adjacent(a, b):
    height = max(l.box[3] - l.box[1] for l in (a, b))
    return 0 < b.center[1] - a.center[1] <= max(24, height * 1.6) and max(a.box[0], b.box[0]) < min(
        a.box[2], b.box[2]
    )


def complete(lines, text):
    return (
        bool(lines)
        and all(l.confidence is None or l.confidence >= 0.7 for l in lines)
        and all(adjacent(a, b) for a, b in zip(lines, lines[1:]))
        and same_value(" ".join(l.text for l in lines), text)
    )


def same_value(seen, text):
    # Chinese OCR drops or adds spaces between characters; only CJK gets this leeway.
    if CJK.search(text):
        return re.sub(r"\s+", "", seen) == re.sub(r"\s+", "", text)
    return seen == text


SEARCH_GLYPH = re.compile(r"^(?:[^\w\s]{1,2}|[QqL]-?)\s+")


def search_field(a):
    return "search" in a.get("label", "").casefold().split()


def glyph_value(line, text):
    """Weak evidence: the whole line is one leading icon glyph plus the typed value."""
    value = SEARCH_GLYPH.sub("", line.text, count=1)
    return line.text != value and same_value(value, text) and complete([line], line.text)


def boxed(s, box, text):
    lines = sorted((l for l in s.lines if overlaps(l.box, box)), key=lambda l: l.center[1])
    return complete(lines, text) and all(
        box[0] <= l.box[0] and box[1] <= l.box[1] and box[2] >= l.box[2] and box[3] >= l.box[3]
        for l in lines
    )


def field_matches(s, a, point):
    text = a["text"]
    if "field_box" in a:
        if boxed(s, a["field_box"], text):
            return True
        inside = [l for l in s.lines if overlaps(l.box, a["field_box"])]
        return search_field(a) and len(inside) == 1 and glyph_value(inside[0], text)
    x, y = point
    rows = sorted(
        (l for l in s.lines if l.box[0] - 64 <= x <= l.box[2] + 64 and abs(l.center[1] - y) <= 48),
        key=lambda l: l.center[1],
    )
    if not rows:
        return False
    nearest = min(rows, key=lambda l: abs(l.center[1] - y))
    hits = []
    for i, row in enumerate(rows):
        for j in range(i + 1, len(rows) + 1):
            group = rows[i:j]
            if nearest in group and complete(group, text):
                hits.append(group)
    if not hits and search_field(a) and abs(nearest.center[1] - y) <= 16:
        return glyph_value(nearest, text)
    return len(hits) == 1 and not any(l.text == text and l not in hits[0] for l in rows)


def header_scope(previous, a):
    box = a.get("context_box")
    return bool(box and previous and box[3] <= resolve_geometry(previous).height // 4)


def _mute_icon(screen, line):
    """Match a small crossed speaker by its diagonal, cone and negative space.

    A literal trailing x or star is part of the name unless the pixels agree.
    Unknown layouts fail closed. Coordinates are logical portrait points.
    """
    left, top, right, bottom = map(round, line.box)
    if right - left < 20 or not 12 <= bottom - top <= 18:
        return False
    # The glyph is about ten points across, aligned to the end of the OCR line.
    patch = screen.image.crop((right - 14, top, right + 2, bottom + 2)).convert("L")
    for x in range(3, 6):
        for y in range(2, min(7, patch.height - 9)):
            def pixel(i, j):
                return patch.getpixel((x + i, y + j))
            # Compare each stroke to the nearby background on the same row.
            pairs = ((1, 1, 3), (5, 1, 3), (2, 2, 0), (4, 2, 7),
                     (0, 4, 7), (1, 4, 7), (4, 4, 7), (5, 4, 7),
                     (1, 5, 8), (2, 5, 8), (4, 7, 1), (7, 7, 1),
                     (5, 8, 2), (8, 8, 2))
            contrast = [pixel(i, j) - pixel(bg, j) for i, j, bg in pairs]
            if min(contrast) >= 32 or max(contrast) <= -32:
                return True
    return False


def _header_chevron(screen, line):
    """Require a separated, dimmer, narrow right-facing stroke beside the name."""
    left, top, right, bottom = map(round, line.box)
    if screen.frame is None or right - left < 24 or not 11 <= bottom - top <= 19:
        return False
    patch = screen.image.crop((left, top - 4, right + 2, bottom + 4)).convert("L")
    width, height = patch.size
    # Allow OCR to include a few points of padding after the icon.
    for tip in range(width - 2, width - 7, -1):
        for mid in range(height // 2 - 3, height // 2 + 4):
            if mid < 5 or mid + 5 >= height:
                continue
            bg = patch.getpixel((tip - 8, mid))
            name = patch.crop((0, 0, tip - 8, height))
            low, high = name.getextrema()
            contrast = max(high - bg, bg - low)
            if contrast < 80:
                continue

            def delta(x, y):
                return abs(patch.getpixel((x, y)) - bg)

            if any(delta(x, mid + dy) > 24 for x in (tip - 8, tip - 7) for dy in range(-5, 6)):
                continue
            if any(delta(tip - 4, mid + dy) >= 24 for dy in (-1, 0, 1)):
                continue
            stroke = [max(delta(tip - abs(dy) + dx, mid + dy) for dx in (-1, 0, 1))
                      for dy in range(-4, 5)]
            if min(stroke) >= 26 and max(stroke) <= contrast * 0.8:
                return True
    return False


def header_anchor(screen, a):
    region = a.get("context_box", resolve_geometry(screen).full_region)
    name = a["guard"]
    candidates = []
    for line in screen.within(region):
        text = line.text.strip()
        if (header_scope(screen, a) and text.endswith((" x", " *"))
                and text in (name, name + " x", name + " *") and _mute_icon(screen, line)):
            text = text[:-2]
        if (header_scope(screen, a) and text.endswith((" ›", " >"))
                and text in (name, name + " ›", name + " >") and _header_chevron(screen, line)):
            text = text[:-2]
        if text == name:
            candidates.append(line)
    return candidates[0] if len(candidates) == 1 else None


def stable_header(previous, current, a):
    """Only scope approval to a named, visually stable conversation header."""
    box = a.get("context_box")
    if not box or not previous or not current:
        return False
    geom = resolve_geometry(current)
    if box[3] > geom.height // 4 or previous.image.size != current.image.size:
        return False
    for screen in (previous, current):
        line = header_anchor(screen, a)
        if not line or line.confidence is None or line.confidence < 0.7:
            return False
        if line.center[1] < geom.status_bar_height:
            return False
    # Include the entire header even if the supplied box covers just a subtitle.
    region = (0, geom.status_bar_height, geom.width, max(box[3], geom.height // 7))
    old, new = (s.image.crop(region).convert("RGB") for s in (previous, current))
    diff = ImageChops.difference(old, new)
    return all(sum(channel.histogram()[48:]) <= 8 for channel in diff.split())


def composer_send(screen, point):
    """Recognize a trailing Send label or contrasting icon beside a visible draft."""
    x, y = map(round, point)
    geom = resolve_geometry(screen)
    if x < geom.width - 80 or y < geom.height * 0.5:
        return False
    rows = [line for line in screen.lines if abs(line.center[1] - y) <= 20]
    if not any(line.box[2] <= x - 12 and line.text.strip() for line in rows):
        return False
    if any(line.text.strip().casefold() == "send" and line.box[0] - 8 <= x <= line.box[2] + 8
           for line in rows):
        return True
    if not geom.contains_point(x, y, margin=16) or screen.frame is None:
        return False
    # The icon sits on a solid button. Sample both sides outside the arrow.
    patch = screen.image.crop((x - 16, y - 26, x + 16, y + 26)).convert("RGB")
    left, right = (patch.getpixel((i, 26)) for i in (1, 30))
    if any(abs(a - b) > 40 for a, b in zip(left, right)):
        return False
    for row in (1, 50):
        outside = patch.getpixel((16, row))
        if max(abs(a - b) for a, b in zip(left, outside)) < 48:
            return False
    low, high = patch.crop((6, 18, 26, 34)).convert("L").getextrema()
    return high - low >= 80


def protected_target(previous, current, a):
    """Only the explicitly reviewed field, context and control may authorize a scoped tap."""
    geom = resolve_geometry(current)
    x, y = a["x"], a["y"]
    button = (x - 16, y - 16, x + 16, y + 16)
    box = a["field_box"]
    if previous is None or overlaps(button, box) or not geom.contains_point(x, y, margin=16):
        return Miss("invalid_control_region")
    if header_scope(previous, a) and not stable_header(previous, current, a):
        return Miss("context_unverified")
    anchors = []
    fields = []
    for s in previous, current:
        if visible_state(s):
            return Miss("handoff_required")
        anchor = header_anchor(s, a)
        if (
            not anchor
            or anchor.confidence is None
            or anchor.confidence < 0.7
            or overlaps(anchor.box, box)
            or overlaps(anchor.box, button)
        ):
            return Miss("context_unverified")
        anchors.append(anchor)
        fields.append(sorted(s.within(box), key=lambda l: l.center[1]))
        if not boxed(s, box, a["text"]) or any(l.confidence is None for l in s.within(box)):
            return Miss("field_unverified")
    if any(abs(u - v) > 3 for u, v in zip(anchors[0].center, anchors[1].center)):
        return Miss("context_moved")
    if len(fields[0]) != len(fields[1]) or any(
        u.text != v.text or any(abs(i - j) > 3 for i, j in zip(u.center, v.center))
        for u, v in zip(*fields)
    ):
        return Miss("field_moved")
    old, new = (s.image.crop(button).convert("RGB") for s in (previous, current))
    if max(ImageStat.Stat(new).stddev) < 10:
        return Miss("control_indistinct")
    diff = ImageChops.difference(old, new)
    if any(sum(channel.histogram()[31:]) > old.width * old.height * 0.04 for channel in diff.split()):
        return Miss("control_changed")
    return Match((x, y), button, "scoped_point")


def multiline_lines(before, after, text):
    """Count pasted lines that now read as new OCR lines, and how many lines were wanted.

    A pasted block can outgrow the rows next to the tap point, and some apps split it into
    separate rows and re-sort them (Reminders). Each line must appear more often than it did
    before the paste, so text that was already on screen never counts as landed.
    """
    wanted = Counter(line.strip() for line in text.split("\n") if line.strip())

    def seen(s, value):
        if s is None:
            return 0
        return sum(
            1
            for l in s.lines
            if (l.confidence is None or l.confidence >= 0.7) and same_value(l.text.strip(), value)
        )

    landed = sum(min(n, max(0, seen(after, v) - seen(before, v))) for v, n in wanted.items())
    total = sum(wanted.values())
    if landed == total - 1 and len(last := text.rstrip("\n").rsplit("\n", 1)[-1].strip()) >= 3:
        # The caret sits against the final character and OCR often reads the pair as one glyph,
        # e.g. "Low 26°C|" as "Low 26°Q". Paste carries exact text, so accept a final line that
        # differs only in its last character when every other line matched exactly.
        def caret(s):
            return sum(
                1
                for l in (s.lines if s is not None else ())
                if (l.confidence is None or l.confidence >= 0.7)
                and len(t := l.text.strip()) == len(last)
                and t[:-1] == last[:-1]
                and t != last
            )

        if seen(after, last) - seen(before, last) < wanted[last] and caret(after) > caret(before):
            landed += 1
    return landed, total


def typed_value(before, after, a, point):
    """Track keyboard reflow only when nearby and wider layout motion agree."""
    if "\n" in a["text"]:
        landed, wanted = multiline_lines(before, after, a["text"])
        return bool(wanted) and landed == wanted
    if before and field_matches(before, a, point):
        return False
    if not before or "field_box" in a:
        return field_matches(after, a, point)
    from .targeting import _anchor_shift, _layout_shift

    local = _anchor_shift(before, after, point)
    if local and max(map(abs, local)) > 48:
        shift = _layout_shift(before, after)
        if not shift or any(abs(i - j) > 8 for i, j in zip(local, shift)):
            return False
        point = tuple(i + j for i, j in zip(point, local))
        if field_matches(before, a, point):
            return False
    return field_matches(after, a, point)


RECOVERY = {
    "already_present": "The field showed this value before typing, so it cannot be confirmed. "
    "Inspect the field; do not retype.",
    "near_match": "Text probably landed but OCR read it slightly differently. Inspect a crop of "
    "the field; do not retype.",
    "elsewhere": "The value is on screen away from the field, so the layout moved. Inspect before "
    "acting; do not retype.",
    "partial": "Only part of the intended text is visible. Do not send or append. Inspect the whole draft before replacing it.",
    "absent": "The value is not visible. Check focus in the returned frame before typing once more.",
    "lines_partial": "Some pasted lines are visible and OCR could not read the rest. The paste probably landed. "
    "Inspect the field; do not retype.",
}


def untouched(before, after, point):
    """The field area reads exactly as before the input: same lines, same places.

    Used only to allow one refocus after a typed value is fully absent. Any partial
    text, reflow or new line near the field means something may have landed.
    """
    if before is None or after is None or point is None or None in point:
        return False
    x, y = point

    def rows(s):
        return sorted(
            (l for l in s.lines if l.box[0] - 64 <= x <= l.box[2] + 64 and abs(l.center[1] - y) <= 48),
            key=lambda l: (l.center[1], l.center[0]),
        )

    old, new = rows(before), rows(after)
    if not old or len(old) != len(new):
        return False
    return all(
        u.text == v.text and abs(u.center[0] - v.center[0]) <= 3 and abs(u.center[1] - v.center[1]) <= 3
        for u, v in zip(old, new)
    )


def diagnose(before, after, a, point):
    """Explain a failed type check without authorizing an automatic retry."""
    import difflib

    text = a["text"]
    if "\n" in text:
        landed, wanted = multiline_lines(before, after, text)
        if landed == 0:
            return {"status": "absent", "lines": [0, wanted]}
        return {"status": "lines_partial", "lines": [landed, wanted]}
    if before is not None and field_matches(before, a, point):
        return {"status": "already_present"}
    x, y = point

    def dist(line):
        return abs(line.center[1] - y) + 0.25 * abs(line.center[0] - (x if x is not None else line.center[0]))

    exact = [l for l in after.lines if same_value(l.text, text) or text in l.text]
    if exact:
        line = min(exact, key=dist)
        status = "near_match" if abs(line.center[1] - y) <= 48 else "elsewhere"
        return {
            "status": status,
            "seen": line.text,
            "at": [round(v) for v in line.center],
            "confidence": None if line.confidence is None else round(line.confidence, 2),
        }
    for line in after.lines:
        value = line.text.strip()
        if (value and abs(line.center[1] - y) <= 48
                and (x is None or line.box[0] - 64 <= x <= line.box[2] + 64)
                and (text.startswith(value) or text.endswith(value))):
            return {"status": "partial"}
    near = []
    for line in after.lines:
        if abs(line.center[1] - y) > 80:
            continue
        value = SEARCH_GLYPH.sub("", line.text, count=1)
        ratio = difflib.SequenceMatcher(None, value.casefold(), text.casefold()).ratio()
        if ratio >= 0.75:
            near.append((ratio, line))
    if near:
        ratio, line = max(near, key=lambda item: item[0])
        return {
            "status": "near_match",
            "seen": line.text,
            "at": [round(v) for v in line.center],
            "similarity": round(ratio, 2),
            "confidence": None if line.confidence is None else round(line.confidence, 2),
        }
    return {"status": "absent"}
