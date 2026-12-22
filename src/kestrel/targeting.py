"""Live target resolution for moving text, anchored controls and visual icons."""

from dataclasses import dataclass
import math
import re

import numpy as np

from .geometry import DEFAULT_GEOMETRY, ScreenGeometry
from .screen import region_p90_diff

PORTRAIT_W, PORTRAIT_H = DEFAULT_GEOMETRY.size
REGIONS = DEFAULT_GEOMETRY.regions
_PREFIX_RE = re.compile(r"^(?:[Qq•·✓✔›‹←→]\s+|[-–—]\s+)")
_SUFFIX_RE = re.compile(r"(?:\s*[›»…]|\.{2,})$")
_PATCH_RADIUS_PT = 26


def _geom(screen=None, geometry: ScreenGeometry | None = None) -> ScreenGeometry:
    if geometry is not None:
        return geometry
    g = getattr(screen, "geometry", None)
    return g if isinstance(g, ScreenGeometry) else DEFAULT_GEOMETRY


@dataclass(frozen=True)
class Target:
    label: str | None = None
    near: str | None = None
    hint: tuple[int, int] | None = None
    offset: tuple[int, int] = (0, 0)
    region: tuple[int, int, int, int] | None = None
    index: int | None = None
    guard: str | None = None
    navigation: str | None = None
    strict: bool = False
    op: str = "tap"
    prefer_region: bool = False


@dataclass(frozen=True)
class Match:
    point: tuple[int, int]
    box: tuple[float, float, float, float]
    method: str
    text: str | None = None
    shifted: tuple[int, int] = (0, 0)


@dataclass(frozen=True)
class Miss:
    reason: str
    candidates: tuple[tuple[str, int, int], ...] = ()


def parse_region(value, geometry: ScreenGeometry = DEFAULT_GEOMETRY):
    if value is None:
        return None
    if isinstance(value, str):
        regions = geometry.regions
        if value not in regions:
            raise ValueError(f"Unknown region: {value}")
        return regions[value]
    if isinstance(value, (list, tuple)) and len(value) == 4:
        x0, y0, x1, y1 = (int(v) for v in value)
        if geometry.contains_box((x0, y0, x1, y1)):
            return (x0, y0, x1, y1)
    raise ValueError("Region must be top, middle, bottom, or [x0, y0, x1, y1]")


def parse_target(args, geometry: ScreenGeometry = DEFAULT_GEOMETRY):
    hint = (int(args["x"]), int(args["y"])) if "x" in args and "y" in args else None
    offset = (int(args.get("offset_x", 0)), int(args.get("offset_y", 0)))
    return Target(
        label=args.get("label"),
        near=args.get("near"),
        hint=hint,
        offset=offset,
        region=parse_region(args.get("region"), geometry=geometry),
        index=args.get("index"),
        guard=args.get("guard"),
        navigation=args.get("navigation"),
        strict=bool(args.get("strict")),
        op=args.get("op", "tap"),
        prefer_region=args.get("prefer_region", False),
    )


def clamp_point(x, y, geometry: ScreenGeometry = DEFAULT_GEOMETRY):
    return geometry.clamp_point(x, y)


def point_box(x, y, rx=_PATCH_RADIUS_PT, ry=_PATCH_RADIUS_PT, geometry: ScreenGeometry = DEFAULT_GEOMETRY):
    return (
        max(0, x - rx),
        max(0, y - ry),
        min(geometry.width, x + rx),
        min(geometry.height, y + ry),
    )


def screen_has_text(screen, text):
    return text.strip().casefold() in screen.text().casefold()


def matching_lines(screen, text):
    needle = text.strip().casefold()
    return [line for line in screen.lines if needle in line.text.casefold()]


def overlapping_lines(screen, point, pad=8):
    x, y = point
    return [
        line
        for line in screen.lines
        if line.box[0] - pad <= x <= line.box[2] + pad and line.box[1] - pad <= y <= line.box[3] + pad
    ]


def _normalize_line(text, needle_fold):
    stripped = text.strip()
    if needle_fold and not stripped.casefold().startswith(needle_fold):
        stripped = _PREFIX_RE.sub("", stripped)
    stripped = _SUFFIX_RE.sub("", stripped).strip()
    return stripped.casefold()


def _sort_lines(lines):
    return sorted(lines, key=lambda line: (round(line.center[1] / 8), line.center[0]))


def find_text_lines(screen, needle, region=None):
    lines = screen.within(region) if region else list(screen.lines)
    nf = needle.strip().casefold()
    if not nf:
        return "none", []

    exact_or_norm = [
        line
        for line in lines
        if line.text.strip().casefold() == nf or _normalize_line(line.text, nf) == nf
    ]
    if exact_or_norm:
        all_exact = all(line.text.strip().casefold() == nf for line in exact_or_norm)
        return ("ocr_exact" if all_exact else "ocr_normalized"), _sort_lines(exact_or_norm)

    if len(nf) >= 3:
        sub = [line for line in lines if nf in line.text.casefold()]
    else:
        pat = re.compile(rf"(?<!\w){re.escape(nf)}(?!\w)", re.I)
        sub = [line for line in lines if pat.search(line.text)]
    if sub:
        return "ocr_substring", _sort_lines(sub)
    return "none", []


def _candidates(lines):
    return tuple((line.text, round(line.center[0]), round(line.center[1])) for line in lines[:8])


def _dist(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _pick_by_distance(hits, ref, *, max_dist=None, min_margin=16):
    ranked = sorted(((_dist(line.center, ref), line) for line in hits), key=lambda item: item[0])
    best_d, best = ranked[0]
    if max_dist is not None and best_d > max_dist:
        return None
    if len(ranked) == 1:
        return best
    second_d = ranked[1][0]
    if second_d - best_d >= min_margin or (best_d <= 36 and second_d >= 56):
        return best
    return None


def _pick_line(hits, target, screen):
    if target.index is not None:
        if not 0 <= target.index < len(hits):
            return Miss("index_out_of_range", _candidates(hits))
        hits = [hits[target.index]]
    if target.near:
        _, anchors = find_text_lines(screen, target.near)
        anchor = anchors[0] if len(anchors) == 1 else None
        if len(anchors) > 1 and target.hint:
            anchor = _pick_by_distance(anchors, target.hint, min_margin=16)
        if anchor is None:
            return Miss("anchor_unavailable", _candidates(anchors))
        chosen = _pick_by_distance(hits, anchor.center, max_dist=320, min_margin=12)
        return chosen or Miss("ambiguous_target", _candidates(hits))
    if len(hits) == 1:
        return hits[0]
    if target.hint:
        chosen = _pick_by_distance(hits, target.hint, min_margin=20)
        if chosen is not None:
            return chosen
    return Miss("ambiguous_target", _candidates(hits))


def _frame_gray_array(frame, geometry: ScreenGeometry = DEFAULT_GEOMETRY):
    if frame is None:
        return None, 0
    geom = _geom(frame, geometry)
    width = geom.width
    if getattr(frame, "pixels", False) is True:
        img = frame.half
        return np.asarray(img, dtype=np.float32), width / img.size[0]
    jpeg = getattr(frame, "jpeg", None)
    if isinstance(jpeg, (bytes, bytearray)) and len(jpeg) > 16:
        try:
            img = frame.half
            return np.asarray(img, dtype=np.float32), width / img.size[0]
        except Exception:
            pass
    thumb = getattr(frame, "thumb", None)
    if thumb is not None:
        return np.asarray(thumb, dtype=np.float32), width / thumb.size[0]
    return None, 0


def _extract_patch(arr, scale, pt, radius_pt=_PATCH_RADIUS_PT):
    H, W = arr.shape
    cx = int(round(pt[0] / scale))
    cy = int(round(pt[1] / scale))
    r = max(4, int(round(radius_pt / scale)))
    x0 = max(0, cx - r)
    y0 = max(0, cy - r)
    x1 = min(W, cx + r)
    y1 = min(H, cy + r)
    if x1 - x0 < 6:
        x0 = max(0, min(W - 6, cx - 3))
        x1 = min(W, x0 + 6)
    if y1 - y0 < 6:
        y0 = max(0, min(H - 6, cy - 3))
        y1 = min(H, y0 + 6)
    return arr[y0:y1, x0:x1], (x0, y0, cx - x0, cy - y0)


def _patch_metrics(tpl, cand):
    if cand.shape != tpl.shape:
        return -1.0, 255.0, 0.0
    t_std = float(tpl.std())
    c_std = float(cand.std())
    mad = float(np.mean(np.abs(cand - tpl)))
    if t_std < 1e-3 or c_std < 1e-3:
        return (1.0 if mad <= 8.0 else 0.0), mad, 1.0
    t0 = tpl - tpl.mean()
    c0 = cand - cand.mean()
    ncc = float(np.sum(t0 * c0) / (np.sqrt(np.sum(t0 * t0) * np.sum(c0 * c0)) + 1e-6))
    return ncc, mad, c_std / t_std


def _local_patch_search(cur_arr, tpl, origin_xy, search_px):
    H, W = cur_arr.shape
    h, w = tpl.shape
    ox, oy = origin_xy
    y_min = max(0, oy - search_px)
    y_max = min(H - h, oy + search_px)
    x_min = max(0, ox - search_px)
    x_max = min(W - w, ox + search_px)
    best = (-1.0, 255.0, 0.0, ox, oy)
    for y in range(y_min, y_max + 1):
        for x in range(x_min, x_max + 1):
            ncc, mad, ratio = _patch_metrics(tpl, cur_arr[y : y + h, x : x + w])
            if ncc > best[0]:
                best = (ncc, mad, ratio, x, y)
    return best


def _full_ncc_search(cur_arr, tpl, scale):
    H, W = cur_arr.shape
    h, w = tpl.shape
    if h >= H or w >= W:
        return None
    t_mean = tpl - tpl.mean()
    t_norm = float(np.sqrt(np.sum(t_mean * t_mean)))
    if t_norm < 1e-3:
        return None

    cur64 = cur_arr.astype(np.float64)
    ii = np.pad(cur64, ((1, 0), (1, 0))).cumsum(axis=0).cumsum(axis=1)
    ii2 = np.pad(cur64 * cur64, ((1, 0), (1, 0))).cumsum(axis=0).cumsum(axis=1)
    sum_w = ii[h:, w:] - ii[:-h, w:] - ii[h:, :-w] + ii[:-h, :-w]
    sum2_w = ii2[h:, w:] - ii2[:-h, w:] - ii2[h:, :-w] + ii2[:-h, :-w]
    area = float(h * w)
    var_w = np.maximum(sum2_w - (sum_w * sum_w) / area, 0.0)

    fh = 1 << (H - 1).bit_length()
    fw = 1 << (W - 1).bit_length()
    F_img = np.fft.rfft2(cur_arr, s=(fh, fw))
    F_tpl = np.fft.rfft2(t_mean[::-1, ::-1], s=(fh, fw))
    corr = np.fft.irfft2(F_img * F_tpl, s=(fh, fw))[h - 1 : H, w - 1 : W]
    valid = var_w >= area * 9.0
    ncc_map = np.full(corr.shape, -1.0, dtype=np.float64)
    ncc_map[valid] = corr[valid] / (np.sqrt(var_w[valid]) * t_norm)

    by, bx = np.unravel_index(np.argmax(ncc_map), ncc_map.shape)
    best_ncc = float(ncc_map[by, bx])
    cand = cur_arr[by : by + h, bx : bx + w]
    _, mad, ratio = _patch_metrics(tpl, cand)

    masked = ncc_map.copy()
    rad = max(3, int(round(28 / scale)))
    masked[
        max(0, by - rad) : min(masked.shape[0], by + rad + 1),
        max(0, bx - rad) : min(masked.shape[1], bx + rad + 1),
    ] = -1.0
    second_ncc = float(masked.max()) if masked.size else -1.0
    return best_ncc, second_ncc, mad, ratio, int(bx), int(by)


def _unique_line_map(screen):
    buckets = {}
    for line in screen.lines:
        key = line.text.strip().casefold()
        if len(key) >= 2:
            buckets.setdefault(key, []).append(line)
    return {k: v[0] for k, v in buckets.items() if len(v) == 1}


def _anchor_shift(previous, screen, hint, near=None):
    if near:
        _, p_hits = find_text_lines(previous, near)
        _, c_hits = find_text_lines(screen, near)
        if len(p_hits) == 1 and len(c_hits) == 1:
            return (
                c_hits[0].center[0] - p_hits[0].center[0],
                c_hits[0].center[1] - p_hits[0].center[1],
            )
    prev_map = _unique_line_map(previous)
    cur_map = _unique_line_map(screen)
    shared = [
        (_dist(prev_map[k].center, hint), prev_map[k], cur_map[k])
        for k in prev_map.keys() & cur_map.keys()
    ]
    shared.sort(key=lambda item: item[0])
    if shared and shared[0][0] <= 180:
        _, p_line, c_line = shared[0]
        dx = c_line.center[0] - p_line.center[0]
        dy = c_line.center[1] - p_line.center[1]
        if abs(dx) > 3 or abs(dy) > 3:
            return dx, dy
    return None


def _layout_shift(previous, screen):
    prev_map = _unique_line_map(previous)
    cur_map = _unique_line_map(screen)
    deltas = []
    for key in prev_map.keys() & cur_map.keys():
        dx = cur_map[key].center[0] - prev_map[key].center[0]
        dy = cur_map[key].center[1] - prev_map[key].center[1]
        if abs(dx) > 4 or abs(dy) > 4:
            deltas.append((dx, dy))
    if len(deltas) < 2:
        return None
    best_cluster = []
    for ref in deltas:
        cluster = [d for d in deltas if abs(d[0] - ref[0]) <= 8 and abs(d[1] - ref[1]) <= 8]
        if len(cluster) > len(best_cluster):
            best_cluster = cluster
    if len(best_cluster) < 2:
        return None
    xs = sorted(d[0] for d in best_cluster)
    ys = sorted(d[1] for d in best_cluster)
    mid = len(best_cluster) // 2
    return xs[mid], ys[mid]


def _check_guard(target, screen, previous):
    if not target.guard:
        return True
    if target.strict or target.navigation:
        if previous is None:
            return False
        origin = [l for l in previous.lines if l.text.strip().casefold() == target.guard.casefold()]
        current = [l for l in screen.lines if l.text.strip().casefold() == target.guard.casefold()]
        if len(origin) != 1 or len(current) != 1:
            return False
        return any(
            abs(a.center[0] - b.center[0]) <= 12 and abs(a.center[1] - b.center[1]) <= 8
            for a in origin
            for b in current
        )
    return any(l.text.strip().casefold() == target.guard.strip().casefold() for l in screen.lines)


def _match_text(target, screen):
    geom = _geom(screen)
    tier, hits = find_text_lines(screen, target.label, target.region)
    if tier != "ocr_exact" and target.prefer_region and not target.strict and target.op == "tap":
        tier, hits = find_text_lines(screen, target.label)
        if len(hits) != 1 or tier != "ocr_exact":
            return Miss("no_unique_exact_fallback", _candidates(hits))
        tier = "exact_outside_preferred_region"
    if not hits:
        return Miss("target_not_found")
    picked = _pick_line(hits, target, screen)
    if isinstance(picked, Miss):
        return picked
    px, py = clamp_point(picked.center[0] + target.offset[0], picked.center[1] + target.offset[1], geom)
    shifted = (px - target.hint[0], py - target.hint[1]) if target.hint else (0, 0)
    return Match((px, py), picked.box, tier, text=picked.text, shifted=shifted)


_CONFUSABLE = str.maketrans("аеорсухкмтнпвгіјѕ", "aeopcyxkmthnbrijs")
_STATUS_BAR = DEFAULT_GEOMETRY.status_bar_height
BANNER_BOTTOM = DEFAULT_GEOMETRY.banner_bottom


def _fold(text):
    return re.sub(r"[\W_]+", "", text.casefold().translate(_CONFUSABLE))


def _same_text(a, b):
    if a == b:
        return True
    fa, fb = _fold(a), _fold(b)
    if fa == fb:
        return True
    if re.findall(r"\d", fa) != re.findall(r"\d", fb):
        return False
    if not fa or not fb or abs(len(fa) - len(fb)) > max(2, len(fa) // 5):
        return False
    edits = sum(x != y for x, y in zip(fa, fb)) + abs(len(fa) - len(fb))
    return edits <= max(1, len(fa) // 6)


def same_content(previous, screen):
    """Same lines in the same places, allowing OCR noise on unchanged pixels.

    A new, removed or moved line is a real change. The status bar is ignored.
    """
    status_bar = _geom(screen).status_bar_height
    before = [l for l in previous.lines if l.center[1] >= status_bar]
    after = [l for l in screen.lines if l.center[1] >= status_bar]
    if len(before) != len(after):
        return False
    unused = list(after)
    for line in before:
        hit = next(
            (
                u
                for u in unused
                if abs(u.center[0] - line.center[0]) <= 8
                and abs(u.center[1] - line.center[1]) <= 6
                and _same_text(line.text, u.text)
            ),
            None,
        )
        if hit is None:
            return False
        unused.remove(hit)
    return True


class _Lines:
    def __init__(self, lines, geometry: ScreenGeometry = DEFAULT_GEOMETRY):
        self.lines = tuple(lines)
        self.geometry = geometry


def _same_line(a, b):
    return abs(a.center[0] - b.center[0]) <= 8 and abs(a.center[1] - b.center[1]) <= 6 and _same_text(a.text, b.text)


def banner_only(previous, screen):
    """Every difference is a wide block of new lines in the top band, the way an iOS
    notification banner draws. Lines it covers may vanish under it; none may move."""
    geom = _geom(screen)
    banner_bottom = geom.banner_bottom
    status_bar = geom.status_bar_height
    body = [
        _Lines((l for l in s.lines if l.center[1] >= banner_bottom), geometry=geom)
        for s in (previous, screen)
    ]
    if not same_content(*body):
        return False
    old, cur = (
        [l for l in s.lines if status_bar <= l.center[1] < banner_bottom]
        for s in (previous, screen)
    )
    new = [l for l in cur if not any(_same_line(l, o) for o in old)]
    if not new:
        return False
    x0, y0 = min(l.box[0] for l in new), min(l.box[1] for l in new)
    x1, y1 = max(l.box[2] for l in new), max(l.box[3] for l in new)
    if x0 > round(geom.width * 120 / 440) or x1 - x0 < round(geom.width * 180 / 440) or y1 > banner_bottom + 10:
        return False
    gone = [o for o in old if not any(_same_line(o, l) for l in cur)]
    return all(y0 - 24 <= o.center[1] <= y1 + 24 for o in gone)


def _read_detail(image, box, geometry: ScreenGeometry = DEFAULT_GEOMETRY):
    import io
    from .screen import recognize

    crop = image.crop(box)
    buf = io.BytesIO()
    crop.resize((crop.width * 3, crop.height * 3)).save(buf, "JPEG", quality=94)
    return tuple(line.text.strip() for line in recognize(buf.getvalue(), geometry=geometry))


def _confirm_detail(previous, screen, point):
    """Resolve one OCR substitution away from the header and control."""
    from PIL import ImageChops
    from .video import Frame

    if not all(isinstance(s.frame, Frame) for s in (previous, screen)):
        return False
    geom = _geom(screen)
    status_bar = geom.status_bar_height
    banner_bottom = geom.banner_bottom
    old = [l for l in previous.lines if l.center[1] >= status_bar]
    new = [l for l in screen.lines if l.center[1] >= status_bar]
    if len(old) != len(new):
        return False
    missing = []
    for line in old:
        hits = [other for other in new if _same_line(line, other)]
        if len(hits) > 1:
            return False
        if hits:
            new.remove(hits[0])
        else:
            missing.append(line)
    if len(missing) != 1 or len(new) != 1:
        return False
    a, b = missing[0], new[0]
    if max(abs(x - y) for x, y in zip(a.box, b.box)) > 4:
        return False
    if any(ch.isdigit() for ch in a.text + b.text):
        return False
    left, top, right, bottom = map(round, a.box)
    x, y = point
    bottom_limit = geom.height - 36
    if (
        top < banner_bottom
        or bottom > bottom_limit
        or bottom - top > 100
        or (left - 40 <= x <= right + 40 and top - 40 <= y <= bottom + 40)
    ):
        return False
    box = (max(0, left - 5), top - 5, min(geom.width, right + 5), bottom + 5)
    try:
        before, after = previous.image, screen.image
        diff = ImageChops.difference(before, after)
        body_box = (0, status_bar, geom.width, geom.home_indicator_top)
        if any(high > 16 for _, high in diff.crop(body_box).getextrema()):
            return False
        if any(high > 10 for _, high in diff.crop(box).getextrema()):
            return False
        if before.crop(box).convert("L").getextrema()[1] - before.crop(box).convert("L").getextrema()[0] < 48:
            return False
        first = _read_detail(before, box, geometry=geom)
        return bool(first and all(first) and first == _read_detail(after, box, geometry=geom))
    except Exception:
        return False


def _match_strict(target, screen, previous):
    """The reviewed screen and the live one must agree on every line and pixel region."""
    if previous is None or target.hint is None:
        return Miss("strict_requires_frame_and_point")
    geom = _geom(screen)
    x, y = target.hint
    if target.label:
        tier, hits = find_text_lines(screen, target.label, target.region)
        if (
            tier == "ocr_substring"
            or len(hits) != 1
            or abs(hits[0].center[0] - x) > 6
            or abs(hits[0].center[1] - y) > 6
        ):
            return Miss("guard_changed")
    method = "strict_point"
    area = None
    if not same_content(previous, screen):
        if y >= geom.banner_bottom + 60 and banner_only(previous, screen):
            method, area = "strict_banner", [(0, geom.banner_bottom, geom.width, geom.height)]
        elif target.guard and _confirm_detail(previous, screen, (x, y)):
            method = "strict_detail"
        else:
            return Miss("content_changed")
    pbox = point_box(x, y, geometry=geom)
    if region_p90_diff(previous.frame.thumb, screen.frame.thumb, [pbox], geometry=geom) > 4:
        return Miss("guard_changed")
    if region_p90_diff(previous.frame.thumb, screen.frame.thumb, area, geometry=geom) > 8:
        return Miss("guard_changed")
    ov = overlapping_lines(screen, (x, y))
    return Match((x, y), pbox, method, text=ov[0].text if ov else None)


def _match_visual(target, screen, previous):
    geom = _geom(screen)
    x, y = target.hint
    if target.navigation:
        if previous is None or not target.guard:
            return Miss("guard_changed")
        origin = matching_lines(previous, target.guard)
        old, new = previous.find(target.navigation), screen.find(target.navigation)
        if (
            old
            and new
            and old not in origin
            and all(abs(a - b) <= 8 for a, b in zip(old.center, new.center))
        ):
            ov = overlapping_lines(screen, (x, y))
            return Match((x, y), point_box(x, y, geometry=geom), "navigation", text=ov[0].text if ov else None)
        return Miss("guard_changed")

    if previous is None:
        ov = overlapping_lines(screen, (x, y))
        return Match((x, y), point_box(x, y, geometry=geom), "direct_point", text=ov[0].text if ov else None)

    prev_arr, scale = _frame_gray_array(previous.frame, geometry=geom)
    cur_arr, cur_scale = _frame_gray_array(screen.frame, geometry=geom)

    prev_ov = overlapping_lines(previous, (x, y), pad=4)
    if len(prev_ov) == 1 and len(prev_ov[0].text.strip()) >= 2:
        prev_line = prev_ov[0]
        _, prev_hits = find_text_lines(previous, prev_line.text)
        _, cur_hits = find_text_lines(screen, prev_line.text)
        if len(prev_hits) == 1 and len(cur_hits) == 1:
            cur_line = cur_hits[0]
            rel_x = x - prev_line.center[0]
            rel_y = y - prev_line.center[1]
            nx, ny = clamp_point(cur_line.center[0] + rel_x, cur_line.center[1] + rel_y, geom)
            shifted = (nx - x, ny - y)
            if abs(shifted[0]) > 4 or abs(shifted[1]) > 4:
                return Match((nx, ny), cur_line.box, "ocr_relocated", text=cur_line.text, shifted=shifted)
            if prev_arr is not None and cur_arr is not None and scale == cur_scale:
                tpl, (ox, oy, _, _) = _extract_patch(prev_arr, scale, (x, y))
                ncc, mad, _ = _patch_metrics(tpl, cur_arr[oy : oy + tpl.shape[0], ox : ox + tpl.shape[1]])
                if mad <= 45 or ncc >= 0.75:
                    return Match((nx, ny), cur_line.box, "ocr_static", text=cur_line.text)
            else:
                return Match((nx, ny), cur_line.box, "ocr_static", text=cur_line.text)

    if prev_arr is None or cur_arr is None or scale != cur_scale:
        if (
            region_p90_diff(
                previous.frame.thumb, screen.frame.thumb, [point_box(x, y, 28, 20, geometry=geom)], geometry=geom
            )
            <= 8
        ):
            ov = overlapping_lines(screen, (x, y))
            return Match((x, y), point_box(x, y, geometry=geom), "visual_static", text=ov[0].text if ov else None)
        return Miss("guard_changed")

    tpl, (ox, oy, dx_pt, dy_pt) = _extract_patch(prev_arr, scale, (x, y))
    tpl_std = float(tpl.std())

    def to_match(found_x, found_y, method):
        nx, ny = clamp_point((found_x + dx_pt) * scale, (found_y + dy_pt) * scale, geom)
        ov = overlapping_lines(screen, (nx, ny))
        return Match(
            (nx, ny),
            point_box(nx, ny, geometry=geom),
            method,
            text=ov[0].text if ov else None,
            shifted=(nx - x, ny - y),
        )

    if tpl_std < 6.0:
        cur_patch = cur_arr[oy : oy + tpl.shape[0], ox : ox + tpl.shape[1]]
        _, mad, _ = _patch_metrics(tpl, cur_patch)
        if mad <= 12.0:
            return to_match(ox, oy, "visual_static")
        for shift, method in (
            (_anchor_shift(previous, screen, (x, y), target.near), "visual_anchor_shift"),
            (_layout_shift(previous, screen), "visual_layout_shift"),
        ):
            if shift is None:
                continue
            sx = max(0, min(cur_arr.shape[1] - tpl.shape[1], int(round(ox + shift[0] / scale))))
            sy = max(0, min(cur_arr.shape[0] - tpl.shape[0], int(round(oy + shift[1] / scale))))
            _, smad, _ = _patch_metrics(tpl, cur_arr[sy : sy + tpl.shape[0], sx : sx + tpl.shape[1]])
            if smad <= 12.0:
                return to_match(sx, sy, method)
        return Miss("guard_changed")

    ncc, mad, ratio, fx, fy = _local_patch_search(cur_arr, tpl, (ox, oy), max(2, int(round(6 / scale))))
    if ncc >= 0.84 and mad <= 36.0 and 0.55 <= ratio <= 1.8:
        return to_match(fx, fy, "visual_static")

    for shift, method in (
        (_anchor_shift(previous, screen, (x, y), target.near), "visual_anchor_shift"),
        (_layout_shift(previous, screen), "visual_layout_shift"),
    ):
        if shift is None:
            continue
        sx = max(0, min(cur_arr.shape[1] - tpl.shape[1], int(round(ox + shift[0] / scale))))
        sy = max(0, min(cur_arr.shape[0] - tpl.shape[0], int(round(oy + shift[1] / scale))))
        ncc, mad, ratio, fx, fy = _local_patch_search(
            cur_arr, tpl, (sx, sy), max(3, int(round(10 / scale)))
        )
        if ncc >= 0.80 and mad <= 40.0 and 0.55 <= ratio <= 1.8:
            return to_match(fx, fy, method)

    full = _full_ncc_search(cur_arr, tpl, scale)
    if full is not None:
        best_ncc, second_ncc, mad, ratio, fx, fy = full
        if best_ncc >= 0.86 and best_ncc - second_ncc >= 0.08 and mad <= 38.0 and 0.55 <= ratio <= 1.8:
            return to_match(fx, fy, "visual_patch")

    return (
        _static_neighbor(previous, screen, (x, y))
        or _static_layout(previous, screen, (x, y))
        or Miss("target_moved_or_missing")
    )


def _static_layout(previous, screen, point):
    geom = _geom(screen)
    if overlapping_lines(screen, point) or overlapping_lines(previous, point):
        return None
    prev_map, cur_map = _unique_line_map(previous), _unique_line_map(screen)
    shared = prev_map.keys() & cur_map.keys()
    if len(shared) < 3 or len(shared) < 0.6 * max(len(prev_map), len(cur_map)):
        return None
    for key in shared:
        a, b = prev_map[key].center, cur_map[key].center
        if abs(a[0] - b[0]) > 3 or abs(a[1] - b[1]) > 3:
            return None
    return Match(point, point_box(*point, geometry=geom), "layout_static")


def _static_neighbor(previous, screen, point):
    geom = _geom(screen)
    x, y = point
    prev_map, cur_map = _unique_line_map(previous), _unique_line_map(screen)
    near = sorted(
        (
            (_dist(line.center, point), key, line)
            for key, line in prev_map.items()
            if key in cur_map
            and not (line.box[0] - 4 <= x <= line.box[2] + 4 and line.box[1] - 4 <= y <= line.box[3] + 4)
        ),
        key=lambda item: item[0],
    )
    if not near or near[0][0] > 72:
        return None
    _, key, line = near[0]
    cur = cur_map[key]
    if abs(cur.center[0] - line.center[0]) > 3 or abs(cur.center[1] - line.center[1]) > 3:
        return None
    return Match((x, y), point_box(x, y, geometry=geom), "anchor_static")


def resolve_target(target, screen, previous=None):
    geom = _geom(screen)
    if not _check_guard(target, screen, previous):
        return Miss("guard_changed")
    if target.strict:
        return _match_strict(target, screen, previous)
    if target.label:
        return _match_text(target, screen)
    if target.hint is not None:
        return _match_visual(target, screen, previous)
    if target.near:
        _, hits = find_text_lines(screen, target.near, target.region)
        if not hits:
            return Miss("target_not_found")
        if len(hits) > 1:
            return Miss("ambiguous_target", _candidates(hits))
        px, py = clamp_point(hits[0].center[0] + target.offset[0], hits[0].center[1] + target.offset[1], geom)
        ov = overlapping_lines(screen, (px, py))
        return Match((px, py), point_box(px, py, geometry=geom), "anchor_offset", text=ov[0].text if ov else None)
    return Miss("missing_target")


@dataclass(frozen=True)
class SemanticQuery:
    """Extended semantic selector (Item 13) compatible with ScreenSnapshot."""

    ref: str | None = None
    role: str | None = None
    exact_label: str | None = None
    label: str | None = None
    identifier: str | None = None
    state: dict[str, bool] | None = None
    within: str | None = None
    region: tuple[int, int, int, int] | None = None
    index: int | None = None


@dataclass(frozen=True)
class SemanticMatch:
    control: object
    point: tuple[int, int]
    box: tuple[float, float, float, float]
    method: str
    promoted_from: str | None = None
    re_resolved: bool = False
    evidence: tuple[str, ...] = ()


@dataclass(frozen=True)
class SemanticMiss:
    reason: str
    alternatives: tuple[dict, ...] = ()


def _promote_actionable_ancestor(control, by_ref):
    """If a non-actionable child label matched, promote to its nearest actionable ancestor."""
    if getattr(control, "actionable", False):
        return control, None
    cur_ref = getattr(control, "parent_ref", None)
    visited = {getattr(control, "ref", None)}
    while cur_ref and cur_ref not in visited:
        visited.add(cur_ref)
        parent = by_ref.get(cur_ref)
        if parent is None:
            break
        if getattr(parent, "actionable", False) and getattr(parent, "visible_bounds", None) is not None:
            return parent, getattr(control, "ref", None)
        cur_ref = getattr(parent, "parent_ref", None)
    return control, None


def resolve_semantic_target(
    query: SemanticQuery, snapshot, *, registry=None, geometry: ScreenGeometry | None = None,
    live_tap: bool = False, match_row_title: bool = False,
):
    """Resolve role, exact_label, identifier, state, containment, or short ref on a ScreenSnapshot."""
    from .snapshot import StaleReferenceError

    geom = geometry or getattr(snapshot, "geometry", DEFAULT_GEOMETRY)
    by_ref = snapshot.by_ref()

    if query.ref:
        try:
            if registry is not None:
                ctrl, re_resolved = registry.resolve_ref(query.ref, snapshot)
            else:
                ctrl = snapshot.get(query.ref)
                if ctrl is None:
                    raise StaleReferenceError("stale_reference", f"Reference {query.ref} not found on current snapshot")
                re_resolved = False
        except StaleReferenceError as exc:
            return SemanticMiss(exc.code, tuple(exc.alternatives))
        target_ctrl, promoted = _promote_actionable_ancestor(ctrl, by_ref)
        if target_ctrl.enabled is False:
            return SemanticMiss("target_disabled", (target_ctrl.to_compact_dict(),))
        if target_ctrl.disagreement and not (live_tap and target_ctrl.can_recheck_ax):
            return SemanticMiss("source_disagreement", (target_ctrl.to_compact_dict(),))
        pt = target_ctrl.center
        box = target_ctrl.visible_bounds or target_ctrl.bounds
        if pt is None or box is None:
            return SemanticMiss("target_offscreen", (target_ctrl.to_compact_dict(),))
        evidence = [f"source={target_ctrl.source}", f"ref={target_ctrl.ref}"]
        if promoted:
            evidence.append(f"promoted_from={promoted}")
        if re_resolved:
            evidence.append("re_resolved=true")
        return SemanticMatch(
            control=target_ctrl,
            point=clamp_point(pt[0], pt[1], geom),
            box=box,
            method="semantic_ref",
            promoted_from=promoted,
            re_resolved=re_resolved,
            evidence=tuple(evidence),
        )

    scored: list[tuple[int, object, str | None, list[str]]] = []
    within_fold = query.within.strip().casefold() if query.within else None
    exact_fold = query.exact_label.strip().casefold() if query.exact_label else None
    label_fold = query.label.strip().casefold() if query.label else None
    role_fold = query.role.strip().casefold() if query.role else None
    ident_fold = query.identifier.strip().casefold() if query.identifier else None

    for ctrl in snapshot.controls:
        if ctrl.role == "application":
            continue
        if ctrl.visible is False or ctrl.visible_bounds is None:
            continue
        if query.region is not None:
            rx0, ry0, rx1, ry1 = query.region
            cx, cy = ctrl.center or (-1, -1)
            if not (rx0 <= cx <= rx1 and ry0 <= cy <= ry1):
                continue
        if within_fold:
            ctx = " ".join(
                s for s in (ctrl.sheet_context, ctrl.row_context, ctrl.section_context) if s
            ).casefold()
            if within_fold not in ctx:
                continue
        if query.state:
            state_ok = True
            for k, want in query.state.items():
                actual = getattr(ctrl, k, None)
                if actual is not want:
                    state_ok = False
                    break
            if not state_ok:
                continue

        ev: list[str] = [f"source={ctrl.source}"]
        score = 0
        if ident_fold is not None:
            if not ctrl.identifier or ctrl.identifier.strip().casefold() != ident_fold:
                continue
            score += 10
            ev.append(f"identifier={ctrl.identifier}")
        if role_fold is not None:
            if ctrl.role.casefold() != role_fold:
                continue
            score += 5
            ev.append(f"role={ctrl.role}")
        if exact_fold is not None:
            c_lbl = (ctrl.label or "").strip().casefold()
            if c_lbl == exact_fold:
                score += 8
                ev.append(f"exact_label={ctrl.label}")
            elif (match_row_title and ctrl.source in ("ax", "fused") and ctrl.actionable
                  and ctrl.role in ("button", "link") and not ctrl.external_process
                  and c_lbl and c_lbl.splitlines()[0].strip() == exact_fold):
                # A row may announce its title and metadata on separate lines.
                # Only auto-routed label taps can match the complete first line.
                score += 8
                ev.append("label=ax_row_title")
            else:
                continue
        elif label_fold is not None:
            c_lbl = (ctrl.label or "").strip().casefold()
            if c_lbl == label_fold:
                score += 7
                ev.append("label=exact")
            elif label_fold in c_lbl:
                score += 4
                ev.append("label=substring")
            else:
                continue

        if score == 0:
            continue
        promoted_ctrl, promoted_from = _promote_actionable_ancestor(ctrl, by_ref)
        if promoted_ctrl.actionable:
            score += 2
        if promoted_from:
            ev.append(f"promoted_from={promoted_from}")
        scored.append((score, promoted_ctrl, promoted_from, ev))

    if not scored:
        return SemanticMiss("target_not_found")

    # Deduplicate by promoted control ref, keeping highest score
    best_by_ref: dict[str, tuple[int, object, str | None, list[str]]] = {}
    for item in scored:
        ref = item[1].ref
        if ref not in best_by_ref or item[0] > best_by_ref[ref][0]:
            best_by_ref[ref] = item
    ranked = sorted(best_by_ref.values(), key=lambda x: (-x[0], x[1].visible_bounds[1], x[1].visible_bounds[0]))

    if query.index is not None:
        if not 0 <= query.index < len(ranked):
            return SemanticMiss("index_out_of_range", tuple(r[1].to_compact_dict() for r in ranked[:8]))
        chosen = ranked[query.index]
    elif len(ranked) == 1 or ranked[0][0] > ranked[1][0]:
        chosen = ranked[0]
    else:
        return SemanticMiss(
            "ambiguous_target",
            tuple({**r[1].to_compact_dict(), "score": r[0]} for r in ranked[:8]),
        )

    _, ctrl, promoted_from, ev = chosen
    if ctrl.disagreement and not (live_tap and ctrl.can_recheck_ax):
        return SemanticMiss("source_disagreement", (ctrl.to_compact_dict(),))
    pt = ctrl.center
    box = ctrl.visible_bounds or ctrl.bounds
    if pt is None or box is None:
        return SemanticMiss("target_offscreen", (ctrl.to_compact_dict(),))
    return SemanticMatch(
        control=ctrl,
        point=clamp_point(pt[0], pt[1], geom),
        box=box,
        method="semantic_query",
        promoted_from=promoted_from,
        evidence=tuple(ev),
    )
