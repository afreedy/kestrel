"""Unified screen snapshot, hybrid AX+Vision fusion, short refs, diffs, and data redaction.

Implements Items 09-18 of the Kestrel upgrade plan:
  09. ScreenSnapshot with app identity, geometry, observation ID, input generation,
      frame ID, per-source timestamps, keyboard, modal state, and coverage warnings.
  10. ControlNode with explicit vs inferred fields (unknown stays None).
  11. Internal hierarchy preserved; compact visible list by default; duplicate child
      text suppressed without dropping actionable parents; subtree/region inspection.
  12. Short refs (`s42:7`) strictly bound to snapshot + live semantic re-resolution.
  14. Native AX + Mirror/still pixel + Vision OCR fusion with disagreement flagging.
  15. Problem-screen normalization (sheets, clipped cells, repeated rows, toolbars,
      keypads, WebViews, CJK/large text, unsupported transform rejection).
  16. Interruption detection (front app, system sheets, banners, auth, keyboard).
  17. Compact opt-in views (elements, image, combined, changes_since) + icon crops.
  18. Personal data protection (secure value/crop suppression, untrusted tagging,
      raw trees excluded from logs, explicit provider disclosure).
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from io import BytesIO
import re
import time
from typing import Any, Literal

from .ax_archive import AXRect
from .ax_remote import AXNode, AXTreeSnapshot
from .config import needs_review
from .geometry import DEFAULT_GEOMETRY, ScreenGeometry
from .keyboard_hid import sensitive_field

ViewMode = Literal["legacy", "elements", "image", "combined", "changes_since"]
ModalState = Literal["none", "sheet", "alert", "auth", "banner"]

ACTIONABLE_ROLES = frozenset(
    {
        "button",
        "link",
        "switch",
        "text_field",
        "search_field",
        "secure_text_field",
        "text_area",
        "tab",
        "key",
        "adjustable",
        "slider",
        "popup_button",
        "radio",
        "checkbox",
        "incrementor",
    }
)

_AUTH_RE = re.compile(
    r"\b(?:passcode|face\s*id|touch\s*id|enter\s+password|apple\s+id\s+password|sign\s+in\s+with\s+apple|two-factor|verification\s+code)\b",
    re.I,
)
_ALERT_RE = re.compile(
    r"\b(?:allow\s+while\s+using|don['’]t\s+allow|allow\s+once|would\s+like\s+to\s+(?:access|send|use)|trust\s+this\s+computer)\b",
    re.I,
)
_KEYBOARD_HINT_RE = re.compile(r"^(?:space|return|shift|dictation|next keyboard|emoji|search|go|done|send)$", re.I)


class StaleReferenceError(ValueError):
    """Raised when a short ref (`s42:7`) cannot be safely resolved on the current screen."""

    def __init__(self, code: str, message: str, *, alternatives: list[dict[str, Any]] | None = None):
        super().__init__(message)
        self.code = code
        self.alternatives = alternatives or []


def _box_intersection(
    a: tuple[float, float, float, float], b: tuple[float, float, float, float]
) -> tuple[float, float, float, float] | None:
    x0 = max(a[0], b[0])
    y0 = max(a[1], b[1])
    x1 = min(a[2], b[2])
    y1 = min(a[3], b[3])
    if x1 <= x0 or y1 <= y0:
        return None
    return (round(x0, 1), round(y0, 1), round(x1, 1), round(y1, 1))


def _box_iou(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    inter = _box_intersection(a, b)
    if inter is None:
        return 0.0
    ia = (inter[2] - inter[0]) * (inter[3] - inter[1])
    aa = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    ba = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    union = aa + ba - ia
    return ia / union if union > 0 else 0.0


def _rect_to_box(rect: tuple[float, float, float, float] | None) -> tuple[float, float, float, float] | None:
    if rect is None:
        return None
    x, y, w, h = rect
    if w <= 0 or h <= 0:
        return None
    return (round(x, 1), round(y, 1), round(x + w, 1), round(y + h, 1))


def _is_secure_control(
    *,
    role: str,
    label: str | None,
    placeholder: str | None,
    identifier: str | None,
    secure_flag: bool | None,
) -> bool:
    if secure_flag is True or role == "secure_text_field":
        return True
    for text in (label, placeholder, identifier):
        if text and sensitive_field(text):
            return True
    return False


def _distinct_value_vs_placeholder(
    value: str | None,
    placeholder: str | None,
    label: str | None,
) -> tuple[str | None, str | None, bool]:
    """Keep field value strictly distinct from placeholder text (First Milestone)."""
    if value is None:
        return None, placeholder, False
    if placeholder is not None and value == placeholder:
        # Placeholder mirrored into value by some UIKit/custom fields -> mark placeholder_only
        return None, placeholder, True
    if placeholder is None and label and value == label:
        # Some text fields report their placeholder as both label and value when empty
        return None, label, True
    return value, placeholder, False


@dataclass(frozen=True)
class ControlNode:
    ref: str
    role: str
    label: str | None = None
    value: str | None = None
    hint: str | None = None
    identifier: str | None = None
    placeholder: str | None = None
    traits: tuple[str, ...] = ()
    enabled: bool | None = None
    selected: bool | None = None
    focused: bool | None = None
    secure: bool | None = None
    visible: bool | None = None
    bounds: tuple[float, float, float, float] | None = None  # x0, y0, x1, y1 portrait pts
    visible_bounds: tuple[float, float, float, float] | None = None
    activation_point: tuple[float, float] | None = None
    parent_ref: str | None = None
    child_refs: tuple[str, ...] = ()
    depth: int = 0
    row_context: str | None = None
    section_context: str | None = None
    sheet_context: str | None = None
    actions: tuple[str, ...] = ()
    source: Literal["ax", "vision", "fused"] = "vision"
    inferred_fields: tuple[str, ...] = ()
    disagreement: str | None = None
    # Only the live input path can settle an ordinary OCR mismatch using AX.
    can_recheck_ax: bool = False
    external_process: bool = False
    value_matches_placeholder: bool = False
    redacted: bool = False
    ax_node: AXNode | None = field(default=None, repr=False, compare=False)

    @property
    def actionable(self) -> bool:
        if self.enabled is False:
            return False
        if self.role in ACTIONABLE_ROLES:
            return True
        return bool(set(self.traits) & {"button", "link", "toggle", "text_entry", "search_field", "tab_button", "keyboard_key"})

    @property
    def center(self) -> tuple[float, float] | None:
        if self.activation_point is not None:
            return self.activation_point
        box = self.visible_bounds or self.bounds
        if box is None:
            return None
        return (round((box[0] + box[2]) / 2.0, 1), round((box[1] + box[3]) / 2.0, 1))

    @property
    def display_text(self) -> str:
        return self.label or self.value or self.placeholder or self.identifier or ""

    def to_compact_dict(self, *, text_limit: int = 160) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ref": self.ref,
            "role": self.role,
            "source": self.source,
        }
        if self.label is not None:
            out["label"] = self.label[:text_limit]
        if self.redacted:
            out["value_redacted"] = True
            out["secure"] = True
        else:
            if self.value is not None:
                out["value"] = self.value[:text_limit]
                out["value_present"] = len(self.value) > 0
            if self.placeholder is not None:
                out["placeholder"] = self.placeholder[:text_limit]
            if self.value_matches_placeholder:
                out["value_matches_placeholder"] = True
        if self.hint is not None:
            out["hint"] = self.hint[:text_limit]
        if self.identifier is not None:
            out["identifier"] = self.identifier
        if self.traits:
            out["traits"] = list(self.traits)
        if self.enabled is not None:
            out["enabled"] = self.enabled
        if self.selected is not None:
            out["selected"] = self.selected
        if self.focused is not None:
            out["focused"] = self.focused
        if self.secure is not None:
            out["secure"] = self.secure
        if self.visible_bounds is not None:
            out["bounds"] = list(self.visible_bounds)
        elif self.bounds is not None:
            out["bounds"] = list(self.bounds)
        if self.parent_ref is not None:
            out["parent"] = self.parent_ref
        if self.row_context:
            out["row"] = self.row_context
        if self.section_context:
            out["section"] = self.section_context
        if self.sheet_context:
            out["sheet"] = self.sheet_context
        if self.actions:
            out["actions"] = list(self.actions)
        if self.inferred_fields:
            out["inferred"] = list(self.inferred_fields)
        if self.disagreement:
            out["disagreement"] = self.disagreement
        if self.external_process:
            out["external_process"] = True
        return out

    def to_compact_line(self) -> str:
        parts = [self.ref, self.role]
        if self.label:
            parts.append(self.label[:60])
        elif self.identifier:
            parts.append(f"#{self.identifier}")
        if self.focused:
            parts.append("focused")
        if self.enabled is True:
            parts.append("enabled")
        elif self.enabled is False:
            parts.append("disabled")
        if self.selected:
            parts.append("selected")
        if self.redacted:
            parts.append("secure(redacted)")
        elif self.value is not None and len(self.value) > 0:
            parts.append("value present")
        elif self.placeholder:
            parts.append(f"placeholder={self.placeholder[:24]}")
        if self.sheet_context:
            parts.append(f"inside {self.sheet_context}")
        elif self.row_context:
            parts.append(f"in {self.row_context}")
        if self.disagreement:
            parts.append(f"conflict={self.disagreement}")
        return "  ".join(parts)

    def semantic_key(self) -> tuple[Any, ...]:
        """Identity fingerprint for diffing and cross-snapshot re-resolution."""
        return (
            self.role,
            self.identifier,
            self.label,
            self.row_context,
            self.sheet_context,
            self.external_process,
        )


@dataclass(frozen=True)
class ScreenSnapshot:
    observation_id: str
    observation_seq: int
    input_generation: int
    frame_id: str | None
    geometry: ScreenGeometry
    app: dict[str, Any]
    timestamps: dict[str, Any]
    keyboard_visible: bool
    keyboard_bounds: tuple[float, float, float, float] | None
    modal_state: ModalState
    interruptions: tuple[str, ...]
    coverage_warnings: tuple[str, ...]
    sources_used: tuple[str, ...]
    controls: tuple[ControlNode, ...]
    compact_refs: tuple[str, ...]
    redactions_applied: int = 0
    content_trust: str = "untrusted_app_content"

    def by_ref(self) -> dict[str, ControlNode]:
        return {c.ref: c for c in self.controls}

    def get(self, ref: str) -> ControlNode | None:
        for c in self.controls:
            if c.ref == ref:
                return c
        return None

    def compact_controls(self) -> list[ControlNode]:
        lookup = self.by_ref()
        return [lookup[r] for r in self.compact_refs if r in lookup]

    def subtree(self, root_ref: str, *, max_nodes: int = 64) -> list[ControlNode]:
        lookup = self.by_ref()
        if root_ref not in lookup:
            return []
        out: list[ControlNode] = []
        stack = [root_ref]
        seen: set[str] = set()
        while stack and len(out) < max_nodes:
            cur = stack.pop(0)
            if cur in seen or cur not in lookup:
                continue
            seen.add(cur)
            node = lookup[cur]
            out.append(node)
            stack.extend(node.child_refs)
        return out

    def controls_in_region(self, box: tuple[float, float, float, float]) -> list[ControlNode]:
        hits: list[ControlNode] = []
        for c in self.controls:
            b = c.visible_bounds or c.bounds
            if b is not None and _box_intersection(b, box) is not None:
                hits.append(c)
        return hits

    def safe_diagnostic_summary(self) -> dict[str, Any]:
        """Log-safe summary containing zero raw AX trees and zero private text (Item 18)."""
        return {
            "observation_id": self.observation_id,
            "input_generation": self.input_generation,
            "frame_id": self.frame_id,
            "app_bundle": self.app.get("bundle_id"),
            "geometry": self.geometry.to_dict(),
            "keyboard_visible": self.keyboard_visible,
            "modal_state": self.modal_state,
            "interruptions": list(self.interruptions),
            "coverage_warnings": list(self.coverage_warnings),
            "sources_used": list(self.sources_used),
            "total_controls": len(self.controls),
            "compact_controls": len(self.compact_refs),
            "redactions_applied": self.redactions_applied,
            "timestamps": dict(self.timestamps),
        }

    def render_summary_text(self) -> str:
        app_name = self.app.get("name") or self.app.get("bundle_id") or "Unknown"
        status_bits = [self.observation_id, str(app_name)]
        if self.modal_state != "none":
            status_bits.append(f"modal={self.modal_state}")
        if self.keyboard_visible:
            status_bits.append("keyboard visible")
        if self.interruptions:
            status_bits.append("blocked=" + ",".join(self.interruptions))
        header = "  |  ".join(status_bits)
        lines = [header]
        for ctrl in self.compact_controls():
            lines.append(ctrl.to_compact_line())
        return "\n".join(lines)


def detect_interruptions(
    *,
    ax_tree: AXTreeSnapshot | None,
    screen: Any | None,
    expected_bundle: str | None = None,
    keyboard_visible: bool = False,
) -> tuple[ModalState, tuple[str, ...], tuple[str, ...]]:
    """Detect system sheets, alerts, auth prompts, banners, and app mismatches (Item 16)."""
    interruptions: list[str] = []
    warnings: list[str] = []
    modal_state: ModalState = "none"

    ocr_text = screen.text() if screen is not None and hasattr(screen, "text") else ""
    ax_texts: list[str] = []
    has_sheet = False
    has_alert = False
    if ax_tree is not None:
        for node in ax_tree.nodes:
            if node.role == "sheet":
                has_sheet = True
            if node.role_description and "alert" in node.role_description.casefold():
                has_alert = True
            if node.label:
                ax_texts.append(node.label)
            if node.value:
                ax_texts.append(node.value)
        if ax_tree.mode == "explicit_snapshot":
            warnings.append("single_app_ax_tree_may_omit_system_overlays")
        if expected_bundle and ax_tree.apps:
            front_bundle = ax_tree.apps[0].bundle_id
            if front_bundle and front_bundle != expected_bundle:
                interruptions.append(f"front_app_changed:{front_bundle}")

    combined = "\n".join([ocr_text, *ax_texts])
    if _AUTH_RE.search(combined):
        modal_state = "auth"
        interruptions.append("authentication_prompt")
    elif has_alert or _ALERT_RE.search(combined):
        modal_state = "alert"
        interruptions.append("system_alert")
    elif has_sheet:
        modal_state = "sheet"

    # Top banner detection from OCR lines below the status bar (ignore clock, 5G signal, and back-to-app links)
    if screen is not None and hasattr(screen, "lines"):
        geom = getattr(screen, "geometry", DEFAULT_GEOMETRY)
        banner_lines = [
            ln.text for ln in screen.lines
            if ln.box[1] >= geom.status_bar_height and ln.box[3] <= geom.banner_bottom and len(ln.text.strip()) >= 8
        ]
        if len(banner_lines) >= 2 and modal_state == "none":
            modal_state = "banner"
            warnings.append("possible_top_banner")

    if keyboard_visible:
        warnings.append("keyboard_covering_lower_viewport")

    return modal_state, tuple(dict.fromkeys(interruptions)), tuple(dict.fromkeys(warnings))


def _detect_keyboard(
    ax_tree: AXTreeSnapshot | None,
    screen: Any | None,
    geometry: ScreenGeometry,
) -> tuple[bool, tuple[float, float, float, float] | None]:
    key_boxes: list[tuple[float, float, float, float]] = []
    if ax_tree is not None:
        for node in ax_tree.nodes:
            if node.role == "key" or "keyboard_key" in node.traits:
                box = _rect_to_box(node.frame)
                if box is not None and box[1] >= geometry.height * 0.48:
                    key_boxes.append(box)
        if len(key_boxes) >= 6:
            return True, (
                min(b[0] for b in key_boxes),
                min(b[1] for b in key_boxes),
                max(b[2] for b in key_boxes),
                max(b[3] for b in key_boxes),
            )
    if screen is not None and hasattr(screen, "lines"):
        lower = [ln for ln in screen.lines if ln.center[1] >= geometry.height * 0.58]
        single_char_keys = [ln for ln in lower if len(ln.text.strip()) == 1 and ln.text.strip().isalpha()]
        special_keys = [ln for ln in lower if _KEYBOARD_HINT_RE.match(ln.text.strip())]
        if len(single_char_keys) >= 8 and len(special_keys) >= 1:
            boxes = [ln.box for ln in single_char_keys + special_keys]
            return True, (
                0.0,
                round(min(b[1] for b in boxes) - 12.0, 1),
                float(geometry.width),
                float(geometry.height),
            )
    return False, None


def _normalize_sheet_offset(
    ax_tree: AXTreeSnapshot,
    geometry: ScreenGeometry,
) -> tuple[dict[str, tuple[float, float]], list[str]]:
    """Detect sheet-local coordinates (Item 15) and return per-node `(dx, dy)` offsets."""
    offsets: dict[str, tuple[float, float]] = {}
    warnings: list[str] = []
    by_id = ax_tree.by_id()
    for node in ax_tree.nodes:
        if node.role != "sheet" or node.frame is None:
            continue
        sx, sy, sw, sh = node.frame
        if sy < 40 or sw <= 0 or sh <= 0:
            continue
        # Check if direct children look sheet-local (y near 0 while sheet starts far below top)
        child_ys = [
            by_id[cid].frame[1]
            for cid in node.children
            if cid in by_id and by_id[cid].frame is not None
        ]
        if child_ys and min(child_ys) < sy - 20 and max(child_ys) <= sh + 20:
            warnings.append("normalized_sheet_local_coordinates")
            stack = list(node.children)
            seen: set[str] = set()
            while stack:
                cid = stack.pop()
                if cid in seen or cid not in by_id:
                    continue
                seen.add(cid)
                offsets[cid] = (sx, sy)
                stack.extend(by_id[cid].children)
    return offsets, warnings


def build_snapshot(
    *,
    observation_seq: int,
    input_generation: int,
    frame_id: str | None = None,
    geometry: ScreenGeometry = DEFAULT_GEOMETRY,
    ax_tree: AXTreeSnapshot | None = None,
    screen: Any | None = None,
    expected_bundle: str | None = None,
    text_limit: int = 240,
    display_orientation: str = "rot0",
    include_keyboard_keys: bool = False,
) -> ScreenSnapshot:
    """Fuse native AX tree + Mirror/still Vision screen into one unified ScreenSnapshot."""
    t0 = time.monotonic()
    if display_orientation != "rot0":
        raise ValueError(f"Unsupported display transformation: {display_orientation}")

    obs_id = f"s{observation_seq}"
    viewport = (0.0, 0.0, float(geometry.width), float(geometry.height))
    keyboard_visible, keyboard_bounds = _detect_keyboard(ax_tree, screen, geometry)
    modal_state, interruptions, coverage_warnings_list = detect_interruptions(
        ax_tree=ax_tree,
        screen=screen,
        expected_bundle=expected_bundle,
        keyboard_visible=keyboard_visible,
    )
    warnings = list(coverage_warnings_list)
    sources_used: list[str] = []

    app_info: dict[str, Any] = {}
    if ax_tree is not None:
        sources_used.append("ax")
        warnings.extend(ax_tree.warnings)
        if ax_tree.truncated:
            warnings.append("ax_tree_truncated")
        if ax_tree.apps:
            app_info = ax_tree.apps[0].to_dict()

    if screen is not None:
        sources_used.append("vision")

    controls: list[ControlNode] = []
    redactions = 0
    matched_ocr_indices: set[int] = set()
    ocr_lines = list(getattr(screen, "lines", ())) if screen is not None else []

    if ax_tree is not None:
        sheet_offsets, sheet_warnings = _normalize_sheet_offset(ax_tree, geometry)
        warnings.extend(sheet_warnings)
        id_to_ref = {node.node_id: f"{obs_id}:{idx + 1}" for idx, node in enumerate(ax_tree.nodes)}
        by_id = ax_tree.by_id()

        # Derive row/section/sheet context labels cleanly from ancestor chain
        row_counts: dict[str, int] = {}
        node_sheet: dict[str, str | None] = {}
        node_section: dict[str, str | None] = {}
        node_row: dict[str, str | None] = {}
        for node in ax_tree.nodes:
            parent_sheet = node_sheet.get(node.parent_ref if hasattr(node, "parent_ref") else node.parent_id)
            if node.role == "sheet":
                node_sheet[node.node_id] = node.label or "sheet"
            elif node.identifier and "composer" in node.identifier.casefold():
                node_sheet[node.node_id] = "composer"
            elif node.label and "composer" in node.label.casefold() and not node.actionable if hasattr(node, "actionable") else False:
                node_sheet[node.node_id] = "composer"
            else:
                node_sheet[node.node_id] = parent_sheet

            parent_sec = node_section.get(node.parent_id)
            if node.role == "header" and node.label:
                node_section[node.node_id] = node.label
            else:
                node_section[node.node_id] = parent_sec

            parent_row = node_row.get(node.parent_id)
            if parent_row:
                node_row[node.node_id] = parent_row
            elif node.role in ("group", "other", "generic") and node.frame and 28 <= node.frame[3] <= 140 and node.children:
                # Identify row label from first child text for repeated-row disambiguation
                first_label = next(
                    (by_id[c].label for c in node.children if c in by_id and by_id[c].label),
                    None,
                )
                if first_label:
                    row_counts[first_label] = row_counts.get(first_label, 0) + 1
                    idx_suffix = f" #{row_counts[first_label]}" if row_counts[first_label] > 1 else ""
                    node_row[node.node_id] = f"row:{first_label[:32]}{idx_suffix}"

        for idx, node in enumerate(ax_tree.nodes):
            ref = id_to_ref[node.node_id]
            raw_box = _rect_to_box(node.frame)
            if raw_box is not None and node.node_id in sheet_offsets:
                dx, dy = sheet_offsets[node.node_id]
                raw_box = (
                    round(raw_box[0] + dx, 1),
                    round(raw_box[1] + dy, 1),
                    round(raw_box[2] + dx, 1),
                    round(raw_box[3] + dy, 1),
                )
            vis_box = _box_intersection(raw_box, viewport) if raw_box is not None else None
            # Clip against keyboard if non-keyboard control lies behind keyboard
            if (
                vis_box is not None
                and keyboard_bounds is not None
                and node.role != "key"
                and "keyboard_key" not in node.traits
                and vis_box[3] > keyboard_bounds[1]
            ):
                clipped_y1 = min(vis_box[3], keyboard_bounds[1])
                vis_box = (vis_box[0], vis_box[1], vis_box[2], clipped_y1) if clipped_y1 > vis_box[1] else None

            secure = _is_secure_control(
                role=node.role,
                label=node.label,
                placeholder=node.placeholder,
                identifier=node.identifier,
                secure_flag=node.secure,
            )
            value, placeholder, val_is_placeholder = _distinct_value_vs_placeholder(
                node.value, node.placeholder, node.label
            )
            redacted = False
            if secure and value is not None:
                value = None
                redacted = True
                redactions += 1

            # Correlate with Vision OCR lines by geometry for fusion & disagreement detection (Item 14).
            # Skip full-screen application/container nodes so sparse AX trees preserve Vision fallback.
            source: Literal["ax", "vision", "fused"] = "ax"
            disagreement: str | None = None
            can_recheck_ax = False
            is_leaf_or_control = (not node.is_application) and (
                not node.children or node.role in ACTIONABLE_ROLES
            )
            if is_leaf_or_control and vis_box is not None and ocr_lines:
                overlapping: list[tuple[int, Any]] = []
                for oidx, line in enumerate(ocr_lines):
                    if _box_intersection(vis_box, line.box) is not None:
                        cx, cy = line.center
                        if vis_box[0] - 4 <= cx <= vis_box[2] + 4 and vis_box[1] - 4 <= cy <= vis_box[3] + 4:
                            overlapping.append((oidx, line))
                if overlapping:
                    source = "fused"
                    for oidx, _ in overlapping:
                        matched_ocr_indices.add(oidx)
                    # Check disagreement between AX label/value and Vision OCR text on actionable leaf.
                    # Only flag when OCR reads distinct multi-letter words (>=3 letters) so symbols
                    # like "+", "×", "=" never falsely conflict with spoken AX labels ("Add", "Equals").
                    if not node.children and node.label and not secure:
                        parts = [" ".join(ln.text.casefold().split()) for _, ln in overlapping]
                        ocr_joined = " ".join(parts)
                        ocr_letters = "".join(ch for ch in ocr_joined if ch.isalpha())
                        ax_norm = " ".join(node.label.casefold().split())
                        ax_val = (value or "").strip().casefold()
                        # A single accessible row can contain a title, preview and timestamp.
                        # Its title alone may be the visible part of a longer spoken label.
                        title = " ".join(node.label.splitlines()[0].casefold().split())
                        title_matches = len(title) >= 3 and title in parts
                        matches_label = title_matches or ax_norm in ocr_joined or ocr_joined in ax_norm
                        matches_val = bool(ax_val) and ((ax_val in ocr_joined) or (ocr_joined in ax_val))
                        # Empty text fields render their placeholder, which can differ from the AX label.
                        ax_ph = (placeholder or "").strip().casefold()
                        matches_ph = bool(ax_ph) and ((ax_ph in ocr_joined) or (ocr_joined in ax_ph))
                        if (
                            len(ax_norm) >= 3
                            and len(ocr_letters) >= 3
                            and not matches_label
                            and not matches_val
                            and not matches_ph
                        ):
                            disagreement = "ax_vision_text_mismatch"
                            can_recheck_ax = (
                                node.role in ("button", "tab", "link", "switch", "checkbox")
                                and node.translation is not None and not node.external_process
                                and not needs_review(node.label)
                                and not any(needs_review(part) or sensitive_field(part) for part in parts)
                            )
                            warnings.append(f"disagreement:{ref}")

            act_pt = node.activation_point
            if act_pt is not None and node.node_id in sheet_offsets:
                dx, dy = sheet_offsets[node.node_id]
                act_pt = (round(act_pt[0] + dx, 1), round(act_pt[1] + dy, 1))

            controls.append(
                ControlNode(
                    ref=ref,
                    role=node.role,
                    label=node.label[:text_limit] if node.label else None,
                    value=value[:text_limit] if value is not None else None,
                    hint=node.hint[:text_limit] if node.hint else None,
                    identifier=node.identifier,
                    placeholder=placeholder[:text_limit] if placeholder else None,
                    traits=node.traits,
                    enabled=node.enabled,
                    selected=node.selected,
                    focused=node.focused,
                    secure=True if secure else node.secure,
                    visible=node.visible if node.visible is not None else (vis_box is not None),
                    bounds=raw_box,
                    visible_bounds=vis_box,
                    activation_point=act_pt,
                    parent_ref=id_to_ref.get(node.parent_id) if node.parent_id else None,
                    child_refs=tuple(id_to_ref[c] for c in node.children if c in id_to_ref),
                    depth=node.depth,
                    row_context=node_row.get(node.node_id),
                    section_context=node_section.get(node.node_id),
                    sheet_context=node_sheet.get(node.node_id),
                    actions=node.actions,
                    source=source,
                    inferred_fields=node.inferred_fields,
                    disagreement=disagreement,
                    can_recheck_ax=can_recheck_ax,
                    external_process=node.external_process,
                    value_matches_placeholder=val_is_placeholder,
                    redacted=redacted,
                    ax_node=node,
                )
            )

    # Add Vision-only fallback controls for OCR lines not covered by AX (custom UI / sparse AX)
    next_idx = len(controls) + 1
    vision_added = 0
    for oidx, line in enumerate(ocr_lines):
        if oidx in matched_ocr_indices:
            continue
        box = tuple(round(float(v), 1) for v in line.box)
        vis_box = _box_intersection(box, viewport)
        if vis_box is None:
            continue
        text = line.text.strip()
        if not text:
            continue
        secure = sensitive_field(text)
        ref = f"{obs_id}:{next_idx}"
        next_idx += 1
        vision_added += 1
        controls.append(
            ControlNode(
                ref=ref,
                role="text",
                label=text[:text_limit] if not secure else None,
                secure=True if secure else None,
                visible=True,
                bounds=box,
                visible_bounds=vis_box,
                activation_point=(round(line.center[0], 1), round(line.center[1], 1)),
                depth=1,
                source="vision",
                inferred_fields=("role", "visible"),
                redacted=secure,
            )
        )
        if secure:
            redactions += 1

    if ax_tree is not None and len(ax_tree.nodes) <= 3 and vision_added >= 3:
        warnings.append("sparse_ax_tree_vision_fallback")

    # Build compact visible list (Item 11): suppress duplicate child text without dropping actionable parent
    # and filter individual software keyboard keys unless explicitly requested.
    by_ref = {c.ref: c for c in controls}
    has_non_key_controls = any(
        c.role not in ("application", "key") and c.visible is not False and c.visible_bounds is not None
        for c in controls
    )
    compact_refs: list[str] = []
    for c in controls:
        if c.role == "application":
            continue
        if c.visible is False or c.visible_bounds is None:
            continue
        if not include_keyboard_keys and has_non_key_controls and c.role == "key":
            continue
        # Drop pure decorative containers with no text, identifier, or actionable traits
        if not c.actionable and not c.label and not c.value and not c.identifier and not c.placeholder:
            continue
        # Suppress non-actionable child whose text duplicates its actionable parent
        if not c.actionable and c.parent_ref and c.parent_ref in by_ref:
            parent = by_ref[c.parent_ref]
            if parent.actionable and c.label and parent.label and c.label.strip().casefold() in parent.label.strip().casefold():
                continue
        compact_refs.append(c.ref)

    timestamps: dict[str, Any] = {
        "fused_ms": round((time.monotonic() - t0) * 1000.0, 2),
    }
    if screen is not None:
        timestamps["frame_ns"] = getattr(screen, "arrived_ns", None)
        timestamps["vision_ms"] = round(float(getattr(screen, "ocr_ms", 0.0)), 1)
    if ax_tree is not None:
        timestamps["ax_ms"] = round(ax_tree.latency_ms, 1)
        timestamps["ax_arrived_ns"] = ax_tree.arrived_ns
        timestamps["ax_mode"] = ax_tree.mode

    return ScreenSnapshot(
        observation_id=obs_id,
        observation_seq=observation_seq,
        input_generation=input_generation,
        frame_id=frame_id,
        geometry=geometry,
        app=app_info,
        timestamps=timestamps,
        keyboard_visible=keyboard_visible,
        keyboard_bounds=keyboard_bounds,
        modal_state=modal_state,
        interruptions=interruptions,
        coverage_warnings=tuple(dict.fromkeys(warnings)),
        sources_used=tuple(sources_used),
        controls=tuple(controls),
        compact_refs=tuple(compact_refs),
        redactions_applied=redactions,
    )


def diff_snapshots(previous: ScreenSnapshot, current: ScreenSnapshot) -> dict[str, Any]:
    """Compute compact changes_since delta (Item 17). Resends full snapshot if app/modal switched."""
    if previous.app.get("bundle_id") != current.app.get("bundle_id") or previous.modal_state != current.modal_state:
        return {
            "full_resend": True,
            "reason": "context_changed",
            "observation_id": current.observation_id,
            "elements": [c.to_compact_dict() for c in current.compact_controls()],
        }

    prev_map = {c.semantic_key(): c for c in previous.compact_controls()}
    cur_map = {c.semantic_key(): c for c in current.compact_controls()}
    added = [c.to_compact_dict() for k, c in cur_map.items() if k not in prev_map]
    removed = [c.ref for k, c in prev_map.items() if k not in cur_map]
    changed = []
    unchanged = 0
    for k, cur in cur_map.items():
        old = prev_map.get(k)
        if old is None:
            continue
        if (
            old.value != cur.value
            or old.enabled != cur.enabled
            or old.selected != cur.selected
            or old.focused != cur.focused
            or old.visible_bounds != cur.visible_bounds
        ):
            changed.append(cur.to_compact_dict())
        else:
            unchanged += 1

    return {
        "full_resend": False,
        "since_observation": previous.observation_id,
        "observation_id": current.observation_id,
        "added": added,
        "removed": removed,
        "changed": changed,
        "unchanged_count": unchanged,
    }


def crop_control_jpeg(screen: Any, control: ControlNode, *, pad: int = 10) -> tuple[str | None, str | None]:
    """Return a base64 JPEG crop for an uncertain icon, strictly blocking secure fields (Items 17 & 18)."""
    if control.secure or control.redacted:
        return None, "secure_field_crop_blocked"
    box = control.visible_bounds or control.bounds
    if box is None or screen is None or not hasattr(screen, "image"):
        return None, "crop_unavailable"
    # Also block if any overlapping OCR text looks like a sensitive field
    for line in getattr(screen, "lines", ()):
        if _box_intersection(box, line.box) is not None and sensitive_field(line.text):
            return None, "sensitive_region_crop_blocked"
    img = screen.image
    w, h = img.size
    x0 = max(0, int(box[0] - pad))
    y0 = max(0, int(box[1] - pad))
    x1 = min(w, int(box[2] + pad))
    y1 = min(h, int(box[3] + pad))
    if x1 <= x0 or y1 <= y0:
        return None, "empty_crop"
    buf = BytesIO()
    img.crop((x0, y0, x1, y1)).save(buf, "JPEG", quality=88)
    return base64.b64encode(buf.getvalue()).decode("ascii"), None


def provider_disclosure(
    provider: str,
    *,
    sends_screenshots: bool = False,
    sends_text: bool = False,
    sends_voice: bool = False,
    local_only: bool = False,
) -> dict[str, Any]:
    """Explicit provider data-egress disclosure structure (Item 18)."""
    egress = []
    if sends_screenshots:
        egress.append("screenshots")
    if sends_text:
        egress.append("screen_text")
    if sends_voice:
        egress.append("voice_audio")
    return {
        "provider": provider,
        "local_only": local_only,
        "off_device_data": [] if local_only else egress,
        "requires_consent": (not local_only) and bool(egress),
    }


class RefRegistry:
    """Tracks bounded snapshot history and safely resolves short refs (`s42:7`) (Item 12)."""

    def __init__(self, *, max_history: int = 16):
        self._max_history = max_history
        self._seq = 0
        self._history: list[ScreenSnapshot] = []
        self._by_obs: dict[str, ScreenSnapshot] = {}

    @property
    def latest(self) -> ScreenSnapshot | None:
        return self._history[-1] if self._history else None

    def next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def record(self, snapshot: ScreenSnapshot) -> ScreenSnapshot:
        self._history.append(snapshot)
        self._by_obs[snapshot.observation_id] = snapshot
        while len(self._history) > self._max_history:
            dropped = self._history.pop(0)
            self._by_obs.pop(dropped.observation_id, None)
        return snapshot

    def get_snapshot(self, observation_id: str) -> ScreenSnapshot | None:
        return self._by_obs.get(observation_id)

    def invalidate(self) -> None:
        """Drop cached snapshots after disconnect, manual takeover, or geometry change."""
        self._history.clear()
        self._by_obs.clear()

    def resolve_ref(
        self,
        ref: str,
        current: ScreenSnapshot | None = None,
        *,
        allow_reresolve: bool = True,
    ) -> tuple[ControlNode, bool]:
        """Resolve `s<N>:<k>` against `current` snapshot.

        Returns `(control, re_resolved)`. Never reuses the numeric suffix against a
        different screen; raises `StaleReferenceError` if ambiguous or gone.
        """
        if not isinstance(ref, str) or ":" not in ref or not ref.startswith("s"):
            raise StaleReferenceError("invalid_reference", f"Malformed control reference: {ref!r}")
        obs_id, _ = ref.split(":", 1)
        active = current or self.latest
        if active is None:
            raise StaleReferenceError("stale_reference", "No active screen snapshot; call observe first.")

        # Direct match on current snapshot
        if obs_id == active.observation_id:
            node = active.get(ref)
            if node is None:
                raise StaleReferenceError("unknown_reference", f"Reference {ref} does not exist on {obs_id}")
            return node, False

        # Different snapshot: NEVER index by number; look up original node and semantically re-resolve
        origin_snap = self._by_obs.get(obs_id)
        if origin_snap is None or not allow_reresolve:
            raise StaleReferenceError(
                "stale_reference",
                f"Reference {ref} belongs to an expired screen (current is {active.observation_id}). Observe again.",
            )
        origin = origin_snap.get(ref)
        if origin is None:
            raise StaleReferenceError("stale_reference", f"Reference {ref} was not found in snapshot {obs_id}")

        # Never silently re-resolve consequential actions across screen transitions
        if origin.label and needs_review(origin.label):
            raise StaleReferenceError(
                "stale_reference",
                f"Consequential control {ref} ({origin.label}) requires a fresh observation before acting.",
            )

        if origin_snap.app.get("bundle_id") != active.app.get("bundle_id"):
            raise StaleReferenceError(
                "stale_reference",
                f"App changed since {obs_id}; reference {ref} is stale.",
            )

        candidates: list[tuple[int, ControlNode]] = []
        for cand in active.controls:
            if cand.visible is False or cand.visible_bounds is None:
                continue
            if cand.role != origin.role:
                continue
            score = 0
            if origin.identifier and cand.identifier == origin.identifier:
                score += 6
            if origin.label and cand.label == origin.label:
                score += 4
            if origin.row_context and cand.row_context == origin.row_context:
                score += 2
            if origin.sheet_context and cand.sheet_context == origin.sheet_context:
                score += 2
            if score >= 4:
                candidates.append((score, cand))

        candidates.sort(key=lambda pair: pair[0], reverse=True)
        if len(candidates) == 1 or (len(candidates) > 1 and candidates[0][0] > candidates[1][0]):
            return candidates[0][1], True

        alts = [
            {"ref": c.ref, "role": c.role, "label": c.label, "identifier": c.identifier, "score": s}
            for s, c in candidates[:5]
        ]
        raise StaleReferenceError(
            "stale_reference",
            f"Reference {ref} could not be uniquely re-resolved on {active.observation_id}.",
            alternatives=alts,
        )


def format_snapshot_view(
    snapshot: ScreenSnapshot,
    *,
    view: ViewMode = "elements",
    previous: ScreenSnapshot | None = None,
    include_text_summary: bool = True,
) -> dict[str, Any]:
    """Render structured MCP payload for opt-in views (Item 17)."""
    base: dict[str, Any] = {
        "observation_id": snapshot.observation_id,
        "input_generation": snapshot.input_generation,
        "frame_id": snapshot.frame_id,
        "app": snapshot.app,
        "geometry": snapshot.geometry.to_dict(),
        "timestamps": snapshot.timestamps,
        "keyboard_visible": snapshot.keyboard_visible,
        "modal_state": snapshot.modal_state,
        "sources": list(snapshot.sources_used),
        "content_trust": snapshot.content_trust,
    }
    if snapshot.interruptions:
        base["interruptions"] = list(snapshot.interruptions)
    if snapshot.coverage_warnings:
        base["coverage_warnings"] = list(snapshot.coverage_warnings)
    if snapshot.redactions_applied:
        base["redactions_applied"] = snapshot.redactions_applied

    if view == "image":
        base["view"] = "image"
        return base

    if view == "changes_since":
        base["view"] = "changes_since"
        if previous is None:
            base["full_resend"] = True
            base["reason"] = "missing_previous_observation"
            base["elements"] = [c.to_compact_dict() for c in snapshot.compact_controls()]
            if include_text_summary:
                base["summary"] = snapshot.render_summary_text()
        else:
            base["delta"] = diff_snapshots(previous, snapshot)
        return base

    # "elements" or "combined"
    base["view"] = view
    base["elements"] = [c.to_compact_dict() for c in snapshot.compact_controls()]
    base["total_controls"] = len(snapshot.controls)
    if include_text_summary:
        base["summary"] = snapshot.render_summary_text()
    return base
