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


_IOS_PUNCT_TABLE = str.maketrans({
    "\u2018": "'",
    "\u2019": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u00a0": " ",
})


def normalize_ios_punctuation(text: str) -> str:
    """Fold iOS Smart Punctuation quotes and non-breaking spaces without touching letters or digits."""
    return text.translate(_IOS_PUNCT_TABLE)


def same_value(seen, text):
    seen_norm = normalize_ios_punctuation(seen)
    text_norm = normalize_ios_punctuation(text)
    # Chinese OCR drops or adds spaces between characters; only CJK gets this leeway.
    if CJK.search(text_norm):
        return re.sub(r"\s+", "", seen_norm) == re.sub(r"\s+", "", text_norm)
    return seen_norm == text_norm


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


def header_pixels_stable(previous, current, a):
    """Pure pixel stability check on the header region (no OCR required).

    Allows up to 4% of pixels to shift (matching the Send button tolerance) so translucent
    iOS navbars over animated stickers or scrolling chats do not false-fail while chat
    switches and overlay alerts still fail closed.
    """
    box = a.get("context_box")
    if not box or not previous or not current:
        return False
    geom = resolve_geometry(current)
    if box[3] > geom.height // 4 or previous.image.size != current.image.size:
        return False
    # Include the entire header even if the supplied box covers just a subtitle.
    region = (0, geom.status_bar_height, geom.width, max(box[3], geom.height // 7))
    old, new = (s.image.crop(region).convert("RGB") for s in (previous, current))
    diff = ImageChops.difference(old, new)
    limit = max(8, int(old.width * old.height * 0.04))
    return all(sum(channel.histogram()[48:]) <= limit for channel in diff.split())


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
    return header_pixels_stable(previous, current, a)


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


_AX_EDITABLE_ROLES = frozenset({"text_field", "text_area", "search_field", "secure_text_field"})


def _ax_box_near(ctrl_box, field_box, pad=10.0):
    expanded = (field_box[0] - pad, field_box[1] - pad, field_box[2] + pad, field_box[3] + pad)
    return overlaps(ctrl_box, expanded)


def ax_field_control(snapshot, field_box, *, geometry=None):
    """Find the best visible AX editable/value control overlapping `field_box`."""
    if snapshot is None:
        return None
    geom = geometry or snapshot.geometry
    screen_area = max(1.0, float(geom.width * geom.height))
    candidates = []
    for ctrl in snapshot.controls:
        if ctrl.source not in ("ax", "fused") or ctrl.role == "application":
            continue
        if ctrl.visible is False or ctrl.visible_bounds is None:
            continue
        box = ctrl.visible_bounds
        if not _ax_box_near(box, field_box):
            continue
        area = max(1.0, (box[2] - box[0]) * (box[3] - box[1]))
        if area > screen_area * 0.6:
            continue
        is_edit = ctrl.role in _AX_EDITABLE_ROLES
        if not is_edit and ctrl.value is None:
            continue
        cx, cy = ctrl.center or ((box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0)
        fcx = (field_box[0] + field_box[2]) / 2.0
        fcy = (field_box[1] + field_box[3]) / 2.0
        dist = abs(cx - fcx) + abs(cy - fcy)
        candidates.append((0 if is_edit else 1, 0 if ctrl.value is not None else 1, dist, ctrl))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    return candidates[0][3]


def ax_header_anchor(snapshot, a, *, geometry=None):
    """Find a unique visible AX control matching `a['guard']` inside `context_box`."""
    if snapshot is None:
        return None
    geom = geometry or snapshot.geometry
    region = a.get("context_box", geom.full_region)
    name = (a.get("guard") or "").strip()
    if not name:
        return None
    is_header = bool(a.get("context_box") and a["context_box"][3] <= geom.height // 4)
    hits = []
    for ctrl in snapshot.controls:
        if ctrl.source not in ("ax", "fused") or ctrl.role == "application":
            continue
        if ctrl.visible is False or ctrl.visible_bounds is None or not ctrl.label:
            continue
        cx, cy = ctrl.center or ((ctrl.visible_bounds[0] + ctrl.visible_bounds[2]) / 2.0,
                                 (ctrl.visible_bounds[1] + ctrl.visible_bounds[3]) / 2.0)
        if not (region[0] <= cx < region[2] and region[1] <= cy < region[3]):
            continue
        if is_header and cy < geom.status_bar_height:
            continue
        if _ax_header_matches_name(ctrl.label, name, is_header=is_header):
            hits.append(ctrl)
    if len(hits) == 1:
        return hits[0]
    # A header button and its child static text can share the same bounds and title.
    if len(hits) > 1:
        first_box = hits[0].visible_bounds
        if all(
            h.visible_bounds is not None and overlaps(h.visible_bounds, first_box)
            for h in hits[1:]
        ):
            return hits[0]
    return None


def _ax_header_matches_name(label: str | None, guard: str, *, is_header: bool) -> bool:
    if not label or not guard:
        return False
    raw = label.strip()
    first_line = raw.splitlines()[0].strip() if raw else ""
    candidates = {raw, first_line}
    if "," in first_line:
        candidates.add(first_line.split(",", 1)[0].strip())
    if is_header:
        for cand in list(candidates):
            for suffix in (" x", " *", " ›", " >"):
                if cand.endswith(suffix):
                    candidates.add(cand[:-len(suffix)].strip())
    return any(same_value(cand, guard) for cand in candidates)


def protected_target_ax(previous, current, a, snapshot, *, fresh_field=None, fresh_header=None):
    """Verify protected send target from AX text/header + pixel stability (no OCR required).

    Returns Match((x, y), button, "scoped_point_ax") on verified AX match.
    Returns Miss("ax_unavailable") when AX lacks field or header evidence so caller may fall back to OCR.
    Returns hard Miss reasons (field_unverified, handoff_required, control_changed, etc.) when AX or
    pixels prove a real mismatch or unsafe state.
    """
    from .keyboard_hid import sensitive_field

    geom = resolve_geometry(current)
    x, y = a["x"], a["y"]
    button = (x - 16, y - 16, x + 16, y + 16)
    box = a["field_box"]
    if previous is None or overlaps(button, box) or not geom.contains_point(x, y, margin=16):
        return Miss("invalid_control_region")
    if snapshot is None:
        return Miss("ax_unavailable")
    if set(snapshot.interruptions) & {"authentication_prompt", "system_alert", "permission_dialog"}:
        return Miss("handoff_required")
    for s in (previous, current):
        if getattr(s, "ocr_ran", True) and visible_state(s):
            return Miss("handoff_required")

    anchor = ax_header_anchor(snapshot, a, geometry=geom)
    is_header = header_scope(previous, a)
    if anchor is not None:
        if overlaps(anchor.visible_bounds, box) or overlaps(anchor.visible_bounds, button):
            return Miss("context_unverified")
        if is_header and not header_pixels_stable(previous, current, a):
            # Allow a live AX-revalidated header anchor when only a subtitle (e.g. "typing...") animated.
            header_revalidated = (
                fresh_header is not None
                and fresh_header.visible is not False
                and fresh_header.enabled is not False
                and not fresh_header.secure
                and _ax_header_matches_name(fresh_header.label, (a.get("guard") or "").strip(), is_header=True)
            )
            if not header_revalidated:
                return Miss("context_unverified")
    else:
        # Allow OCR header anchor only if OCR already ran on both frames; otherwise signal fallback.
        if getattr(previous, "ocr_ran", True) and getattr(current, "ocr_ran", True):
            if is_header and not header_pixels_stable(previous, current, a):
                return Miss("context_unverified")
            ocr_a0 = header_anchor(previous, a)
            ocr_a1 = header_anchor(current, a)
            if (
                not ocr_a0 or not ocr_a1
                or ocr_a0.confidence is None or ocr_a0.confidence < 0.7
                or ocr_a1.confidence is None or ocr_a1.confidence < 0.7
                or overlaps(ocr_a0.box, box) or overlaps(ocr_a0.box, button)
                or overlaps(ocr_a1.box, box) or overlaps(ocr_a1.box, button)
                or any(abs(u - v) > 3 for u, v in zip(ocr_a0.center, ocr_a1.center))
            ):
                return Miss("ax_unavailable")
        else:
            return Miss("ax_unavailable")

    ctrl = ax_field_control(snapshot, box, geometry=geom)
    if ctrl is None:
        return Miss("ax_unavailable")
    if ctrl.secure or ctrl.redacted or sensitive_field(ctrl.label):
        return Miss("handoff_required")
    if fresh_field is not None:
        if fresh_field.secure or fresh_field.visible is False or fresh_field.enabled is False:
            return Miss("handoff_required" if fresh_field.secure else "field_unverified")
        val = fresh_field.value
    else:
        val = None if ctrl.value_matches_placeholder else ctrl.value
    if val is None:
        return Miss("ax_unavailable")
    if not same_value(val, a["text"]):
        return Miss("field_unverified")

    # Reject if another distinct editable control overlapping field_box disagrees.
    for other in snapshot.controls:
        if (
            other is not ctrl
            and other.source in ("ax", "fused")
            and other.role in _AX_EDITABLE_ROLES
            and other.visible is not False
            and other.visible_bounds is not None
            and _ax_box_near(other.visible_bounds, box)
        ):
            if other.secure or other.redacted:
                return Miss("handoff_required")
            if other.value and not other.value_matches_placeholder and not same_value(other.value, a["text"]):
                return Miss("field_unverified")

    old, new = (s.image.crop(button).convert("RGB") for s in (previous, current))
    if max(ImageStat.Stat(new).stddev) < 10:
        return Miss("control_indistinct")
    diff = ImageChops.difference(old, new)
    if any(sum(channel.histogram()[31:]) > old.width * old.height * 0.04 for channel in diff.split()):
        return Miss("control_changed")
    return Match((x, y), button, "scoped_point_ax")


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
