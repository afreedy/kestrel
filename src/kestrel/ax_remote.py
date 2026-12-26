"""Read-only direct accessibility reader over com.apple.accessibility.axAuditDaemon.remoteAXService.

Supports three complementary read paths on Kestrel's existing paired RSD tunnel
without installing an iPhone runner or altering Kestrel's HID input owner:

  A. Explicit bounded native subtree snapshot (requestType=2, attribute=52).
  B. Targeted attribute query and frontmost hit-test (requestType=5 & 6).
  C. Subscribed two-pass dump (clientNeedsAccessibility: True) with strict
     freshness and request-generation checks.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from dataclasses import dataclass, field, replace
import time
from typing import Any, Literal

from .ax_archive import (
    AXArchiveError,
    AXObject,
    AXPoint,
    AXRect,
    AXTranslationObject,
    decode_archive,
    encode_request,
    extract_translation_object,
)
from .geometry import ScreenGeometry

# Closing a subscribed connection leaves packets in flight, and the library warns with each
# whole packet, which carries screen text and whatever was just typed.
logging.getLogger("pymobiledevice3.dtx").setLevel(logging.ERROR)

REMOTE_AX_SERVICE = "com.apple.accessibility.axAuditDaemon.remoteAXService"

# AXP attribute IDs (requestType=5 / subscribed dumps).
ATTR_ACTIVATION_POINT = 1
ATTR_LABEL = 3
ATTR_CHILDREN = 8
ATTR_VISIBLE_CHILDREN = 9
ATTR_CUSTOM_ACTIONS = 13
ATTR_FRAME = 21
ATTR_HINT = 23
ATTR_IDENTIFIER = 25
ATTR_IS_ELEMENT = 26
ATTR_ENABLED = 27
ATTR_FOCUSED = 28
ATTR_SELECTED = 30
ATTR_VISIBLE = 32
ATTR_LABEL_PLAIN = 33
ATTR_PARENT = 41
ATTR_PLACEHOLDER = 42
ATTR_ROLE = 45
ATTR_ROLE_DESCRIPTION = 46
ATTR_SUBROLE = 51
ATTR_SNAPSHOT = 52
ATTR_VALUE = 53
ATTR_ELEMENT_TOKEN = 60
ATTR_TRAITS = 77
ATTR_HITTABLE = 124
ATTR_ORIENTATION = 129

# Native UIAccessibilitySnapshot attribute IDs (requestType=2, attribute=52).
NATIVE_LABEL = 2001
NATIVE_HINT = 2002
NATIVE_FRAME = 2003
NATIVE_TRAITS = 2004
NATIVE_VALUE = 2006
NATIVE_VISIBLE = 2025
NATIVE_FIRST_RESPONDER = 3002
NATIVE_BUNDLE_ID = 3003
NATIVE_CLASS_NAME = 5003
NATIVE_PROCESS_NAME = 5004
NATIVE_IDENTIFIER = 5019

SNAPSHOT_ATTRS = [
    NATIVE_LABEL,
    NATIVE_HINT,
    NATIVE_FRAME,
    NATIVE_TRAITS,
    NATIVE_IDENTIFIER,
    NATIVE_VALUE,
    NATIVE_VISIBLE,
    NATIVE_CLASS_NAME,
    NATIVE_PROCESS_NAME,
    NATIVE_BUNDLE_ID,
]

SNAPSHOT_OPTIONS = {
    "attributes": SNAPSHOT_ATTRS,
    "maxDepth": 24,
    "maxChildren": 128,
    "maxArrayCount": 128,
    "traverseFromParentsToChildren": True,
    "snapshotKeyHonorModalViews": False,
}

STATE_ATTRS = [
    ATTR_ACTIVATION_POINT,
    ATTR_FRAME,
    ATTR_IDENTIFIER,
    ATTR_ENABLED,
    ATTR_FOCUSED,
    ATTR_SELECTED,
    ATTR_VISIBLE,
    ATTR_LABEL_PLAIN,
    ATTR_PLACEHOLDER,
    ATTR_ROLE,
    ATTR_ROLE_DESCRIPTION,
    ATTR_VALUE,
    ATTR_ELEMENT_TOKEN,
    ATTR_TRAITS,
    ATTR_HITTABLE,
]

_SNAPSHOT_ELEMENT = "UIAccessibilitySnapshotKeyElement"
_SNAPSHOT_CHILDREN = "UIAccessibilitySnapshotKeyChildren"
_SNAPSHOT_CHILD_COUNT = "UIAccessibilitySnapshotKeyChildrenCount"
_SNAPSHOT_ATTRS_KEY = "UIAccessibilitySnapshotKeyAttributes"

MAX_NODES = 1024
MAX_DEPTH = 48
MAX_RECORDS = 32_768
MAX_PACKET_BYTES = 20 * 1024 * 1024
MAX_SESSION_BYTES = 120 * 1024 * 1024
MAX_UNSOLICITED = 256
SUBSCRIBED_MIN_ANSWER_S = 0.65

# UIAccessibilityTraits bits (public + observed private bits).
TRAIT_BITS: tuple[tuple[int, str], ...] = (
    (1 << 0, "button"),
    (1 << 1, "link"),
    (1 << 2, "image"),
    (1 << 3, "selected"),
    (1 << 4, "plays_sound"),
    (1 << 5, "keyboard_key"),
    (1 << 6, "static_text"),
    (1 << 7, "summary"),
    (1 << 8, "not_enabled"),
    (1 << 9, "updates_frequently"),
    (1 << 10, "search_field"),
    (1 << 11, "starts_media"),
    (1 << 12, "adjustable"),
    (1 << 13, "direct_interaction"),
    (1 << 14, "causes_page_turn"),
    (1 << 15, "tab_bar"),
    (1 << 16, "header"),
    (1 << 18, "text_entry"),
    (1 << 21, "editing"),
    (1 << 24, "secure_text"),
    (1 << 27, "back_button"),
    (1 << 28, "tab_button"),
    (1 << 53, "toggle"),
)

_TRAIT_NOT_ENABLED = 1 << 8
_TRAIT_SELECTED = 1 << 3
_TRAIT_SEARCH_FIELD = 1 << 10
_TRAIT_TEXT_ENTRY = 1 << 18
_TRAIT_EDITING = 1 << 21
_TRAIT_SECURE_TEXT = 1 << 24
_TRAIT_TOGGLE = 1 << 53
_TRAIT_KEYBOARD_KEY = 1 << 5
_TRAIT_TAB_BUTTON = 1 << 28
_TRAIT_ADJUSTABLE = 1 << 12
_TRAIT_LINK = 1 << 1
_TRAIT_BUTTON = 1 << 0
_TRAIT_HEADER = 1 << 16
_TRAIT_IMAGE = 1 << 2
_TRAIT_STATIC_TEXT = 1 << 6
_TRAIT_TAB_BAR = 1 << 15

ROLE_NAMES: dict[int, str] = {
    1: "application",
    2: "button",
    3: "switch",
    4: "generic",
    5: "group",
    6: "header",
    7: "image",
    8: "link",
    9: "radio",
    10: "scroll_area",
    11: "scroll_bar",
    12: "tab_bar",
    13: "slider",
    14: "text",
    15: "text_field",
    16: "web_area",
    17: "text_area",
    18: "splitter",
    19: "popup_button",
    20: "sheet",
    21: "grid",
    22: "incrementor",
}

ProbeStatus = Literal["available", "missing", "unsupported", "timed_out", "malformed", "error"]


class RemoteAXError(RuntimeError):
    """Structured error from remoteAXService with a machine-readable status code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def decode_traits(bits: int | None) -> tuple[str, ...]:
    if bits is None or isinstance(bits, bool) or not isinstance(bits, int) or bits <= 0:
        return ()
    return tuple(name for mask, name in TRAIT_BITS if bits & mask)


def resolve_role(
    role_code: int | str | None,
    traits_raw: int | None,
    *,
    is_application: bool = False,
    has_text: bool = False,
) -> tuple[str, bool]:
    """Return `(role, inferred)` distinguishing explicit role/traits from fallback inference."""
    if is_application or role_code == 1:
        return "application", False
    bits = traits_raw if isinstance(traits_raw, int) and not isinstance(traits_raw, bool) else 0
    if bits & _TRAIT_SECURE_TEXT:
        return "secure_text_field", False
    if bits & _TRAIT_SEARCH_FIELD:
        return "search_field", False
    if bits & _TRAIT_TEXT_ENTRY:
        return "text_field", False
    if (bits & _TRAIT_TOGGLE) or role_code == 3:
        return "switch", False
    if bits & _TRAIT_KEYBOARD_KEY:
        return "key", False
    if bits & _TRAIT_TAB_BUTTON:
        return "tab", False
    if bits & _TRAIT_ADJUSTABLE:
        return "adjustable", False
    if bits & _TRAIT_LINK:
        return "link", False
    if (bits & _TRAIT_BUTTON) or role_code == 2:
        return "button", False
    if (bits & _TRAIT_HEADER) or role_code == 6:
        return "header", False
    if (bits & _TRAIT_IMAGE) or role_code == 7:
        return "image", False
    if (bits & _TRAIT_STATIC_TEXT) or role_code == 14:
        return "text", False
    if (bits & _TRAIT_TAB_BAR) or role_code == 12:
        return "tab_bar", False
    if isinstance(role_code, int) and role_code in ROLE_NAMES:
        return ROLE_NAMES[role_code], False
    if isinstance(role_code, str) and role_code.strip():
        return role_code.strip(), False
    return ("text" if has_text else "other"), True


def _clean_text(value: Any, *, preserve_empty: bool = False) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        if preserve_empty:
            return value
        stripped = value.strip()
        return stripped if stripped else None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return None


def _opt_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    return None


def _extract_rect(value: Any) -> tuple[float, float, float, float] | None:
    if isinstance(value, AXRect):
        return value.as_tuple()
    return None


def _extract_point(value: Any) -> tuple[float, float] | None:
    if isinstance(value, AXPoint):
        return value.as_tuple()
    return None


def _extract_element_token(value: Any) -> bytes | None:
    if isinstance(value, AXObject):
        raw = value.get("ElementData")
        if isinstance(raw, (bytes, bytearray)) and raw:
            return bytes(raw)
    elif isinstance(value, dict):
        raw = value.get("ElementData")
        if isinstance(raw, (bytes, bytearray)) and raw:
            return bytes(raw)
    elif isinstance(value, (bytes, bytearray)) and value:
        return bytes(value)
    return None


@dataclass(frozen=True)
class AXAppInfo:
    pid: int
    name: str | None = None
    bundle_id: str | None = None
    root_object_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"pid": self.pid}
        if self.name:
            out["name"] = self.name
        if self.bundle_id:
            out["bundle_id"] = self.bundle_id
        return out


@dataclass(frozen=True)
class AXNode:
    node_id: str
    key: tuple[int, int]
    pid: int
    app_pid: int | None
    parent_id: str | None
    children: tuple[str, ...]
    depth: int
    path: tuple[int, ...]
    is_application: bool = False
    external_process: bool = False
    role: str = "other"
    role_code: int | None = None
    role_description: str | None = None
    label: str | None = None
    value: str | None = None
    hint: str | None = None
    identifier: str | None = None
    placeholder: str | None = None
    traits: tuple[str, ...] = ()
    traits_raw: int | None = None
    enabled: bool | None = None
    selected: bool | None = None
    focused: bool | None = None
    visible: bool | None = None
    secure: bool | None = None
    hittable: bool | None = None
    frame: tuple[float, float, float, float] | None = None
    activation_point: tuple[float, float] | None = None
    element_data_token: bytes | None = field(default=None, repr=False)
    class_name: str | None = None
    bundle_id: str | None = None
    actions: tuple[str, ...] = ()
    attribute_source: str = "ax"
    inferred_fields: tuple[str, ...] = ()
    translation: AXTranslationObject | None = field(default=None, repr=False)
    # Set when iOS gives this element's place on the touch panel instead of the upright screen.
    panel: ScreenGeometry | None = field(default=None, repr=False)

    @property
    def box(self) -> tuple[float, float, float, float] | None:
        if self.frame is None:
            return None
        x, y, w, h = self.frame
        return (x, y, x + w, y + h)

    @property
    def center(self) -> tuple[float, float] | None:
        if self.activation_point is not None:
            return self.activation_point
        if self.frame is None:
            return None
        x, y, w, h = self.frame
        return (x + w / 2.0, y + h / 2.0)

    def semantic_signature(self) -> tuple[Any, ...]:
        """Stable semantic facts used to validate target identity across checks."""
        rounded_frame = (
            tuple(round(v) for v in self.frame) if self.frame is not None else None
        )
        return (
            self.pid,
            self.role,
            self.label,
            self.identifier,
            self.value,
            self.enabled,
            self.selected,
            self.focused,
            self.secure,
            rounded_frame,
        )


@dataclass(frozen=True)
class AXTreeSnapshot:
    mode: Literal["explicit_snapshot", "subscribed_initial", "subscribed_full"]
    generation: int
    input_generation: int
    requested_ns: int
    arrived_ns: int
    latency_ms: float
    apps: tuple[AXAppInfo, ...]
    root_keys: tuple[tuple[int, int], ...]
    nodes: tuple[AXNode, ...]
    display_geometry: dict[str, Any] | None = None
    device_api_version: int | None = None
    truncated: bool = False
    supplemented: bool = False
    warnings: tuple[str, ...] = ()

    def by_key(self) -> dict[tuple[int, int], list[AXNode]]:
        out: dict[tuple[int, int], list[AXNode]] = {}
        for node in self.nodes:
            out.setdefault(node.key, []).append(node)
        return out

    def by_id(self) -> dict[str, AXNode]:
        return {node.node_id: node for node in self.nodes}


@dataclass(frozen=True)
class AXHitTestResult:
    point: tuple[float, float]
    key: tuple[int, int]
    pid: int
    node: AXNode | None
    element_data_token: bytes | None = field(default=None, repr=False)
    latency_ms: float = 0.0
    matches_expected: bool | None = None
    mismatch_reason: str | None = None


@dataclass(frozen=True)
class AXProbeResult:
    status: ProbeStatus
    service: str
    transport: str
    device_api_version: int | None = None
    ios_version: str | None = None
    latency_ms: float = 0.0
    modes: dict[str, dict[str, Any]] = field(default_factory=dict)
    detail: str | None = None
    cleanup: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "status": self.status,
            "service": self.service,
            "transport": self.transport,
            "latency_ms": round(self.latency_ms, 1),
        }
        if self.device_api_version is not None:
            out["device_api_version"] = self.device_api_version
        if self.ios_version is not None:
            out["ios_version"] = self.ios_version
        if self.modes:
            out["modes"] = self.modes
        if self.detail:
            out["detail"] = self.detail
        if self.cleanup:
            out["cleanup"] = self.cleanup
        return out


def _node_from_axp_attrs(
    *,
    node_id: str,
    tok: AXTranslationObject,
    attrs: dict[int, Any],
    parent_id: str | None,
    children: tuple[str, ...],
    depth: int,
    path: tuple[int, ...],
    app_pid: int | None,
    is_application: bool,
    attribute_source: str,
) -> AXNode:
    traits_raw = attrs.get(ATTR_TRAITS)
    if isinstance(traits_raw, bool) or not isinstance(traits_raw, int):
        traits_raw = None
    role_code = attrs.get(ATTR_ROLE)
    if isinstance(role_code, bool) or not isinstance(role_code, int):
        role_code = None
    label = _clean_text(attrs.get(ATTR_LABEL_PLAIN)) or _clean_text(attrs.get(ATTR_LABEL))
    value = _clean_text(attrs.get(ATTR_VALUE), preserve_empty=True)
    hint = _clean_text(attrs.get(ATTR_HINT))
    identifier = _clean_text(attrs.get(ATTR_IDENTIFIER))
    placeholder = _clean_text(attrs.get(ATTR_PLACEHOLDER))
    role_desc = _clean_text(attrs.get(ATTR_ROLE_DESCRIPTION))
    has_text = bool(label or (value is not None and value.strip()))
    role, role_inferred = resolve_role(role_code, traits_raw, is_application=is_application, has_text=has_text)

    inferred: list[str] = []
    if role_inferred:
        inferred.append("role")

    enabled = _opt_bool(attrs.get(ATTR_ENABLED))
    if enabled is None and traits_raw is not None:
        enabled = (traits_raw & _TRAIT_NOT_ENABLED) == 0
        inferred.append("enabled")

    selected = _opt_bool(attrs.get(ATTR_SELECTED))
    if selected is None and traits_raw is not None:
        selected = bool(traits_raw & _TRAIT_SELECTED)
        if selected:
            inferred.append("selected")

    focused = _opt_bool(attrs.get(ATTR_FOCUSED))
    if focused is None and traits_raw is not None:
        focused = bool(traits_raw & _TRAIT_EDITING)
        if focused:
            inferred.append("focused")

    visible = _opt_bool(attrs.get(ATTR_VISIBLE))
    hittable = _opt_bool(attrs.get(ATTR_HITTABLE))
    secure: bool | None = None
    if traits_raw is not None:
        secure = bool(traits_raw & _TRAIT_SECURE_TEXT)
    elif role == "secure_text_field":
        secure = True
        inferred.append("secure")

    raw_actions = attrs.get(ATTR_CUSTOM_ACTIONS)
    actions: list[str] = []
    if isinstance(raw_actions, list):
        for act in raw_actions[:16]:
            name = _clean_text(act.get("name") if isinstance(act, (dict, AXObject)) else act)
            if name:
                actions.append(name)

    return AXNode(
        node_id=node_id,
        key=tok.key,
        pid=tok.pid,
        app_pid=app_pid,
        parent_id=parent_id,
        children=children,
        depth=depth,
        path=path,
        is_application=is_application,
        external_process=(app_pid is not None and tok.pid != app_pid),
        role=role,
        role_code=role_code,
        role_description=role_desc,
        label=label,
        value=value,
        hint=hint,
        identifier=identifier,
        placeholder=placeholder,
        traits=decode_traits(traits_raw),
        traits_raw=traits_raw,
        enabled=enabled,
        selected=selected,
        focused=focused,
        visible=visible,
        secure=secure,
        hittable=hittable,
        frame=_extract_rect(attrs.get(ATTR_FRAME)),
        activation_point=_extract_point(attrs.get(ATTR_ACTIVATION_POINT)),
        element_data_token=_extract_element_token(attrs.get(ATTR_ELEMENT_TOKEN)),
        actions=tuple(actions),
        attribute_source=attribute_source,
        inferred_fields=tuple(inferred),
        translation=tok,
    )


def parse_explicit_snapshot(
    snapshot_dict: Any,
    root: AXTranslationObject,
    *,
    generation: int = 1,
    input_generation: int = 0,
    requested_ns: int = 0,
    arrived_ns: int = 0,
    latency_ms: float = 0.0,
    display_geometry: dict[str, Any] | None = None,
    device_api_version: int | None = None,
    max_nodes: int = MAX_NODES,
    max_depth: int = MAX_DEPTH,
) -> AXTreeSnapshot:
    """Decode an AXUserTestingSnapshot tree (Candidate A) with cycle and bound checks."""
    if not isinstance(snapshot_dict, dict):
        raise RemoteAXError("malformed", "AXUserTestingSnapshot returned non-dict payload")
    actual_root = extract_translation_object(snapshot_dict.get(_SNAPSHOT_ELEMENT))
    if actual_root is None or actual_root.key != root.key:
        raise RemoteAXError("root_mismatch", "AX snapshot root did not match requested application")

    nodes_mut: list[dict[str, Any]] = []
    warnings: list[str] = []
    truncated = False
    pending: deque[tuple[dict[str, Any], str | None, int, tuple[int, ...], frozenset[int]]] = deque(
        [(snapshot_dict, None, 0, (), frozenset())]
    )

    while pending:
        rec, parent_id, depth, path, ancestors = pending.popleft()
        if depth > max_depth:
            truncated = True
            warnings.append(f"max_depth_reached:{max_depth}")
            continue
        if len(nodes_mut) >= max_nodes:
            truncated = True
            warnings.append(f"max_nodes_reached:{max_nodes}")
            break
        if not isinstance(rec, dict) or id(rec) in ancestors:
            warnings.append("cycle_cut_in_snapshot")
            continue
        tok = extract_translation_object(rec.get(_SNAPSHOT_ELEMENT))
        if tok is None:
            warnings.append("missing_element_identity")
            continue
        children_raw = rec.get(_SNAPSHOT_CHILDREN)
        child_count = rec.get(_SNAPSHOT_CHILD_COUNT)
        native = rec.get(_SNAPSHOT_ATTRS_KEY)
        if not isinstance(children_raw, list) or not isinstance(native, dict):
            warnings.append("malformed_snapshot_record")
            continue
        if isinstance(child_count, int) and child_count > len(children_raw):
            truncated = True
            warnings.append("snapshot_children_truncated")

        node_id = f"n{len(nodes_mut)}"
        traits_raw = native.get(NATIVE_TRAITS)
        if isinstance(traits_raw, bool) or not isinstance(traits_raw, int):
            traits_raw = None
        label = _clean_text(native.get(NATIVE_LABEL))
        value = _clean_text(native.get(NATIVE_VALUE), preserve_empty=True)
        hint = _clean_text(native.get(NATIVE_HINT))
        identifier = _clean_text(native.get(NATIVE_IDENTIFIER))
        visible = _opt_bool(native.get(NATIVE_VISIBLE))
        class_name = _clean_text(native.get(NATIVE_CLASS_NAME))
        bundle_id = _clean_text(native.get(NATIVE_BUNDLE_ID))
        is_app = (depth == 0) or tok.is_application
        has_text = bool(label or (value is not None and value.strip()))
        role, role_inferred = resolve_role(None, traits_raw, is_application=is_app, has_text=has_text)
        inferred: list[str] = ["role"] if role_inferred else []

        enabled: bool | None = None
        selected: bool | None = None
        focused: bool | None = None
        secure: bool | None = None
        if traits_raw is not None:
            enabled = (traits_raw & _TRAIT_NOT_ENABLED) == 0
            selected = bool(traits_raw & _TRAIT_SELECTED)
            focused = bool(traits_raw & _TRAIT_EDITING)
            secure = bool(traits_raw & _TRAIT_SECURE_TEXT)
            inferred.append("enabled")

        nodes_mut.append(
            {
                "node_id": node_id,
                "key": tok.key,
                "pid": tok.pid,
                "app_pid": root.pid,
                "parent_id": parent_id,
                "children": [],
                "depth": depth,
                "path": path,
                "is_application": is_app,
                "external_process": tok.pid != root.pid,
                "role": role,
                "label": label,
                "value": value,
                "hint": hint,
                "identifier": identifier,
                "traits": decode_traits(traits_raw),
                "traits_raw": traits_raw,
                "enabled": enabled,
                "selected": selected,
                "focused": focused,
                "visible": visible,
                "secure": secure,
                "frame": _extract_rect(native.get(NATIVE_FRAME)),
                "class_name": class_name,
                "bundle_id": bundle_id,
                "attribute_source": "native_snapshot",
                "inferred_fields": tuple(inferred),
                "translation": tok,
            }
        )
        if parent_id is not None:
            nodes_mut[int(parent_id[1:])]["children"].append(node_id)

        next_ancestors = ancestors | {id(rec)}
        for idx, child in enumerate(children_raw):
            pending.append((child, node_id, depth + 1, path + (idx,), next_ancestors))

    nodes = tuple(
        AXNode(**{**entry, "children": tuple(entry["children"])}) for entry in nodes_mut
    )
    app_name = nodes[0].label if nodes else None
    app_bundle = nodes[0].bundle_id if nodes else None
    apps = (AXAppInfo(pid=root.pid, name=app_name, bundle_id=app_bundle, root_object_id=root.object_id),)
    return AXTreeSnapshot(
        mode="explicit_snapshot",
        generation=generation,
        input_generation=input_generation,
        requested_ns=requested_ns,
        arrived_ns=arrived_ns or time.monotonic_ns(),
        latency_ms=latency_ms,
        apps=apps,
        root_keys=(root.key,),
        nodes=nodes,
        display_geometry=display_geometry,
        device_api_version=device_api_version,
        truncated=truncated,
        supplemented=False,
        warnings=tuple(dict.fromkeys(warnings)),
    )


SPRINGBOARD = "com.apple.springboard"


def _upright(node: AXNode, panel: ScreenGeometry | None) -> AXNode:
    """Move an element iOS placed on the panel to where it is on the upright screen."""
    if panel is None:
        return node
    # The application's own box is already the upright screen.
    keep = node.is_application
    return replace(
        node,
        panel=panel,
        frame=node.frame if keep or node.frame is None else panel.rect_from_panel(node.frame),
        activation_point=(
            node.activation_point if keep or node.activation_point is None else panel.from_panel(node.activation_point)
        ),
    )


def upright_tree(tree: AXTreeSnapshot, geometry: ScreenGeometry | None) -> AXTreeSnapshot:
    """On a turned iPad, apps describe the upright screen, but iOS's own pages (Home Screen,
    Control Center, sharing) describe the panel, while still giving the upright size."""
    if geometry is None or geometry.hid_orientation == "rot0":
        return tree

    def is_system(app: AXAppInfo) -> bool:
        if app.bundle_id is not None or app.name is not None:
            return app.bundle_id == SPRINGBOARD
        # A dump names no bundle, and SpringBoard has no name. A box past the panel's side
        # can only be upright.
        return not any(
            n.frame is not None and not n.is_application and n.app_pid == app.pid
            and n.frame[0] + n.frame[2] > geometry.panel_width + 1
            for n in tree.nodes
        ) or geometry.panel_width == geometry.width

    system = {app.pid for app in tree.apps if is_system(app)}
    if not system:
        return tree
    return replace(tree, nodes=tuple(_upright(n, geometry) if n.app_pid in system else n for n in tree.nodes))


@dataclass
class RawDump:
    kind: Literal["initial", "additional", "other"]
    applications: list[AXTranslationObject]
    objects: dict[tuple[int, int], AXTranslationObject]
    attrs: dict[tuple[int, int], dict[int, Any]]
    singles: dict[tuple[int, int], dict[int, Any]]
    order: list[tuple[int, int]]
    orientation: Any = None

    def same_elements(self, other: RawDump) -> bool:
        return len(self.attrs) == len(other.attrs) and set(self.attrs.keys()) == set(other.attrs.keys())

    def absorb(self, extra: RawDump) -> RawDump:
        merged_attrs = {k: dict(v) for k, v in self.attrs.items()}
        merged_singles = {k: dict(v) for k, v in self.singles.items()}
        for key, more in extra.attrs.items():
            if key in merged_attrs:
                for attr_id, val in more.items():
                    merged_attrs[key].setdefault(attr_id, val)
        for key, more in extra.singles.items():
            if key in merged_singles:
                for attr_id, val in more.items():
                    merged_singles[key].setdefault(attr_id, val)
        return RawDump(
            kind="initial",
            applications=list(self.applications),
            objects=dict(self.objects),
            attrs=merged_attrs,
            singles=merged_singles,
            order=list(self.order),
            orientation=self.orientation if self.orientation is not None else extra.orientation,
        )


def parse_tree_dump_envelope(envelope: Any) -> RawDump | None:
    """Parse an AXPTranslatorResponse treeDump envelope (Candidate C)."""
    if isinstance(envelope, AXObject):
        fields = envelope.fields
    elif isinstance(envelope, dict):
        fields = envelope
    else:
        raise RemoteAXError("malformed", "Tree dump envelope is not an object")

    result = fields.get("resultData")
    if not isinstance(result, dict) or "treeDump" not in result:
        return None
    entries = result.get("treeDump")
    if not isinstance(entries, list):
        raise RemoteAXError("malformed", "treeDump is not a list")
    if len(entries) > MAX_RECORDS:
        raise RemoteAXError("malformed", f"treeDump exceeded {MAX_RECORDS} records")

    raw_kind = result.get("treeDumpType")
    if raw_kind == "AXPTreeDumpTypeInitialDump":
        kind: Literal["initial", "additional", "other"] = "initial"
    elif raw_kind == "AXPTreeDumpTypeAdditionalData":
        kind = "additional"
    else:
        kind = "other"

    applications: list[AXTranslationObject] = []
    app_keys: set[tuple[int, int]] = set()
    objects: dict[tuple[int, int], AXTranslationObject] = {}
    attrs: dict[tuple[int, int], dict[int, Any]] = {}
    singles: dict[tuple[int, int], dict[int, Any]] = {}
    order: list[tuple[int, int]] = []
    orientation = None

    def touch(tok: AXTranslationObject) -> None:
        if tok.key not in attrs:
            attrs[tok.key] = {}
            singles[tok.key] = {}
            order.append(tok.key)
        objects[tok.key] = tok

    for entry in entries:
        efields = entry.fields if isinstance(entry, AXObject) else entry
        if not isinstance(efields, dict):
            continue
        req = efields.get("associatedRequestType")
        attr_id = efields.get("attribute")
        data = efields.get("resultData")
        subj = extract_translation_object(efields.get("associatedTranslationObject"))
        if req == 4:
            app_tok = extract_translation_object(data)
            if app_tok is not None:
                app_tok = AXTranslationObject(
                    pid=app_tok.pid,
                    object_id=app_tok.object_id,
                    is_application=True,
                    did_populate_app_info=app_tok.did_populate_app_info,
                    raw_element_data=app_tok.raw_element_data,
                    bridge_delegate_token=app_tok.bridge_delegate_token,
                )
                touch(app_tok)
                if app_tok.key not in app_keys:
                    app_keys.add(app_tok.key)
                    applications.append(app_tok)
        elif req == 5:
            if subj is not None and isinstance(data, dict):
                touch(subj)
                for k, v in data.items():
                    if isinstance(k, int) and not isinstance(k, bool):
                        attrs[subj.key][k] = v
        elif req == 3:
            if subj is not None and isinstance(attr_id, int) and not isinstance(attr_id, bool):
                touch(subj)
                singles[subj.key][attr_id] = data
        elif req == 2:
            if subj is not None and isinstance(attr_id, int) and not isinstance(attr_id, bool):
                touch(subj)
                attrs[subj.key][attr_id] = data
            elif attr_id == ATTR_ORIENTATION:
                orientation = data

    return RawDump(
        kind=kind,
        applications=applications,
        objects=objects,
        attrs=attrs,
        singles=singles,
        order=order,
        orientation=orientation,
    )


def build_tree_from_dump(
    dump: RawDump,
    *,
    mode: Literal["subscribed_initial", "subscribed_full"] = "subscribed_initial",
    generation: int = 1,
    input_generation: int = 0,
    requested_ns: int = 0,
    arrived_ns: int = 0,
    latency_ms: float = 0.0,
    display_geometry: dict[str, Any] | None = None,
    device_api_version: int | None = None,
    include_offscreen: bool = False,
    max_nodes: int = MAX_NODES,
    max_depth: int = MAX_DEPTH,
) -> AXTreeSnapshot:
    """Reconstruct an AXTreeSnapshot from a RawDump, preserving multi-root and WebView links."""
    seen: set[tuple[int, int]] = set()
    nodes_mut: list[dict[str, Any]] = []
    warnings: list[str] = []
    truncated = False

    def child_keys(raw_attrs: dict[int, Any]) -> list[tuple[int, int]]:
        primary = ATTR_CHILDREN if include_offscreen else ATTR_VISIBLE_CHILDREN
        secondary = ATTR_VISIBLE_CHILDREN if include_offscreen else ATTR_CHILDREN
        for aid in (primary, secondary):
            raw = raw_attrs.get(aid)
            if isinstance(raw, list) and raw:
                out = []
                for item in raw:
                    tok = extract_translation_object(item)
                    if tok is not None:
                        out.append(tok.key)
                if out:
                    return out
        return []

    stack: list[tuple[tuple[int, int], str | None, int, tuple[int, ...], int | None]] = [
        (app.key, None, 0, (idx,), app.pid)
        for idx, app in reversed(list(enumerate(dump.applications)))
    ]
    orphans_queued = False

    while True:
        if not stack:
            if not orphans_queued:
                orphans_queued = True
                orphans = [k for k in dump.order if k not in seen]
                for idx, k in reversed(list(enumerate(orphans))):
                    stack.append((k, None, 1, (idx,), None))
                if stack:
                    warnings.append(f"orphan_elements:{len(orphans)}")
                    continue
            break

        key, parent_id, depth, path, app_pid = stack.pop()
        if key in seen:
            warnings.append("cycle_or_shared_child_skipped")
            continue
        if depth > max_depth:
            truncated = True
            warnings.append(f"max_depth_reached:{max_depth}")
            continue
        if len(nodes_mut) >= max_nodes:
            truncated = True
            warnings.append(f"max_nodes_reached:{max_nodes}")
            break
        raw_attrs = dump.attrs.get(key)
        tok = dump.objects.get(key)
        if raw_attrs is None or tok is None:
            warnings.append("missing_child_in_dump")
            continue
        seen.add(key)

        node_id = f"n{len(nodes_mut)}"
        is_app = tok.is_application or any(a.key == key for a in dump.applications)
        node = _node_from_axp_attrs(
            node_id=node_id,
            tok=tok,
            attrs=raw_attrs,
            parent_id=parent_id,
            children=(),
            depth=depth,
            path=path,
            app_pid=app_pid if app_pid is not None else (tok.pid if is_app else None),
            is_application=is_app,
            attribute_source=mode,
        )
        nodes_mut.append({"node": node, "children": []})
        if parent_id is not None:
            nodes_mut[int(parent_id[1:])]["children"].append(node_id)

        children = child_keys(raw_attrs)
        for idx, ckey in reversed(list(enumerate(children))):
            stack.append((ckey, node_id, depth + 1, path + (idx,), node.app_pid))

    final_nodes = tuple(
        AXNode(
            **{
                **{f.name: getattr(entry["node"], f.name) for f in AXNode.__dataclass_fields__.values()},
                "children": tuple(entry["children"]),
            }
        )
        for entry in nodes_mut
    )
    apps = tuple(
        AXAppInfo(
            pid=app.pid,
            name=_clean_text(dump.attrs.get(app.key, {}).get(ATTR_LABEL_PLAIN))
            or _clean_text(dump.attrs.get(app.key, {}).get(ATTR_LABEL)),
            root_object_id=app.object_id,
        )
        for app in dump.applications
    )
    return AXTreeSnapshot(
        mode=mode,
        generation=generation,
        input_generation=input_generation,
        requested_ns=requested_ns,
        arrived_ns=arrived_ns or time.monotonic_ns(),
        latency_ms=latency_ms,
        apps=apps,
        root_keys=tuple(app.key for app in dump.applications),
        nodes=final_nodes,
        display_geometry=display_geometry,
        device_api_version=device_api_version,
        truncated=truncated,
        supplemented=(mode == "subscribed_full"),
        warnings=tuple(dict.fromkeys(warnings)),
    )


class RemoteAXClient:
    """Async read-only client for `com.apple.accessibility.axAuditDaemon.remoteAXService`.

    Enforces one semantic request in flight and retires the channel immediately
    on timeout or protocol mismatch so late pushes never corrupt a later call.
    """

    def __init__(self, rsd, *, transport: str = "unknown"):
        self.rsd = rsd
        self.transport = transport
        self._conn = None
        self._dtx = None
        self._queue: asyncio.Queue[bytes] | None = None
        self._subscribed = False
        self._fatal: str | None = None
        self._received_bytes = 0
        self._req_lock = asyncio.Lock()
        self.device_api_version: int | None = None
        self.generation = 0
        self.input_generation = 0
        self.last_input_ns = 0
        self.unsolicited_count = 0
        self._subscription_task: asyncio.Task | None = None
        self.notification_count = 0
        self.last_notification_ns = 0
        self.cleanup: dict[str, Any] = {"subscriptionStop": "not-started", "connectionClosed": False}

    @property
    def connected(self) -> bool:
        return self._dtx is not None and self._fatal is None

    @property
    def subscription_active(self) -> bool:
        return self._subscription_task is not None and not self._subscription_task.done()

    async def stop_subscription(self) -> None:
        task, self._subscription_task = self._subscription_task, None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def start_subscription(
        self,
        on_snapshot,
        *,
        geometry: ScreenGeometry | None = None,
        include_offscreen: bool = False,
    ) -> asyncio.Task:
        """Continuously drain subscribed AX tree dumps and push fresh trees to `on_snapshot`."""
        if self._queue is None or not self.connected:
            raise RemoteAXError("disconnected", "RemoteAXClient must be connected before starting subscription")
        if self.subscription_active:
            assert self._subscription_task is not None
            return self._subscription_task

        async def _pump() -> None:
            pending_initial: RawDump | None = None
            pending_in_gen: int = self.input_generation
            while self.connected and self._queue is not None:
                raw = await self._queue.get()
                if self._fatal or not raw:
                    break
                try:
                    envelope = decode_archive(raw)
                except AXArchiveError:
                    self.unsolicited_count += 1
                    continue
                dump = parse_tree_dump_envelope(envelope)
                if dump is None:
                    self.unsolicited_count += 1
                    continue
                now_ns = time.monotonic_ns()
                if dump.kind == "initial" and dump.applications and dump.attrs:
                    pending_initial = dump
                    pending_in_gen = self.input_generation
                    self.generation += 1
                    self.notification_count += 1
                    self.last_notification_ns = now_ns
                    tree = build_tree_from_dump(
                        dump,
                        mode="subscribed_initial",
                        generation=self.generation,
                        input_generation=pending_in_gen,
                        requested_ns=now_ns,
                        arrived_ns=now_ns,
                        latency_ms=0.0,
                        display_geometry=geometry.to_dict() if geometry is not None else None,
                        device_api_version=self.device_api_version,
                        include_offscreen=include_offscreen,
                    )
                    res = on_snapshot(upright_tree(tree, geometry))
                    if asyncio.iscoroutine(res):
                        await res
                elif dump.kind == "additional" and pending_initial is not None:
                    if self.input_generation == pending_in_gen and pending_initial.same_elements(dump):
                        merged = pending_initial.absorb(dump)
                        pending_initial = None
                        self.generation += 1
                        self.notification_count += 1
                        self.last_notification_ns = now_ns
                        tree = build_tree_from_dump(
                            merged,
                            mode="subscribed_full",
                            generation=self.generation,
                            input_generation=pending_in_gen,
                            requested_ns=now_ns,
                            arrived_ns=now_ns,
                            latency_ms=0.0,
                            display_geometry=geometry.to_dict() if geometry is not None else None,
                            device_api_version=self.device_api_version,
                            include_offscreen=include_offscreen,
                        )
                        res = on_snapshot(upright_tree(tree, geometry))
                        if asyncio.iscoroutine(res):
                            await res
                    else:
                        self.unsolicited_count += 1

        self._subscription_task = asyncio.create_task(_pump())
        return self._subscription_task

    def mark_input(self) -> None:
        """Advance input generation so any in-flight or prior dump is treated as stale."""
        self.input_generation += 1
        self.last_input_ns = time.monotonic_ns()

    async def __aenter__(self) -> RemoteAXClient:
        await self.connect()
        return self

    async def __aexit__(self, *exc) -> bool:
        await self.close()
        return False

    async def connect(self, timeout: float = 4.0) -> int | None:
        if self._dtx is not None:
            return self.device_api_version

        peer = getattr(self.rsd, "peer_info", None)
        services = peer.get("Services", {}) if isinstance(peer, dict) else {}
        desc = services.get(REMOTE_AX_SERVICE) if isinstance(services, dict) else None
        if not isinstance(desc, dict) or not str(desc.get("Port", "")).isdigit():
            raise RemoteAXError("missing", f"{REMOTE_AX_SERVICE} is not advertised on this connection")

        from pymobiledevice3.dtx import DTXConnection
        from pymobiledevice3.dtx.service import DTXControlService, dtx_on_invoke

        queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=128)
        self._queue = queue
        self._fatal = None
        self._received_bytes = 0
        client = self

        def fail(msg: str) -> None:
            if client._fatal is None:
                client._fatal = msg
                try:
                    queue.put_nowait(b"")
                except asyncio.QueueFull:
                    pass

        class _Control(DTXControlService):
            @dtx_on_invoke("hostAPIVersion")
            async def host_version(self) -> int:
                return 7

            @dtx_on_invoke("processDataFromRemoteDevice:")
            async def packet(self, data: Any) -> None:
                if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_PACKET_BYTES:
                    fail("invalid AX packet")
                    return
                raw = bytes(data)
                client._received_bytes += len(raw)
                if client._received_bytes > MAX_SESSION_BYTES or client._fatal:
                    fail("AX incoming byte budget exceeded")
                    return
                try:
                    queue.put_nowait(raw)
                except asyncio.QueueFull:
                    try:
                        queue.get_nowait()
                        queue.put_nowait(raw)
                    except (asyncio.QueueEmpty, asyncio.QueueFull):
                        fail("AX incoming queue full")

        port = int(desc["Port"])
        try:
            self._conn = await asyncio.wait_for(self.rsd.create_service_connection(port), timeout)
            dtx = DTXConnection(self._conn.reader, self._conn.writer)
            ctrl = _Control(dtx._control_svc._ctx)
            dtx._control_svc = ctrl
            dtx._services[0] = ctrl
            self._dtx = dtx
            await asyncio.wait_for(dtx.connect(), timeout)
            try:
                api = await asyncio.wait_for(dtx._ctrl_channel.invoke("deviceAPIVersion"), min(timeout, 3.0))
                self.device_api_version = int(api) if isinstance(api, int) else None
            except Exception:
                self.device_api_version = None
            await asyncio.wait_for(dtx._ctrl_channel.invoke("clientNeedsAccessibility:", True), min(timeout, 3.0))
            self._subscribed = True
            return self.device_api_version
        except TimeoutError as exc:
            await self.close()
            raise RemoteAXError("timed_out", f"Timed out connecting to {REMOTE_AX_SERVICE}") from exc
        except RemoteAXError:
            await self.close()
            raise
        except Exception as exc:
            await self.close()
            raise RemoteAXError("unsupported", f"Failed to initialize {REMOTE_AX_SERVICE}: {exc}") from exc

    async def close(self, *, fast: bool = False) -> None:
        await self.stop_subscription()
        dtx, conn = self._dtx, self._conn
        self._dtx = None
        self._conn = None
        self._queue = None
        if dtx is not None:
            if self._subscribed:
                try:
                    await asyncio.wait_for(
                        dtx._ctrl_channel.invoke("clientNeedsAccessibility:", False),
                        0.5 if fast else 1.5,
                    )
                    self.cleanup["subscriptionStop"] = "acknowledged"
                except Exception:
                    self.cleanup["subscriptionStop"] = "closed-before-ack"
            self._subscribed = False
            try:
                await asyncio.wait_for(dtx.aclose(), 0.5 if fast else 3.0)
            except Exception:
                pass
        if conn is not None:
            try:
                await asyncio.wait_for(conn.close(), 0.5 if fast else 2.0)
            except Exception:
                pass
            self.cleanup["connectionClosed"] = True

    async def _send_request(
        self,
        request_type: int,
        parameters: dict[str, Any] | None = None,
        *,
        translation: AXTranslationObject | None = None,
        attribute_type: int = 0,
        client_type: int = 0,
        timeout: float = 3.0,
    ) -> Any:
        if self._dtx is None or self._queue is None:
            raise RemoteAXError("disconnected", "RemoteAXClient is not connected")
        if self._fatal:
            raise RemoteAXError("malformed", self._fatal)

        # Drain any stale unsolicited notifications queued while idle or typing.
        while not self._queue.empty():
            try:
                stale = self._queue.get_nowait()
                if not stale and self._fatal:
                    raise RemoteAXError("malformed", self._fatal)
            except asyncio.QueueEmpty:
                break

        payload = encode_request(
            request_type,
            parameters,
            translation=translation,
            attribute_type=attribute_type,
            client_type=client_type,
            wrap_nsdata=False,
        )
        req_unsolicited = 0
        try:
            async with asyncio.timeout(timeout):
                await self._dtx._ctrl_channel.invoke("processDataFromHost:", payload)
                while True:
                    raw = await self._queue.get()
                    if self._fatal or not raw:
                        raise RemoteAXError("malformed", self._fatal or "AX stream closed")
                    reply = decode_archive(raw)
                    fields = reply.fields if isinstance(reply, AXObject) else reply
                    if not isinstance(fields, dict):
                        raise RemoteAXError("malformed", "AX response is not a dictionary")
                    if fields.get("associatedRequestType") != request_type:
                        self.unsolicited_count += 1
                        req_unsolicited += 1
                        if req_unsolicited > MAX_UNSOLICITED:
                            raise RemoteAXError("malformed", "AX unsolicited notification budget exceeded")
                        continue
                    err = fields.get("error")
                    if request_type == 6 and err == 8:
                        # A point may have no accessible hit even on a populated screen.
                        raise RemoteAXError("no_ax_hit", "No AX element at the probe point")
                    if err not in (None, 0):
                        raise RemoteAXError("refused", f"AX request type={request_type} error={err}")
                    if request_type == 2 and attribute_type:
                        if fields.get("attribute") != attribute_type:
                            raise RemoteAXError("mismatch", "AX response attribute mismatch")
                        resp_tok = extract_translation_object(fields.get("associatedTranslationObject"))
                        if translation is not None and resp_tok is not None and resp_tok.key != translation.key:
                            raise RemoteAXError("mismatch", "AX response element mismatch")
                    return fields.get("resultData")
        except TimeoutError as exc:
            await self.close()
            raise RemoteAXError("timed_out", f"AX request type={request_type} timed out") from exc
        except AXArchiveError as exc:
            await self.close()
            raise RemoteAXError("malformed", str(exc)) from exc

    async def get_application(self, pid: int, *, timeout: float = 3.0) -> AXTranslationObject:
        res = await self._send_request(1, {"pid": int(pid)}, timeout=timeout)
        tok = extract_translation_object(res)
        if tok is None or tok.pid != pid:
            raise RemoteAXError("mismatch", f"AX application root mismatch for pid={pid}")
        return tok

    async def raw_hit_test(
        self, point: tuple[float, float], *, geometry: ScreenGeometry | None = None, timeout: float = 2.5
    ) -> AXTranslationObject:
        """`point` is upright when `geometry` is given. iOS wants it on the panel."""
        if geometry is not None:
            point = geometry.to_panel(point)
        res = await self._send_request(6, {"point": point, "displayId": 0}, timeout=timeout)
        tok = extract_translation_object(res)
        if tok is None:
            raise RemoteAXError("malformed", "AX hit-test returned no translation object")
        return tok

    async def query_attributes(
        self,
        translation: AXTranslationObject,
        attributes: list[int] | None = None,
        *,
        timeout: float = 2.5,
    ) -> dict[int, Any]:
        req_attrs = list(attributes or STATE_ATTRS)
        res = await self._send_request(
            5,
            {"attributes": req_attrs},
            translation=translation,
            client_type=2,
            timeout=timeout,
        )
        if not isinstance(res, dict):
            raise RemoteAXError("malformed", "AX batch attributes did not return a dict")
        return {k: v for k, v in res.items() if isinstance(k, int) and not isinstance(k, bool)}

    async def hit_test(
        self,
        point: tuple[float, float],
        *,
        expected_node: AXNode | None = None,
        geometry: ScreenGeometry | None = None,
        timeout: float = 2.5,
    ) -> AXHitTestResult:
        """Candidate B: frontmost point lookup + live attribute check."""
        async with self._req_lock:
            t0 = time.monotonic()
            tok = await self.raw_hit_test(point, geometry=geometry, timeout=timeout)
            attrs = await self.query_attributes(tok, STATE_ATTRS, timeout=timeout)
            node = _node_from_axp_attrs(
                node_id="hit0",
                tok=tok,
                attrs=attrs,
                parent_id=None,
                children=(),
                depth=0,
                path=(),
                app_pid=tok.pid,
                is_application=tok.is_application,
                attribute_source="hit_test",
            )
            ms = (time.monotonic() - t0) * 1000.0
            matches: bool | None = None
            reason: str | None = None
            if expected_node is not None:
                if tok.pid != expected_node.pid:
                    matches = False
                    reason = "frontmost_pid_changed"
                elif (
                    expected_node.element_data_token is not None
                    and node.element_data_token is not None
                    and node.element_data_token != expected_node.element_data_token
                ):
                    matches = False
                    reason = "covered_by_other_element"
                elif (
                    expected_node.label
                    and node.label
                    and node.label.casefold() != expected_node.label.casefold()
                ):
                    matches = False
                    reason = "frontmost_label_mismatch"
                elif node.enabled is False:
                    matches = False
                    reason = "target_disabled"
                else:
                    matches = True
            return AXHitTestResult(
                point=point,
                key=tok.key,
                pid=tok.pid,
                node=node,
                element_data_token=node.element_data_token,
                latency_ms=ms,
                matches_expected=matches,
                mismatch_reason=reason,
            )

    async def read_element_state(
        self,
        node: AXNode,
        *,
        timeout: float = 1.5,
    ) -> AXNode:
        """Single-RTT attribute refresh for one element (value, label, frame, enabled, etc.)."""
        if node.translation is None:
            raise RemoteAXError("missing_translation_token", "AX node has no translation token")
        async with self._req_lock:
            attrs = await self.query_attributes(node.translation, STATE_ATTRS, timeout=timeout)
            return _upright(_node_from_axp_attrs(
                node_id=node.node_id,
                tok=node.translation,
                attrs=attrs,
                parent_id=node.parent_id,
                children=node.children,
                depth=node.depth,
                path=node.path,
                app_pid=node.app_pid,
                is_application=node.is_application,
                attribute_source="revalidated",
            ), node.panel)

    async def revalidate_element(
        self,
        node: AXNode,
        *,
        geometry: ScreenGeometry | None = None,
        timeout: float = 2.5,
    ) -> tuple[bool, str, AXNode | None]:
        """Cheap per-element revalidation (Item 20): attrs + activation point + frontmost hit-test."""
        if node.translation is None:
            return False, "missing_translation_token", None
        async with self._req_lock:
            try:
                attrs = await self.query_attributes(node.translation, STATE_ATTRS, timeout=timeout)
            except RemoteAXError as exc:
                return False, exc.code, None
            fresh = _upright(_node_from_axp_attrs(
                node_id=node.node_id,
                tok=node.translation,
                attrs=attrs,
                parent_id=node.parent_id,
                children=node.children,
                depth=node.depth,
                path=node.path,
                app_pid=node.app_pid,
                is_application=node.is_application,
                attribute_source="revalidated",
            ), node.panel)
            if fresh.enabled is False:
                return False, "target_disabled", fresh
            if fresh.visible is False:
                return False, "target_hidden", fresh
            if fresh.hittable is False:
                return False, "target_not_hittable", fresh
            if node.label and fresh.label and fresh.label != node.label:
                return False, "target_label_changed", fresh
            if node.identifier and fresh.identifier and fresh.identifier != node.identifier:
                return False, "target_identifier_changed", fresh
            pt = fresh.center
            if pt is None:
                return False, "target_missing_geometry", fresh
            if geometry is not None and not (0 <= pt[0] <= geometry.width and 0 <= pt[1] <= geometry.height):
                return False, "target_offscreen", fresh
            # A probe that finds nothing says nothing about the element, whose own
            # attributes were just re-read. Only a different answer counts against it.
            try:
                hit_tok = await self.raw_hit_test(pt, geometry=geometry, timeout=timeout)
            except RemoteAXError:
                return True, "ok", fresh
            if hit_tok.pid != node.pid:
                return False, "target_covered_other_app", fresh
            # Same exact translation key at the activation point: no 3rd RTT needed.
            if hit_tok.key == node.translation.key:
                return True, "ok", fresh
            try:
                hit_attrs = await self.query_attributes(hit_tok, STATE_ATTRS, timeout=timeout)
            except RemoteAXError:
                return True, "ok", fresh
            expected_tok = fresh.element_data_token or node.element_data_token
            hit_elem_tok = _extract_element_token(hit_attrs.get(ATTR_ELEMENT_TOKEN))
            if expected_tok is not None and hit_elem_tok is not None and hit_elem_tok != expected_tok:
                # Child text inside actionable parent is acceptable if frames overlap tightly
                hit_frame = _extract_rect(hit_attrs.get(ATTR_FRAME))
                if hit_frame is None or fresh.frame is None:
                    return False, "target_covered", fresh
                if node.panel is not None:
                    hit_frame = node.panel.rect_from_panel(hit_frame)
                hx, hy, hw, hh = hit_frame
                fx, fy, fw, fh = fresh.frame
                inside_parent = (
                    hx >= fx - 4 and hy >= fy - 4 and hx + hw <= fx + fw + 4 and hy + hh <= fy + fh + 4
                )
                if not inside_parent:
                    return False, "target_covered", fresh
            return True, "ok", fresh

    async def capture_explicit_snapshot(
        self,
        *,
        pid: int | None = None,
        geometry: ScreenGeometry | None = None,
        hit_point: tuple[float, float] | None = None,
        timeout: float = 4.0,
        max_nodes: int = MAX_NODES,
        max_depth: int = MAX_DEPTH,
        verify_post: bool = False,
    ) -> AXTreeSnapshot:
        """Candidate A: explicit bounded AXUserTestingSnapshot with input-gen freshness check."""
        async with self._req_lock:
            self.generation += 1
            gen = self.generation
            in_gen = self.input_generation
            requested_ns = time.monotonic_ns()
            t0 = time.monotonic()

            probe_pt = hit_point
            if pid is None:
                if probe_pt is None:
                    if geometry is not None:
                        probe_pt = (geometry.width * 0.5, geometry.height * 0.28)
                    else:
                        probe_pt = (200.0, 260.0)
                hit_tok = await self.raw_hit_test(probe_pt, geometry=geometry, timeout=timeout)
                pid = hit_tok.pid

            root = await self.get_application(pid, timeout=timeout)
            native = await self._send_request(
                2,
                {"parameter": SNAPSHOT_OPTIONS},
                translation=root,
                attribute_type=ATTR_SNAPSHOT,
                timeout=timeout,
            )
            if verify_post:
                root_after = await self.get_application(pid, timeout=min(timeout, 2.0))
                if root_after.key != root.key:
                    raise RemoteAXError("stale", "AX application root identity changed during snapshot")
                if probe_pt is not None:
                    hit_after = await self.raw_hit_test(probe_pt, geometry=geometry, timeout=min(timeout, 2.0))
                    if hit_after.pid != root.pid:
                        raise RemoteAXError("stale", "Foreground AX process changed during snapshot")
            if self.input_generation != in_gen:
                raise RemoteAXError("stale", "Input occurred during AX snapshot")

            arrived_ns = time.monotonic_ns()
            latency_ms = (time.monotonic() - t0) * 1000.0
            return upright_tree(parse_explicit_snapshot(
                native,
                root,
                generation=gen,
                input_generation=in_gen,
                requested_ns=requested_ns,
                arrived_ns=arrived_ns,
                latency_ms=latency_ms,
                display_geometry=geometry.to_dict() if geometry is not None else None,
                device_api_version=self.device_api_version,
                max_nodes=max_nodes,
                max_depth=max_depth,
            ), geometry)

    async def capture_subscribed_dump(
        self,
        *,
        geometry: ScreenGeometry | None = None,
        timeout: float = 5.0,
        wait_additional_s: float = 0.0,
        include_offscreen: bool = False,
    ) -> AXTreeSnapshot:
        """Candidate C: read the subscribed two-pass dump with strict freshness gating."""
        async with self._req_lock:
            if self._dtx is None or self._queue is None:
                raise RemoteAXError("disconnected", "RemoteAXClient is not connected")
            self.generation += 1
            gen = self.generation
            in_gen = self.input_generation
            requested_ns = time.monotonic_ns()
            t0 = time.monotonic()

            initial_dump: RawDump | None = None
            merged_dump: RawDump | None = None
            try:
                async with asyncio.timeout(timeout):
                    while initial_dump is None:
                        raw = await self._queue.get()
                        if self._fatal or not raw:
                            raise RemoteAXError("malformed", self._fatal or "AX stream closed")
                        envelope = decode_archive(raw)
                        dump = parse_tree_dump_envelope(envelope)
                        if dump is None:
                            continue
                        if dump.kind == "initial" and dump.applications and dump.attrs:
                            # Reject replies arriving after a newer input invalidated this screen
                            if self.input_generation != in_gen:
                                raise RemoteAXError("stale", "Input occurred before subscribed dump arrived")
                            initial_dump = dump
                        elif dump.kind == "additional":
                            # Never accept an additional pass without a matching initial pass
                            self.unsolicited_count += 1
            except TimeoutError as exc:
                await self.close()
                raise RemoteAXError("timed_out", f"No subscribed AX dump arrived within {timeout:.1f}s") from exc
            except AXArchiveError as exc:
                await self.close()
                raise RemoteAXError("malformed", str(exc)) from exc

            arrived_ns = time.monotonic_ns()
            if wait_additional_s > 0 and initial_dump is not None:
                try:
                    async with asyncio.timeout(wait_additional_s):
                        while merged_dump is None:
                            raw = await self._queue.get()
                            if self._fatal or not raw:
                                break
                            envelope = decode_archive(raw)
                            dump = parse_tree_dump_envelope(envelope)
                            if dump is None:
                                continue
                            if dump.kind == "additional":
                                if self.input_generation == in_gen and initial_dump.same_elements(dump):
                                    merged_dump = initial_dump.absorb(dump)
                                break
                            if dump.kind == "initial":
                                # Screen changed; do not merge mismatched passes
                                break
                except (TimeoutError, AXArchiveError):
                    pass

            final_dump = merged_dump or initial_dump
            mode: Literal["subscribed_initial", "subscribed_full"] = (
                "subscribed_full" if merged_dump is not None else "subscribed_initial"
            )
            return upright_tree(build_tree_from_dump(
                final_dump,
                mode=mode,
                generation=gen,
                input_generation=in_gen,
                requested_ns=requested_ns,
                arrived_ns=arrived_ns,
                latency_ms=(time.monotonic() - t0) * 1000.0,
                display_geometry=geometry.to_dict() if geometry is not None else None,
                device_api_version=self.device_api_version,
                include_offscreen=include_offscreen,
            ), geometry)


async def probe_remote_ax(
    rsd,
    *,
    transport: str = "unknown",
    geometry: ScreenGeometry | None = None,
    timeout: float = 5.0,
    test_subscribed: bool = False,
) -> AXProbeResult:
    """Non-disruptive read-only capability probe for remoteAXService (Items 02, 05, doctor)."""
    t0 = time.monotonic()
    ios_ver = getattr(rsd, "product_version", None)
    services = getattr(rsd, "peer_info", {}).get("Services", {})
    if not isinstance(services, dict) or REMOTE_AX_SERVICE not in services:
        return AXProbeResult(
            status="missing",
            service=REMOTE_AX_SERVICE,
            transport=transport,
            ios_version=ios_ver,
            latency_ms=(time.monotonic() - t0) * 1000.0,
            detail="Service not advertised on paired RSD tunnel",
        )

    modes: dict[str, dict[str, Any]] = {}
    client = RemoteAXClient(rsd, transport=transport)
    try:
        api = await client.connect(timeout=min(timeout, 4.0))
        center = (
            (geometry.width * 0.5, geometry.height * 0.5)
            if geometry is not None
            else (200.0, 420.0)
        )
        # Mode B: targeted hit test
        try:
            hit = await client.hit_test(center, geometry=geometry, timeout=min(timeout, 3.0))
            modes["hit_test"] = {
                "ok": True,
                "latency_ms": round(hit.latency_ms, 1),
                "pid": hit.pid,
                "role": hit.node.role if hit.node else None,
                "has_element_token": hit.element_data_token is not None,
            }
        except RemoteAXError as exc:
            modes["hit_test"] = {"ok": False, "code": exc.code, "detail": str(exc)}

        # Mode A: explicit snapshot (reopen cleanly if hit_test retired the channel)
        if not client.connected:
            await client.connect(timeout=min(timeout, 4.0))
        try:
            snap = await client.capture_explicit_snapshot(
                geometry=geometry, hit_point=center, timeout=min(timeout, 4.0)
            )
            modes["explicit_snapshot"] = {
                "ok": True,
                "latency_ms": round(snap.latency_ms, 1),
                "node_count": len(snap.nodes),
                "truncated": snap.truncated,
                "app": snap.apps[0].to_dict() if snap.apps else None,
            }
        except RemoteAXError as exc:
            modes["explicit_snapshot"] = {"ok": False, "code": exc.code, "detail": str(exc)}

        # Mode C: subscribed dump (optional in doctor to keep doctor fast)
        if test_subscribed:
            await client.close()
            await client.connect(timeout=min(timeout, 4.0))
            try:
                sub = await client.capture_subscribed_dump(
                    geometry=geometry, timeout=min(timeout, 5.0), wait_additional_s=1.0
                )
                modes["subscribed_dump"] = {
                    "ok": True,
                    "latency_ms": round(sub.latency_ms, 1),
                    "node_count": len(sub.nodes),
                    "supplemented": sub.supplemented,
                    "apps": len(sub.apps),
                }
            except RemoteAXError as exc:
                modes["subscribed_dump"] = {"ok": False, "code": exc.code, "detail": str(exc)}

        any_ok = any(m.get("ok") for m in modes.values())
        status: ProbeStatus = "available" if any_ok else "unsupported"
        return AXProbeResult(
            status=status,
            service=REMOTE_AX_SERVICE,
            transport=transport,
            device_api_version=api,
            ios_version=ios_ver,
            latency_ms=(time.monotonic() - t0) * 1000.0,
            modes=modes,
            cleanup=dict(client.cleanup),
        )
    except RemoteAXError as exc:
        code = exc.code if exc.code in ("missing", "unsupported", "timed_out", "malformed") else "error"
        return AXProbeResult(
            status=code,  # type: ignore[arg-type]
            service=REMOTE_AX_SERVICE,
            transport=transport,
            ios_version=ios_ver,
            latency_ms=(time.monotonic() - t0) * 1000.0,
            modes=modes,
            detail=str(exc),
            cleanup=dict(client.cleanup),
        )
    finally:
        await client.close()
