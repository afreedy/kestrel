"""Dynamic display geometry for supported iPhone and iPad models.

All spatial calculations (OCR scaling, region slices, HID coordinate mapping,
system gestures, and control boundary checks) derive from ScreenGeometry rather
than hardcoded dimensions.
"""

from dataclasses import dataclass

# Verified iPhone portrait logical dimensions (points) -> supported @pointScale values.
SUPPORTED_PORTRAIT_GEOMETRIES: dict[tuple[int, int], tuple[int, ...]] = {
    (375, 667): (2,),     # iPhone SE (2nd/3rd gen)
    (375, 812): (3,),     # iPhone X, XS, 11 Pro, 12 mini, 13 mini
    (390, 844): (3,),     # iPhone 12, 12 Pro, 13, 13 Pro, 14
    (393, 852): (3,),     # iPhone 14 Pro, 15, 15 Pro, 16
    (402, 874): (3,),     # iPhone 16 Pro, 17 Pro
    (414, 896): (2, 3),   # iPhone XR, 11 (@2x); XS Max, 11 Pro Max (@3x)
    (428, 926): (3,),     # iPhone 12 Pro Max, 13 Pro Max, 14 Plus
    (430, 932): (3,),     # iPhone 14 Pro Max, 15 Plus, 15 Pro Max, 16 Plus
    (440, 956): (3,),     # iPhone 16 Pro Max, 17 Pro Max
}

# Verified iPad portrait logical dimensions (points) -> supported @pointScale values.
SUPPORTED_IPAD_PORTRAIT_GEOMETRIES: dict[tuple[int, int], tuple[int, ...]] = {
    (744, 1133): (2,),    # iPad mini (6th gen, A17 Pro)
    (768, 1024): (2,),    # iPad 9.7", iPad mini 5th gen
    (810, 1080): (2,),    # iPad 10.2" (7th-9th gen)
    (820, 1180): (2,),    # iPad Air 10.9"/11", iPad 10th/11th gen
    (834, 1112): (2,),    # iPad Pro 10.5", iPad Air 3rd gen
    (834, 1194): (2,),    # iPad Pro 11" (1st-4th gen)
    (834, 1210): (2,),    # iPad Pro 11" (M4)
    (1024, 1366): (2,),   # iPad Pro 12.9", iPad Air 13"
    (1032, 1376): (2,),   # iPad Pro 13" (M4)
}

SUPPORTED_DISPLAY_GEOMETRIES: dict[tuple[int, int], tuple[int, ...]] = {
    **SUPPORTED_PORTRAIT_GEOMETRIES,
    **SUPPORTED_IPAD_PORTRAIT_GEOMETRIES,
    **{(h, w): scales for (w, h), scales in SUPPORTED_IPAD_PORTRAIT_GEOMETRIES.items()},
}

MAX_SUPPORTED_WIDTH = max(w for w, _ in SUPPORTED_DISPLAY_GEOMETRIES)
MAX_SUPPORTED_HEIGHT = max(h for _, h in SUPPORTED_DISPLAY_GEOMETRIES)

_VALID_ORIENTATIONS = ("rot0", "rot90", "rot180", "rot270")
_ROT_TO_QUARTER = {name: idx for idx, name in enumerate(_VALID_ORIENTATIONS)}


def is_ipad_geometry(width: int, height: int) -> bool:
    """Return True when (width, height) matches a verified iPad portrait or landscape size."""
    return (min(width, height), max(width, height)) in SUPPORTED_IPAD_PORTRAIT_GEOMETRIES


@dataclass(frozen=True)
class ScreenGeometry:
    """Verified screen dimensions in logical points, native scale, and orientation."""

    width: int
    height: int
    point_scale: int = 3
    orientation: str = "rot0"
    hid_orientation: str = "rot0"

    def __post_init__(self):
        if not (isinstance(self.width, int) and isinstance(self.height, int)):
            raise ValueError("Screen dimensions must be integers")
        if self.width <= 0 or self.height <= 0:
            raise ValueError(f"Expected positive screen geometry, got {self.width} x {self.height}")
        if self.width >= self.height and not is_ipad_geometry(self.width, self.height):
            raise ValueError(f"Expected portrait screen geometry, got {self.width} x {self.height}")
        if self.point_scale not in (2, 3):
            raise ValueError(f"Unsupported point scale: {self.point_scale}")
        if self.orientation not in _VALID_ORIENTATIONS:
            raise ValueError(f"Unsupported display orientation: {self.orientation}")
        if self.hid_orientation not in _VALID_ORIENTATIONS:
            raise ValueError(f"Unsupported HID orientation: {self.hid_orientation}")

    @property
    def is_ipad(self) -> bool:
        return is_ipad_geometry(self.width, self.height)

    @property
    def is_landscape(self) -> bool:
        return self.width > self.height

    @classmethod
    def from_display_info(cls, display: dict) -> "ScreenGeometry":
        """Parse and validate CoreDevice display metadata. Supports iPhone portrait
        and iPad portrait/landscape geometries; refuses inactive or unverified displays."""
        if not isinstance(display, dict):
            raise RuntimeError("Missing display metadata")
        if display.get("backlightState") != "activeOn":
            raise RuntimeError("Display inactive")
        native = display.get("nativeSize")
        raw_scale = display.get("pointScale")
        if (
            not isinstance(native, (list, tuple))
            or len(native) != 2
            or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in native)
            or isinstance(raw_scale, bool)
            or not isinstance(raw_scale, (int, float))
        ):
            raise RuntimeError("Unsupported display metadata")
        if not all(float(v).is_integer() and v > 0 for v in (*native, raw_scale)):
            raise RuntimeError("Unsupported display metadata")
        native_w, native_h = int(native[0]), int(native[1])
        scale = int(raw_scale)
        if scale not in (2, 3):
            raise RuntimeError(f"Unsupported point scale: {scale}")
        if native_w % scale != 0 or native_h % scale != 0:
            raise RuntimeError(f"Non-integral display scaling {native_w} x {native_h} @{scale}x")
        width, height = native_w // scale, native_h // scale
        ori = display.get("currentOrientation")
        if is_ipad_geometry(width, height):
            allowed_scales = SUPPORTED_DISPLAY_GEOMETRIES.get((width, height))
            if not allowed_scales or scale not in allowed_scales:
                raise RuntimeError(
                    f"Unsupported display geometry {width} x {height} @{scale}x"
                )
            if ori not in _VALID_ORIENTATIONS:
                raise RuntimeError(f"Unsupported display orientation: {ori}")
            native_ori = display.get("nativeOrientation", "rot0")
            if native_ori not in _VALID_ORIENTATIONS:
                native_ori = "rot0"
            hid_ori = _VALID_ORIENTATIONS[(_ROT_TO_QUARTER[ori] + _ROT_TO_QUARTER[native_ori]) % 4]
            if ori in ("rot90", "rot270"):
                return cls(width=height, height=width, point_scale=scale, orientation=ori, hid_orientation=hid_ori)
            return cls(width=width, height=height, point_scale=scale, orientation=ori, hid_orientation=hid_ori)
        if ori != "rot0":
            raise RuntimeError("Expected portrait orientation (rot0)")
        allowed_scales = SUPPORTED_PORTRAIT_GEOMETRIES.get((width, height))
        if not allowed_scales or scale not in allowed_scales:
            raise RuntimeError(
                f"Unsupported portrait display geometry {width} x {height} @{scale}x"
            )
        return cls(width=width, height=height, point_scale=scale)

    @classmethod
    def from_pixel_size(cls, pixel_w: int, pixel_h: int) -> "ScreenGeometry":
        """Infer a verified ScreenGeometry from exact logical or native pixels."""
        if pixel_w <= 0 or pixel_h <= 0:
            raise ValueError(f"Unsupported screen geometry {pixel_w} x {pixel_h}")
        if (pixel_w, pixel_h) in SUPPORTED_DISPLAY_GEOMETRIES:
            return cls(pixel_w, pixel_h, SUPPORTED_DISPLAY_GEOMETRIES[(pixel_w, pixel_h)][-1])
        for (w, h), scales in SUPPORTED_DISPLAY_GEOMETRIES.items():
            for s in scales:
                if (w * s, h * s) == (pixel_w, pixel_h):
                    return cls(w, h, s)
        raise ValueError(f"Unsupported screen geometry {pixel_w} x {pixel_h}")

    @classmethod
    def from_dict(cls, data: dict) -> "ScreenGeometry":
        return cls(
            width=int(data["width"]),
            height=int(data["height"]),
            point_scale=int(data.get("point_scale", 3)),
            orientation=str(data.get("orientation", "rot0")),
            hid_orientation=str(data.get("hid_orientation", "rot0")),
        )

    def to_dict(self) -> dict:
        out = {
            "width": self.width,
            "height": self.height,
            "point_scale": self.point_scale,
            "native_size": [self.native_width, self.native_height],
        }
        if self.orientation != "rot0":
            out["orientation"] = self.orientation
        if self.hid_orientation != "rot0":
            out["hid_orientation"] = self.hid_orientation
        return out

    @property
    def size(self) -> tuple[int, int]:
        return (self.width, self.height)

    @property
    def native_width(self) -> int:
        return self.width * self.point_scale

    @property
    def native_height(self) -> int:
        return self.height * self.point_scale

    @property
    def native_size(self) -> tuple[int, int]:
        return (self.native_width, self.native_height)

    @property
    def thumb_size(self) -> tuple[int, int]:
        return (max(1, self.width // 4), max(1, self.height // 4))

    @property
    def half_size(self) -> tuple[int, int]:
        return (max(1, self.width // 2), max(1, self.height // 2))

    @property
    def full_region(self) -> tuple[int, int, int, int]:
        return (0, 0, self.width, self.height)

    @property
    def status_bar_height(self) -> int:
        if self.is_ipad:
            return 28
        return round(self.height * 56 / 956)

    @property
    def banner_bottom(self) -> int:
        if self.is_ipad:
            return min(180, round(self.height * 0.18))
        return round(self.height * 200 / 956)

    @property
    def search_band_bottom(self) -> int:
        if self.is_ipad:
            return min(160, round(self.height * 0.16))
        return round(self.height * 190 / 956)

    @property
    def home_indicator_top(self) -> int:
        return self.height - 16

    @property
    def home_indicator_bar(self) -> tuple[int, int, int, int]:
        if self.is_ipad:
            span = min(315, round(self.width * 0.30))
            left = (self.width - span) // 2
            return (left, self.height - 12, left + span, self.height - 8)
        return (
            round(self.width * 146 / 440),
            self.height - 12,
            round(self.width * 294 / 440),
            self.height - 8,
        )

    @property
    def home_indicator_mask(self) -> tuple[int, int, int, int]:
        if self.is_ipad:
            span = min(335, round(self.width * 0.32))
            left = (self.width - span) // 2
            return (left, self.height - 14, left + span, self.height - 8)
        return (
            round(self.width * 140 / 440),
            self.height - 14,
            round(self.width * 300 / 440),
            self.height - 8,
        )

    @property
    def regions(self) -> dict[str, tuple[int, int, int, int]]:
        return {
            "top": (0, 0, self.width, round(self.height * 320 / 956)),
            "middle": (0, round(self.height * 260 / 956), self.width, round(self.height * 700 / 956)),
            "bottom": (0, round(self.height * 640 / 956), self.width, self.height),
        }

    @property
    def swipe_paths(self) -> dict[str, tuple[int, int, int, int]]:
        cx = self.width // 2
        cy = round(self.height * 480 / 956)
        y_hi = round(self.height * 360 / 956)
        y_lo = round(self.height * 600 / 956)
        x_lo = round(self.width * 70 / 440)
        x_hi = round(self.width * 370 / 440)
        return {
            "up": (cx, y_lo, cx, y_hi),
            "down": (cx, y_hi, cx, y_lo),
            "left": (x_hi, cy, x_lo, cy),
            "right": (x_lo, cy, x_hi, cy),
        }

    @property
    def swipe_delta(self) -> dict[str, tuple[int, int]]:
        dy = round(self.height * 240 / 956)
        dx = round(self.width * 300 / 440)
        return {"up": (0, -dy), "down": (0, dy), "left": (-dx, 0), "right": (dx, 0)}

    @property
    def system_swipes(self) -> dict[str, tuple[tuple[int, int], tuple[int, int], float, float]]:
        if self.is_ipad:
            return {
                "control_center": (
                    (self.width - 30, 1),
                    (self.width - 30, round(self.height * 0.38)),
                    0.3,
                    0.0,
                ),
                "notifications": (
                    (self.width // 2, 1),
                    (self.width // 2, round(self.height * 0.45)),
                    0.3,
                    0.0,
                ),
                "spotlight": (
                    (self.width // 2, round(self.height * 0.35)),
                    (self.width // 2, round(self.height * 0.60)),
                    0.3,
                    0.0,
                ),
            }
        return {
            "control_center": (
                (self.width - 20, 1),
                (self.width - 20, round(self.height * 450 / 956)),
                0.3,
                0.0,
            ),
            "notifications": (
                (round(self.width * 70 / 440), 1),
                (round(self.width * 70 / 440), round(self.height * 600 / 956)),
                0.3,
                0.0,
            ),
            "spotlight": (
                (self.width // 2, round(self.height * 380 / 956)),
                (self.width // 2, round(self.height * 640 / 956)),
                0.3,
                0.0,
            ),
        }

    @property
    def back_slot(self) -> tuple[int, int, int, int]:
        if self.is_ipad:
            return (0, 28, min(140, round(self.width * 0.14)), 100)
        return (
            0,
            max(40, self.status_bar_height - 1),
            round(self.width * 80 / 440),
            round(self.height * 125 / 956),
        )

    @property
    def default_back_y(self) -> int:
        return round(self.height * 475 / 956)

    def back_edge_x(self) -> int:
        return round(self.width * 310 / 440)

    def matches_aspect(self, pixel_w: int, pixel_h: int) -> bool:
        if pixel_w <= 0 or pixel_h <= 0:
            return False
        if (pixel_w >= pixel_h) != (self.width >= self.height):
            return False
        return abs(pixel_w * self.height / pixel_h - self.width) <= 1.5

    def matches_usb_frame(self, pixel_w: int, pixel_h: int) -> bool:
        if self.width >= self.height:
            return pixel_w == self.width and abs(pixel_h - self.height) <= 1
        return pixel_h == self.height and abs(pixel_w - self.width) <= 1

    def to_hid(self, x: float, y: float) -> tuple[int, int]:
        if not (0 <= x < self.width and 0 <= y < self.height):
            raise ValueError(f"Point ({x}, {y}) outside display {self.width} x {self.height}")
        fx, fy = x / self.width, y / self.height
        if self.hid_orientation == "rot90":
            fx, fy = fy, 1.0 - fx
        elif self.hid_orientation == "rot180":
            fx, fy = 1.0 - fx, 1.0 - fy
        elif self.hid_orientation == "rot270":
            fx, fy = 1.0 - fy, fx
        return int(fx * 65535), int(fy * 65535)

    def to_panel(self, point: tuple[float, float]) -> tuple[float, float]:
        """An upright point in the touch panel's own frame, in points. iOS hit-tests there
        whichever way an iPad is held."""
        x, y = point
        if self.hid_orientation == "rot90":
            return (y, self.width - x)
        if self.hid_orientation == "rot180":
            return (self.width - x, self.height - y)
        if self.hid_orientation == "rot270":
            return (self.height - y, x)
        return (x, y)

    def from_panel(self, point: tuple[float, float]) -> tuple[float, float]:
        """The reverse of `to_panel`."""
        x, y = point
        if self.hid_orientation == "rot90":
            return (self.width - y, x)
        if self.hid_orientation == "rot180":
            return (self.width - x, self.height - y)
        if self.hid_orientation == "rot270":
            return (y, self.height - x)
        return (x, y)

    def rect_from_panel(self, rect: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
        x, y, w, h = rect
        ax, ay = self.from_panel((x, y))
        bx, by = self.from_panel((x + w, y + h))
        return (min(ax, bx), min(ay, by), abs(bx - ax), abs(by - ay))

    @property
    def panel_width(self) -> int:
        return self.height if self.hid_orientation in ("rot90", "rot270") else self.width

    def clamp_point(self, x: float, y: float) -> tuple[int, int]:
        return (
            max(0, min(self.width - 1, int(round(x)))),
            max(0, min(self.height - 1, int(round(y)))),
        )

    def contains_point(self, x: float, y: float, margin: int = 0) -> bool:
        return margin <= x <= self.width - margin and margin <= y <= self.height - margin

    def contains_box(self, box: tuple[int, int, int, int] | list[int]) -> bool:
        left, top, right, bottom = box
        return 0 <= left < right <= self.width and 0 <= top < bottom <= self.height


DEFAULT_GEOMETRY = ScreenGeometry(width=440, height=956, point_scale=3)


def resolve_geometry(obj, fallback: ScreenGeometry = DEFAULT_GEOMETRY) -> ScreenGeometry:
    """Return `obj.geometry` when it is a real ScreenGeometry, else `fallback`."""
    g = getattr(obj, "geometry", None)
    return g if isinstance(g, ScreenGeometry) else fallback
