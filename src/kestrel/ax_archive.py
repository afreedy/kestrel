"""Bounded pure-Python NSKeyedArchiver codec for Apple's remoteAXService.

Decodes incoming device archives iteratively without instantiating any
Objective-C classes and encodes read-only AXPTranslatorRequest payloads.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import plistlib
import re
import secrets
from typing import Any

MAX_ARCHIVE_BYTES = 20 * 1024 * 1024
MAX_ARCHIVE_OBJECTS = 262_144
MAX_ARCHIVE_DEPTH = 200
MAX_DECODE_STEPS = 500_000
MAX_NESTED_LAYERS = 4

_FLOAT_RE = re.compile(r"[-+]?(?:\d+(?:\.\d+)?(?:[eE][-+]?\d+)?|inf|nan)", re.I)


class AXArchiveError(ValueError):
    """Structured error raised when an AX archive is malformed or exceeds bounds."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class AXRect:
    x: float
    y: float
    width: float
    height: float

    def as_tuple(self) -> tuple[float, float, float, float]:
        return (self.x, self.y, self.width, self.height)

    def as_box(self) -> tuple[float, float, float, float]:
        return (self.x, self.y, self.x + self.width, self.y + self.height)

    def center(self) -> tuple[float, float]:
        return (self.x + self.width / 2.0, self.y + self.height / 2.0)

    def area(self) -> float:
        return max(0.0, self.width) * max(0.0, self.height)

    def intersection(self, other: AXRect) -> AXRect | None:
        x0 = max(self.x, other.x)
        y0 = max(self.y, other.y)
        x1 = min(self.x + self.width, other.x + other.width)
        y1 = min(self.y + self.height, other.y + other.height)
        if x1 <= x0 or y1 <= y0:
            return None
        return AXRect(x0, y0, x1 - x0, y1 - y0)

    def to_dict(self) -> dict[str, float]:
        return {
            "x": round(self.x, 1),
            "y": round(self.y, 1),
            "width": round(self.width, 1),
            "height": round(self.height, 1),
        }


@dataclass(frozen=True)
class AXPoint:
    x: float
    y: float

    def as_tuple(self) -> tuple[float, float]:
        return (self.x, self.y)


@dataclass(frozen=True)
class AXTranslationObject:
    pid: int
    object_id: int
    is_application: bool = False
    did_populate_app_info: bool = True
    raw_element_data: bytes | None = None
    bridge_delegate_token: Any = None

    @property
    def key(self) -> tuple[int, int]:
        return (self.pid, self.object_id)

    def to_wire_dict(self) -> dict[str, Any]:
        return {
            "pid": self.pid,
            "objectID": self.object_id,
            "isApplicationElement": self.is_application,
            "didPopuldateAppInfo": self.did_populate_app_info,
            "rawElementData": self.raw_element_data,
            "bridgeDelegateToken": self.bridge_delegate_token,
        }


@dataclass(frozen=True)
class AXObject:
    """Inert representation of an archived Objective-C object."""

    class_name: str
    fields: dict[str, Any]

    def get(self, key: str, default: Any = None) -> Any:
        return self.fields.get(key, default)


def looks_like_bplist(data: Any) -> bool:
    return isinstance(data, (bytes, bytearray, memoryview)) and bytes(data[:8]) == b"bplist00"


def parse_rect_string(text: str) -> AXRect | None:
    """Parse Foundation NSStringFromCGRect (`{{x, y}, {w, h}}`). Returns None for CGRectNull."""
    if not isinstance(text, str):
        return None
    nums = [float(tok) for tok in _FLOAT_RE.findall(text)]
    if len(nums) != 4:
        return None
    if nums == [math.inf, math.inf, 0.0, 0.0]:
        return None
    if not all(math.isfinite(n) for n in nums):
        return None
    return AXRect(nums[0], nums[1], nums[2], nums[3])


def parse_point_string(text: str) -> AXPoint | None:
    """Parse Foundation NSStringFromCGPoint (`{x, y}`)."""
    if not isinstance(text, str):
        return None
    nums = [float(tok) for tok in _FLOAT_RE.findall(text)]
    if len(nums) != 2 or not all(math.isfinite(n) for n in nums):
        return None
    return AXPoint(nums[0], nums[1])


def extract_translation_object(value: Any) -> AXTranslationObject | None:
    if isinstance(value, AXTranslationObject):
        return value
    if isinstance(value, AXObject) and value.class_name == "AXPTranslationObject":
        fields = value.fields
    elif isinstance(value, dict) and (
        value.get("$class") == "AXPTranslationObject"
        or value.get("class") == "AXPTranslationObject"
        or ("pid" in value and "objectID" in value)
    ):
        fields = value
    else:
        return None
    pid = fields.get("pid")
    oid = fields.get("objectID")
    if isinstance(pid, bool) or not isinstance(pid, int):
        return None
    if isinstance(oid, bool) or not isinstance(oid, int):
        return None
    raw_data = fields.get("rawElementData")
    if raw_data is not None and not isinstance(raw_data, (bytes, bytearray)):
        raw_data = None
    return AXTranslationObject(
        pid=pid,
        object_id=oid,
        is_application=bool(fields.get("isApplicationElement", False)),
        did_populate_app_info=bool(fields.get("didPopuldateAppInfo", True)),
        raw_element_data=bytes(raw_data) if raw_data is not None else None,
        bridge_delegate_token=fields.get("bridgeDelegateToken"),
    )


def _decode_single_archive(
    data: bytes,
    *,
    max_bytes: int,
    max_objects: int,
    max_depth: int,
    max_steps: int,
    strict_cycles: bool,
) -> tuple[Any, int]:
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise AXArchiveError("malformed", "AX payload is not bytes")
    raw = bytes(data)
    if len(raw) > max_bytes:
        raise AXArchiveError("size_limit", f"AX archive exceeds {max_bytes} bytes")
    if not raw.startswith(b"bplist00"):
        raise AXArchiveError("malformed", "AX payload is not a binary plist")
    try:
        archive = plistlib.loads(raw)
    except Exception as exc:
        raise AXArchiveError("malformed", f"Invalid AX plist: {exc}") from exc

    if not isinstance(archive, dict) or archive.get("$archiver") != "NSKeyedArchiver":
        raise AXArchiveError("malformed", "Archive is not an NSKeyedArchiver payload")
    objects = archive.get("$objects")
    if not isinstance(objects, list) or not objects or len(objects) > max_objects:
        raise AXArchiveError("size_limit", "Invalid or oversized AX $objects table")
    top = archive.get("$top")
    if not isinstance(top, dict) or not top:
        raise AXArchiveError("malformed", "AX archive missing $top root")
    root_uid = top.get("root", next(iter(top.values())))

    memo: dict[int, Any] = {0: None}
    visiting: set[int] = set()
    pending: list[tuple[str, Any, int]] = [("value", root_uid, 0)]
    values: list[Any] = []
    steps = 0
    cycles_cut = 0

    while pending:
        op, payload, depth = pending.pop()
        steps += 1
        if steps > max_steps:
            raise AXArchiveError("work_limit", f"AX archive exceeded {max_steps} decode steps")
        if depth > max_depth:
            raise AXArchiveError("depth_limit", f"AX archive exceeded depth {max_depth}")

        if op == "finish_uid":
            visiting.discard(payload)
            memo[payload] = values[-1]
            continue

        if op == "finish_list":
            count = payload
            items = values[-count:] if count else []
            if count:
                del values[-count:]
            values.append(items)
            continue

        if op == "finish_dict":
            keys = payload
            count = len(keys)
            decoded_vals = values[-count:] if count else []
            if count:
                del values[-count:]
            fields = dict(zip(keys, decoded_vals))
            class_info = fields.pop("$class", None)
            class_name = ""
            if isinstance(class_info, dict):
                class_name = str(class_info.get("$classname") or "")
            elif isinstance(class_info, AXObject):
                class_name = str(class_info.fields.get("$classname") or "")
            elif class_info is not None:
                raise AXArchiveError("malformed", "Invalid AX $class descriptor")

            if class_name in (
                "NSArray",
                "NSMutableArray",
                "NSSet",
                "NSMutableSet",
                "NSOrderedSet",
                "NSMutableOrderedSet",
            ):
                arr = fields.get("NS.objects")
                values.append(arr if isinstance(arr, list) else [])
            elif class_name in ("NSDictionary", "NSMutableDictionary") or "NS.keys" in fields:
                klist = fields.get("NS.keys")
                vlist = fields.get("NS.objects")
                if not isinstance(klist, list) or not isinstance(vlist, list) or len(klist) != len(vlist):
                    raise AXArchiveError("malformed", "AX dictionary NS.keys/NS.objects mismatch")
                out_dict: dict[Any, Any] = {}
                for k, v in zip(klist, vlist):
                    try:
                        hash(k)
                        out_dict[k] = v
                    except TypeError:
                        out_dict[str(k)] = v
                values.append(out_dict)
            elif class_name in ("NSString", "NSMutableString"):
                if isinstance(fields.get("NS.string"), str):
                    values.append(fields["NS.string"])
                elif isinstance(fields.get("NS.bytes"), (bytes, bytearray)):
                    values.append(bytes(fields["NS.bytes"]).decode("utf-8", errors="replace"))
                else:
                    values.append("")
            elif class_name in ("NSAttributedString", "NSMutableAttributedString"):
                s = fields.get("NSString", fields.get("NS.string"))
                values.append(s if isinstance(s, str) else "")
            elif class_name in ("NSData", "NSMutableData"):
                raw_bytes = fields.get("NS.data", b"")
                values.append(bytes(raw_bytes) if isinstance(raw_bytes, (bytes, bytearray)) else b"")
            elif class_name == "NSValue":
                if "NS.rectval" in fields and isinstance(fields["NS.rectval"], str):
                    rect = parse_rect_string(fields["NS.rectval"])
                    values.append(rect if rect is not None else {"unavailable": "CGRectNull"})
                elif "NS.pointval" in fields and isinstance(fields["NS.pointval"], str):
                    pt = parse_point_string(fields["NS.pointval"])
                    values.append(pt if pt is not None else AXObject(class_name, fields))
                else:
                    values.append(AXObject(class_name, fields))
            elif class_name == "AXPTranslationObject":
                tok = extract_translation_object(fields)
                values.append(tok if tok is not None else AXObject(class_name, fields))
            elif class_name:
                values.append(AXObject(class_name, fields))
            else:
                values.append(fields)
            continue

        # op == "value"
        if isinstance(payload, plistlib.UID):
            idx = payload.data
            if idx in memo:
                values.append(memo[idx])
                continue
            if not 0 <= idx < len(objects):
                raise AXArchiveError("malformed", f"AX UID {idx} out of range")
            if idx in visiting:
                if strict_cycles:
                    raise AXArchiveError("cycle", f"Cyclic AX UID reference {idx}")
                cycles_cut += 1
                values.append(None)
                continue
            visiting.add(idx)
            pending.append(("finish_uid", idx, depth))
            pending.append(("value", objects[idx], depth + 1))
        elif isinstance(payload, list):
            pending.append(("finish_list", len(payload), depth))
            for item in reversed(payload):
                pending.append(("value", item, depth + 1))
        elif isinstance(payload, dict):
            keys = list(payload.keys())
            pending.append(("finish_dict", keys, depth))
            for val in reversed(list(payload.values())):
                pending.append(("value", val, depth + 1))
        else:
            values.append(payload)

    if len(values) != 1:
        raise AXArchiveError("malformed", "AX archive stack imbalance")
    return values[0], cycles_cut


def decode_archive(
    data: bytes,
    *,
    max_bytes: int = MAX_ARCHIVE_BYTES,
    max_objects: int = MAX_ARCHIVE_OBJECTS,
    max_depth: int = MAX_ARCHIVE_DEPTH,
    max_steps: int = MAX_DECODE_STEPS,
    strict_cycles: bool = False,
) -> Any:
    """Decode an AX keyed archive, peeling nested NSData bplist layers safely."""
    current, _ = _decode_single_archive(
        data,
        max_bytes=max_bytes,
        max_objects=max_objects,
        max_depth=max_depth,
        max_steps=max_steps,
        strict_cycles=strict_cycles,
    )
    for _ in range(MAX_NESTED_LAYERS):
        if looks_like_bplist(current):
            current, _ = _decode_single_archive(
                bytes(current),
                max_bytes=max_bytes,
                max_objects=max_objects,
                max_depth=max_depth,
                max_steps=max_steps,
                strict_cycles=strict_cycles,
            )
        else:
            return current
    raise AXArchiveError("depth_limit", "AX payload exceeded nested archive layer limit")


def encode_request(
    request_type: int,
    parameters: dict[str, Any] | None = None,
    *,
    translation: AXTranslationObject | None = None,
    attribute_type: int = 0,
    client_type: int = 0,
    wrap_nsdata: bool = False,
) -> bytes:
    """Encode a read-only AXPTranslatorRequest binary keyed archive.

    Supported read-only request types:
      1: application element by pid (`{"pid": int}`)
      2: single attribute or AXUserTestingSnapshot (`attribute_type=52`)
      5: batch attributes (`{"attributes": [int, ...]}`)
      6: point hit-test (`{"point": (x, y), "displayId": 0}`)
    """
    if request_type not in (1, 2, 5, 6):
        raise ValueError(f"Unsupported or non-read-only AX request_type: {request_type}")
    if request_type == 2 and translation is None:
        raise ValueError("AX request_type=2 requires a translation object")

    objects: list[Any] = ["$null"]
    classes: dict[str, plistlib.UID] = {}

    def add(obj: Any) -> plistlib.UID:
        objects.append(obj)
        return plistlib.UID(len(objects) - 1)

    def cls(name: str, chain: tuple[str, ...] | None = None) -> plistlib.UID:
        if name not in classes:
            hierarchy = list(chain) if chain is not None else [name, "NSObject"]
            classes[name] = add({"$classname": name, "$classes": hierarchy})
        return classes[name]

    def encode_val(val: Any) -> plistlib.UID:
        if val is None:
            return plistlib.UID(0)
        if isinstance(val, dict):
            return add(
                {
                    "NS.keys": [encode_val(k) for k in val.keys()],
                    "NS.objects": [encode_val(v) for v in val.values()],
                    "$class": cls("NSDictionary"),
                }
            )
        if isinstance(val, (list, tuple)):
            return add(
                {
                    "NS.objects": [encode_val(v) for v in val],
                    "$class": cls("NSArray"),
                }
            )
        return add(val)

    def encode_token(tok: AXTranslationObject) -> plistlib.UID:
        return add(
            {
                "pid": tok.pid,
                "objectID": encode_val(tok.object_id),
                "isApplicationElement": bool(tok.is_application),
                "didPopuldateAppInfo": bool(tok.did_populate_app_info),
                "rawElementData": encode_val(tok.raw_element_data),
                "bridgeDelegateToken": encode_val(tok.bridge_delegate_token),
                "$class": cls("AXPTranslationObject"),
            }
        )

    if request_type == 6:
        if not parameters or "point" not in parameters:
            raise ValueError("AX hit-test request requires parameters['point']")
        px, py = parameters["point"]
        display_id = int(parameters.get("displayId", 0))
        point_val = add(
            {
                "NS.pointval": encode_val(f"{{{float(px)}, {float(py)}}}"),
                "NS.special": 1,
                "$class": cls("NSValue"),
            }
        )
        params_uid = add(
            {
                "NS.keys": [encode_val("point"), encode_val("displayId")],
                "NS.objects": [point_val, encode_val(display_id)],
                "$class": cls("NSDictionary"),
            }
        )
        tok = translation or AXTranslationObject(
            pid=0,
            object_id=secrets.randbits(64) or 1,
            is_application=False,
            did_populate_app_info=False,
        )
        if translation is not None:
            tok = AXTranslationObject(
                pid=0,
                object_id=translation.object_id,
                is_application=False,
                did_populate_app_info=True,
            )
        token_uid = encode_token(tok)
    else:
        params_uid = encode_val(parameters) if parameters is not None else plistlib.UID(0)
        token_uid = encode_token(translation) if translation is not None else plistlib.UID(0)

    root_uid = add(
        {
            "requestType": request_type,
            "clientType": int(client_type),
            "actionType": 0,
            "attributeType": int(attribute_type),
            "translation": token_uid,
            "parameters": params_uid,
            "$class": cls("AXPTranslatorRequest"),
        }
    )
    inner = plistlib.dumps(
        {
            "$version": 100_000,
            "$archiver": "NSKeyedArchiver",
            "$top": {"root": root_uid},
            "$objects": objects,
        },
        fmt=plistlib.FMT_BINARY,
        sort_keys=False,
    )
    if not wrap_nsdata:
        return inner

    outer_objects: list[Any] = [
        "$null",
        {"NS.data": inner, "$class": plistlib.UID(2)},
        {"$classname": "NSMutableData", "$classes": ["NSMutableData", "NSData", "NSObject"]},
    ]
    return plistlib.dumps(
        {
            "$version": 100_000,
            "$archiver": "NSKeyedArchiver",
            "$top": {"root": plistlib.UID(1)},
            "$objects": outer_objects,
        },
        fmt=plistlib.FMT_BINARY,
        sort_keys=False,
    )
