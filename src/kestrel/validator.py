"""Pure-stdlib schema and action validator for Kestrel.

Validates every action against the active ScreenGeometry before any device call.
Replaces private plugin schema validators with a small self-contained validator.
"""

from .config import ACTIONS, DEFAULT_MS, MAX_MS, needs_review
from .geometry import DEFAULT_GEOMETRY, MAX_SUPPORTED_HEIGHT, MAX_SUPPORTED_WIDTH, ScreenGeometry
from .plans import bind, checked_expectation, semantic_target
from .routines import NAMES, expand

BOOL = {"type": "boolean"}


def string(description: str | None = None, max_length: int = 1000, enum: list[str] | None = None) -> dict:
    schema: dict = {"type": "string", "minLength": 1, "maxLength": max_length}
    if description:
        schema["description"] = description
    if enum is not None:
        schema["enum"] = list(enum)
    return schema


def num(minimum: int, maximum: int, kind: str = "integer", description: str | None = None) -> dict:
    schema: dict = {"type": kind, "minimum": minimum, "maximum": maximum}
    if description:
        schema["description"] = description
    return schema


def obj(properties: dict, required: list[str] | None = None) -> dict:
    schema: dict = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        schema["required"] = list(required)
    return schema


def validate_schema(value, schema: dict, path: str = "$") -> None:
    """Strict JSON Schema subset validator for Kestrel action payloads."""
    if "oneOf" in schema:
        errors = []
        for branch in schema["oneOf"]:
            try:
                validate_schema(value, branch, path)
                return
            except ValueError as exc:
                errors.append(str(exc))
        raise ValueError(errors[0] if errors else f"{path}: did not match any schema branch")
    stype = schema.get("type")
    if stype == "boolean":
        if not isinstance(value, bool):
            raise ValueError(f"{path}: expected boolean")
        return
    if stype == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{path}: expected integer")
        if "minimum" in schema and value < schema["minimum"]:
            raise ValueError(f"{path}: value {value} below minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise ValueError(f"{path}: value {value} above maximum {schema['maximum']}")
        return
    if stype == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{path}: expected number")
        if "minimum" in schema and value < schema["minimum"]:
            raise ValueError(f"{path}: value {value} below minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise ValueError(f"{path}: value {value} above maximum {schema['maximum']}")
        return
    if stype == "string":
        if not isinstance(value, str):
            raise ValueError(f"{path}: expected string")
        if "minLength" in schema and len(value) < schema["minLength"]:
            raise ValueError(f"{path}: string too short")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise ValueError(f"{path}: string too long")
        if "enum" in schema and value not in schema["enum"]:
            raise ValueError(f"{path}: invalid value {value!r}")
        return
    if stype == "array":
        if not isinstance(value, list):
            raise ValueError(f"{path}: expected array")
        if "minItems" in schema and len(value) < schema["minItems"]:
            raise ValueError(f"{path}: expected at least {schema['minItems']} items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise ValueError(f"{path}: expected at most {schema['maxItems']} items")
        item_schema = schema.get("items")
        if item_schema:
            for idx, item in enumerate(value):
                validate_schema(item, item_schema, f"{path}[{idx}]")
        return
    if stype == "object":
        if not isinstance(value, dict):
            raise ValueError(f"{path}: expected object")
        props = schema.get("properties", {})
        for req in schema.get("required", ()):
            if req not in value:
                raise ValueError(f"{path}: missing required field {req!r}")
        if schema.get("additionalProperties") is False:
            extra = sorted(set(value) - set(props))
            if extra:
                raise ValueError(f"{path}: unexpected field(s) {extra}")
        for key, item in value.items():
            if key in props:
                validate_schema(item, props[key], f"{path}.{key}")
        return


OPS = (
    "setup",
    "prepare_message",
    "verify_field",
    "verified_tap",
    "select",
    "wait_for",
    "read_list",
    "search",
    "back",
    "inspect_failure",
    "routine",
    "inspect",
    "control",
    "sample",
    "batch",
    "goal",
    "set_all",
    "help",
    "stop",
    "close",
    "apps",
    "read_clipboard",
    "pick",
    "observe",
    "launch",
    "tap",
    "swipe",
    "type",
)

STEP_OPS = ("launch", "tap", "swipe", "type", "observe")

ALLOWED = {
    "help": set(),
    "stop": set(),
    "close": set(),
    "apps": {"query"},
    "read_clipboard": set(),
    "pick": {"frame", "guard", "x", "y", "value", "direction", "max_swipes"},
    "observe": {"expect", "wait_ms", "stable_ms", "mask_top", "view", "since_observation", "ax"},
    "launch": {"bundle", "app", "expect"},
    "tap": {
        "frame",
        "ref",
        "role",
        "exact_label",
        "identifier",
        "state",
        "within",
        "label",
        "near",
        "region",
        "index",
        "offset_x",
        "offset_y",
        "x",
        "y",
        "guard",
        "navigation",
        "strict",
        "expect",
        "prefer_region",
        "field_box",
        "text",
        "authorized",
        "context_box",
        "source_box",
        "approval_id",
    },
    "swipe": {
        "frame",
        "direction",
        "x",
        "y",
        "to_x",
        "to_y",
        "until",
        "max_swipes",
        "region",
        "guard",
        "navigation",
        "strict",
        "expect",
        "duration_ms",
        "count",
        "collect",
    },
    "type": {
        "clipboard",
        "frame",
        "ref",
        "role",
        "exact_label",
        "identifier",
        "state",
        "within",
        "mode",
        "multiline",
        "text",
        "label",
        "near",
        "region",
        "index",
        "offset_x",
        "offset_y",
        "x",
        "y",
        "focused",
        "guard",
        "strict",
        "expect",
        "field_box",
    },
    "routine": {"routine", "guard", "count", "direction", "label", "text"},
    "inspect": {"region", "codes", "switches", "label", "x", "y", "to_x", "to_y", "ref", "subtree", "crop_ref"},
    "control": {
        "action",
        "frame",
        "guard",
        "strict",
        "x",
        "y",
        "text",
        "expect",
        "to_x",
        "to_y",
        "duration_ms",
        "clipboard",
        "approval_id",
    },
    "sample": {"count", "interval_ms", "region", "label"},
    "inspect_failure": set(),
    "back": {"frame", "guard", "expect"},
    "read_list": {"guard", "direction", "count"},
    "search": {"label", "text", "guard"},
    "select": {"labels", "guard", "region", "expect", "budget_ms"},
    "verify_field": {"guard", "text", "frame", "x", "y", "field_box", "context_box"},
    "verified_tap": {
        "frame",
        "guard",
        "text",
        "field_box",
        "x",
        "y",
        "context_box",
        "authorized",
        "approval_id",
    },
    "set_all": {
        "scope",
        "target",
        "desired",
        "max_actions",
        "max_scrolls",
        "stop_on_ambiguity",
        "scroll_direction",
        "verify_timeout_s",
        "settle_ms",
    },
    "goal": {
        "scope",
        "goal_action",
        "target",
        "precondition",
        "postcondition",
        "desired",
        "text",
        "mode",
        "clipboard",
        "verify_timeout_s",
        "settle_ms",
        "approval_id",
    },
}

FIELD_REQUIRED = {"guard", "text", "frame", "x", "y", "field_box"}

for _op in STEP_OPS:
    ALLOWED[_op].update({"require", "absent", "changed", "when", "save", "prefix", "subtract", "use"})
for _op in ("tap", "observe", "launch", "swipe"):
    ALLOWED[_op].update({"stable_ms", "wait_region", "any_of", "wait_box", "remember_box", "verify_box"})
ALLOWED["wait_for"] = ALLOWED["observe"] | {"region"}

COMMON_PROPS = {
    **{
        key: {
            "type": "array",
            "items": num(0, MAX_SUPPORTED_HEIGHT, "integer"),
            "minItems": 4,
            "maxItems": 4,
            "description": "Current screen bounds [left,top,right,bottom] in portrait points",
        }
        for key in ("field_box", "wait_box", "context_box", "remember_box", "verify_box", "source_box")
    },
    "authorized": BOOL,
    "approval_id": string("Engine-issued approval identifier from host decision"),
    "labels": {
        "type": "array",
        "items": string("Exact visible item label"),
        "minItems": 2,
        "maxItems": 8,
        "description": "select: items to tap in order, each changing visibly",
    },
    "prefer_region": BOOL,
    "wait_region": string(
        "Scope result checks independently of the tap", enum=["top", "middle", "bottom"]
    ),
    "routine": string(enum=list(NAMES)),
    "action": string(enum=list(ACTIONS)),
    "codes": BOOL,
    "switches": BOOL,
    "clipboard": BOOL,
    "mask_top": num(1, 350, "integer"),
    "duration_ms": num(80, 2500, "integer"),
    "interval_ms": num(200, 2000, "integer"),
    "count": num(1, 8, "integer"),
    "collect": BOOL,
    "wait_ms": num(200, 20000, "integer"),
    "stable_ms": num(100, 4000, "integer"),
    "absent": string("Exact line that must disappear"),
    "changed": BOOL,
    "any_of": {"type": "array", "items": string(), "minItems": 1, "maxItems": 8},
    "require": {"type": "array", "items": string(), "minItems": 1, "maxItems": 8},
    "when": string("Run batch step only on exact visible line"),
    "use": string("Expect an exact earlier saved value", 32),
    "save": string("Batch variable name", 32),
    "prefix": string("Extract unique row following this prefix"),
    "subtract": string("Subtract an earlier saved amount", 32),
    "bundle": string("Installed bundle ID"),
    "app": string("Installed app display name to resolve and launch directly"),
    "label": string("Visible text to locate live on screen (exact, normalized, or substring)"),
    "near": string("Nearby text to disambiguate label or anchor an unlabeled icon"),
    "region": string("Optional screen slice to narrow lookup", enum=["top", "middle", "bottom"]),
    "index": num(0, 20, "integer"),
    "offset_x": num(-400, 400, "integer"),
    "offset_y": num(-400, 400, "integer"),
    "direction": string("Swipe finger direction", enum=["up", "down", "left", "right"]),
    "until": string("Scroll in direction until this text appears"),
    "max_swipes": num(1, 8, "integer"),
    "value": string("Picker value to bring into the selection band, as displayed"),
    "focused": {**BOOL, "description": "Already focused only. Requires frame, guard, x, y. Prefer type(label,text)."},
    "guard": string("Optional visible text required on screen (required for strict or navigation)"),
    "navigation": string("Moving media only: second unique exact overlay text. Never for submissions."),
    "strict": BOOL,
    "view": string(
        "Opt-in observation view. Omit for legacy image + lines.",
        enum=["legacy", "elements", "image", "combined", "changes_since"],
    ),
    "since_observation": string("Prior observation_id for changes_since view", 32),
    "ax": string(
        "Optional native accessibility mode for observe",
        enum=["auto", "off", "snapshot", "dump"],
    ),
    "ref": string("Snapshot control reference such as s42:7", 32),
    "crop_ref": string("Return a safe icon crop for a non-secure control ref", 32),
    "subtree": BOOL,
    "role": string("Semantic control role (e.g. button, text_field, switch, sheet)", 48),
    "exact_label": string("Exact accessible label to match", 256),
    "identifier": string("Accessibility identifier to match", 256),
    "within": string("Container, sheet, section, or row context name", 128),
    "state": obj({"enabled": BOOL, "selected": BOOL, "focused": BOOL}),
    "mode": string("Text entry mode. Replace requires an empty field.", enum=["replace", "append"]),
    "multiline": {**BOOL, "description": "type only. Allow line breaks, up to 1000 characters. Pastes, so it needs clipboard permission."},
    "expect": {
        "oneOf": [
            string("Optional text expected after action or to wait for"),
            obj(
                {
                    "role": string("Expected semantic role", 48),
                    "label": string("Expected label", 256),
                    "label_equals": string("Exact expected label", 256),
                    "label_contains": string("Substring expected in label", 256),
                    "value": string("Exact expected value", 256),
                    "value_equals": string("Exact expected value", 256),
                    "value_contains": string("Explicit substring expected in value", 256),
                    "value_empty": BOOL,
                    "checked": BOOL,
                    "enabled": BOOL,
                    "selected": BOOL,
                    "focused": BOOL,
                    "visible": BOOL,
                    "identifier": string("Expected accessibility identifier", 256),
                    "ref": string("Expected control ref", 32),
                    "absent": string("Expected text or role to disappear", 256),
                    "modal_state": string("Expected modal state", 32),
                    "bundle_id": string("Expected foreground bundle ID", 256),
                    "pixel_changed": BOOL,
                    "allow_unverifiable": BOOL,
                }
            ),
        ]
    },
    "text": string("Printable text. Automatic paste requires host consent.", 1000),
    **{
        k: num(0, (MAX_SUPPORTED_WIDTH - 1) if k.endswith("x") else (MAX_SUPPORTED_HEIGHT - 1), "integer")
        for k in ("x", "y", "to_x", "to_y")
    },
}

TYPED_CONDITION_SCHEMA = obj(
    {
        "role": string("Expected semantic role", 48),
        "label": string("Expected label", 256),
        "label_equals": string("Exact expected label", 256),
        "label_contains": string("Substring expected in label", 256),
        "value": string("Exact expected value", 256),
        "value_equals": string("Exact expected value", 256),
        "value_contains": string("Explicit substring expected in value", 256),
        "value_empty": BOOL,
        "checked": BOOL,
        "enabled": BOOL,
        "selected": BOOL,
        "focused": BOOL,
        "visible": BOOL,
        "identifier": string("Expected accessibility identifier", 256),
        "ref": string("Expected control ref", 32),
        "absent": string("Expected text or role to disappear", 256),
        "modal_state": string("Expected modal state", 32),
        "bundle_id": string("Expected foreground bundle ID", 256),
        "pixel_changed": BOOL,
        "allow_unverifiable": BOOL,
    }
)

TARGET_SELECTOR_SCHEMA = obj(
    {
        "ref": string("Snapshot control reference such as s42:7", 32),
        "role": string("Semantic control role (e.g. switch, button, text_field)", 48),
        "label": string("Substring label selector", 256),
        "exact_label": string("Exact label selector", 256),
        "identifier": string("Accessibility identifier selector", 256),
        "within": string("Container, row, section, or sheet context", 128),
        "checked": BOOL,
        "enabled": BOOL,
        "selected": BOOL,
        "focused": BOOL,
        "index": num(0, 20, "integer"),
        "region": {
            "type": "array",
            "items": num(0, MAX_SUPPORTED_HEIGHT, "integer"),
            "minItems": 4,
            "maxItems": 4,
        },
    }
)

STEP_SCHEMA = obj({"op": string(enum=[*STEP_OPS, "wait_for"]), **COMMON_PROPS}, ["op"])

SCHEMA = obj(
    {
        "op": string("Default to batch for the longest predictable path. Keep consequential actions separate. setup pairs or checks a phone during onboarding only.", enum=list(OPS)),
        "enable_wifi": {**BOOL, "description": "setup only. Enable persistent wireless connections over USB if explicitly requested."},
        "recipient": string("prepare_message only. Exact visible recipient, excluding mute icons and navigation chevrons."),
        "query": string("App name or ID fragment"),
        "frame": string("Latest frame token (required for raw x,y or strict; optional for live label/direction)"),
        "capture": string("Omit for default Mirror video on USB and Wi-Fi. Mirror blocks the camera and microphone, so use still for camera, microphone, playback or call steps. Passing a different value switches the open session in place. Still cannot type or drag.", enum=["video", "still"]),
        "close": BOOL,
        "scope": string("Routing hint only, not a screen guard. Verify the app first.", 128),
        "goal_action": string("Action kind for op=goal", enum=["tap", "type"]),
        "target": TARGET_SELECTOR_SCHEMA,
        "precondition": TYPED_CONDITION_SCHEMA,
        "postcondition": TYPED_CONDITION_SCHEMA,
        "desired": TYPED_CONDITION_SCHEMA,
        "max_actions": num(1, 32, "integer", "set_all only. Hard action cap for bounded list goals"),
        "max_scrolls": num(0, 16, "integer", "Total swipes including finding the starting edge. Zero covers visible rows only."),
        "stop_on_ambiguity": BOOL,
        "scroll_direction": string("Swipe direction while scanning a list in set_all", enum=["up", "down"]),
        "verify_timeout_s": num(0, 10, "number", "Condition wait timeout in seconds for goal verification"),
        "settle_ms": num(50, 4000, "number", "Visual settle threshold in milliseconds"),
        **COMMON_PROPS,
        "inputs": {"type": "array", "items": string(), "minItems": 1, "maxItems": 12},
        "final_only": {**BOOL, "description": "Batch defaults to final image plus all receipts unless collecting. Set false for intermediate images."},
        "anticipate": BOOL,
        "steps": {"type": "array", "items": STEP_SCHEMA, "minItems": 1,
                  "description": "Combine predictable launch, tap, type, swipe and wait steps in one call. Stop at a choice or review. Up to 32 actions including repeats."},
        "budget_ms": {
            **num(1, MAX_MS, "integer"),
            "default": DEFAULT_MS,
            "description": "Batch time for starting new actions. In-flight input finishes safely.",
        },
    },
    ["op"],
)


def _has_semantic_target(step: dict) -> bool:
    return bool(
        step.get("ref")
        or step.get("role")
        or step.get("exact_label")
        or step.get("identifier")
    )


def _needs_frame(step: dict) -> bool:
    op = step["op"]
    if step.get("strict") or step.get("navigation"):
        return True
    if op == "tap":
        return not step.get("label") and not step.get("near") and not _has_semantic_target(step)
    if op == "type":
        return (
            not step.get("label")
            and not step.get("near")
            and not step.get("focused")
            and not _has_semantic_target(step)
        )
    return False


def _overlaps(a, b) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def normalize(args: dict, notes: list[str], geometry: ScreenGeometry = DEFAULT_GEOMETRY) -> dict:
    """Rewrite harmless near-misses seen in real chats, and say so. Never adds authority."""
    a = dict(args)
    op = a.get("op")
    if op == "verified_tap" and a.get("strict") is True:
        a.pop("strict")
        notes.append("verified_tap already enforces strict=true")
    if op not in ("observe", "sample", "wait_for") and "wait_ms" in a:
        a.pop("wait_ms")
        notes.append(f"{op} ignores wait_ms; it already waits up to 3 s for expect or stable_ms")
    if op == "control" and a.get("action") in ("back", "home", "app_switcher", *geometry.system_swipes):
        for k, v in (("x", 1), ("y", geometry.default_back_y), ("strict", True)):
            if k not in a:
                a[k] = v
                notes.append(f"{a['action']} filled {k}")
    deltas = geometry.swipe_delta
    if (
        op == "swipe"
        and a.get("direction") in deltas
        and {"x", "y"} <= a.keys()
        and not {"to_x", "to_y"} & a.keys()
    ):
        dx, dy = deltas[a["direction"]]
        a["to_x"] = min(geometry.width - 1, max(0, a["x"] + dx))
        a["to_y"] = min(geometry.height - 1, max(0, a["y"] + dy))
        notes.append("swipe end point derived from direction")
    if op == "select" and "frame" in a:
        a.pop("frame")
        notes.append("select ignores frame; it locates each label live")
    if op == "inspect" and "context_box" in a and not {"x", "y", "to_x", "to_y"} & a.keys():
        a["x"], a["y"], a["to_x"], a["to_y"] = a.pop("context_box")
        notes.append("inspect context_box used as crop")
    if op == "batch" and isinstance(a.get("steps"), list):
        a["steps"] = [
            normalize(step, notes, geometry=geometry) if isinstance(step, dict) else step
            for step in a["steps"]
        ]
        steps = a["steps"]
        if steps and isinstance(steps[0], dict) and "frame" in steps[0]:
            first = steps[0]
            if first.get("op") not in ("tap", "type", "swipe"):
                raise ValueError("Only the first input can use the batch frame")
            if "frame" in a and a["frame"] != first["frame"]:
                raise ValueError("Conflicting batch and first-step frames")
            a["frame"] = first.pop("frame")
            notes.append("Used first-step frame as batch frame")
    return a


def expand_select(a: dict, mark: bool = False) -> list[dict]:
    steps = []
    for label in a["labels"]:
        step = {"op": "tap", "label": label, "guard": a["guard"]}
        if "region" in a:
            step["region"] = a["region"]
        if mark:
            step["mark"] = True
        steps.append(step)
    if a.get("expect"):
        steps[-1]["expect"] = a["expect"]
    return steps


def control_geometry(args: dict, geometry: ScreenGeometry = DEFAULT_GEOMETRY) -> None:
    """The same bounds readback.protected_target enforces, checked before any device call."""
    x, y, box = args["x"], args["y"], args["field_box"]
    if not geometry.contains_point(x, y, margin=16):
        raise ValueError("Control x,y must be at least 16 pt from every screen edge")
    if not _overlaps((x - 16, y - 16, x + 16, y + 16), box):
        return
    left, top, right, bottom = box
    options = [
        trimmed
        for trimmed in (
            [left, top, right, y - 17],
            [left, y + 17, right, bottom],
            [left, top, x - 17, bottom],
            [x + 17, top, right, bottom],
        )
        if trimmed[0] < trimmed[2] and trimmed[1] < trimmed[3]
    ]
    best = max(options, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]), default=None)
    hint = f" For example field_box {best}, if the whole value still fits inside it." if best else ""
    raise ValueError(
        f"Control x,y ({x},{y}) is inside field_box {list(box)} or within 16 pt of it. Point x,y at the "
        f"button's center and draw field_box around the field text only.{hint}"
    )


def simplify(args: dict, geometry: ScreenGeometry = DEFAULT_GEOMETRY) -> dict:
    a = dict(args)
    op = a["op"]
    if op == "batch":
        a["steps"] = [simplify(step, geometry=geometry) for step in a["steps"]]
    elif op == "prepare_message":
        a.update(op="verify_field", guard=a.pop("recipient"))
        a.setdefault("context_box", [0, geometry.status_bar_height, geometry.width, geometry.height // 7])
    elif op == "verified_tap":
        a.update(op="tap", strict=True)
    elif op == "wait_for":
        a["op"] = "observe"
        if "region" in a:
            a["wait_region"] = a.pop("region")
    elif op == "back":
        a.update(op="control", action="back", strict=True, x=1, y=geometry.default_back_y)
    elif op in ("search", "read_list"):
        a.update(op="routine", routine="search_field" if op == "search" else "read_pages")
    return a


def validate_box(key: str, box: list[int] | tuple[int, int, int, int], geometry: ScreenGeometry = DEFAULT_GEOMETRY) -> None:
    left, top, right, bottom = box
    if not geometry.contains_box((left, top, right, bottom)):
        hint = ""
        if (right <= left or bottom <= top) and geometry.contains_box((left, top, left + right, top + bottom)):
            hint = f" If the last two numbers were width and height, check {[left, top, left + right, top + bottom]}."
        raise ValueError(f"Invalid bounds for {key} on {geometry.width} x {geometry.height} display. "
                         f"Use [left, top, right, bottom] in points, for example [40,60,300,100].{hint}")
    if key in ("remember_box", "source_box", "verify_box") and min(right - left, bottom - top) < 24:
        raise ValueError("Visual boxes must be at least 24 points wide and high")


def validate(args: dict, geometry: ScreenGeometry = DEFAULT_GEOMETRY) -> None:
    validate_schema(args, SCHEMA)
    if args.get("op") != "batch":
        args = checked_expectation(args)
    if args["op"] == "setup":
        if set(args) - {"op", "enable_wifi"}:
            raise ValueError("setup only accepts enable_wifi")
        return
    if "inputs" in args:
        return validate(bind(args), geometry=geometry)
    if args["op"] == "prepare_message":
        required = {"op", "recipient", "text", "frame", "field_box", "x", "y"}
        if not required <= args.keys() or args.keys() - required - {"context_box"}:
            raise ValueError("prepare_message needs frame, recipient, text, field_box and Send x,y. "
                             "Only context_box is optional. Keep the session open for review.")
        step = simplify(args, geometry)
        validate(step, geometry)
        if step["context_box"][3] > geometry.height // 4:
            raise ValueError("Use the recipient header in the top quarter of the screen")
        return
    if args.get("close") and args["op"] in ("help", "stop", "close"):
        raise ValueError("close flag applies only to device actions")
    if args["op"] == "select":
        extra = set(args) - ALLOWED["select"] - {"op", "close", "capture"}
        if extra:
            raise ValueError(f"select allows labels, guard, region, expect and budget_ms, not {sorted(extra)}")
        if "labels" not in args or "guard" not in args:
            raise ValueError("select needs labels and a guard visible on the same screen")
        folded = [label.strip().casefold() for label in args["labels"]]
        if len(set(folded)) != len(folded):
            raise ValueError("Each select label must be different; a repeated tap can undo a selection")
        if any(needs_review(label) for label in args["labels"]):
            raise ValueError(
                "A select label looks like Send, Buy or another committing control. "
                "Tap it standalone with strict=true after approval"
            )
        validate(dict(op="batch", steps=expand_select(args)), geometry=geometry)
        return
    if args["op"] in ("wait_for", "back", "search", "read_list", "verified_tap"):
        extra = set(args) - ALLOWED[args["op"]] - {"op", "close", "capture"}
        if extra:
            raise ValueError(f"{args['op']} allows only {sorted(ALLOWED[args['op']])}, not {sorted(extra)}")
        if "region" in args and "wait_region" in args:
            raise ValueError("Choose one wait region")
        if args["op"] == "verified_tap":
            if args.get("authorized") is False:
                raise ValueError("Explicit denial cannot request a verified tap")
            # This is a request for approval. The MCP server obtains a human
            # decision next, and Session.run checks both the grant and field proof.
            step = simplify(args, geometry=geometry)
            return validate_step({k: v for k, v in step.items() if k not in ("close", "capture")},
                                 geometry=geometry, verified_request=True)
        return validate(simplify(args, geometry=geometry), geometry=geometry)
    if args["op"] == "routine":
        name = args.get("routine")
        fields = {
            "find_text": {"label"},
            "read_pages": set(),
            "watch_result": {"label"},
            "search_field": {"label", "text"},
        }
        if name not in fields or not (fields[name] | {"guard"}) <= args.keys():
            raise ValueError("Missing routine or required arguments")
        extra = {"count", "direction"} if name in ("find_text", "read_pages") else set()
        if set(args) - fields[name] - extra - {"routine", "op", "guard", "capture", "close"}:
            raise ValueError("Unsupported routine argument")
        validate(dict(op="batch", steps=expand(args)), geometry=geometry)
        return
    if args["op"] == "set_all":
        extra = set(args) - ALLOWED["set_all"] - {"op", "close", "capture"}
        if extra:
            raise ValueError(f"set_all allows only {sorted(ALLOWED['set_all'])}, not {sorted(extra)}")
        target = args.get("target")
        desired = args.get("desired")
        if not isinstance(target, dict) or not target:
            raise ValueError("set_all requires a non-empty target selector")
        if "ref" in target or "index" in target:
            raise ValueError("set_all cannot use a snapshot ref or index across rows. Use goal instead.")
        if not isinstance(desired, dict) or not desired:
            raise ValueError("set_all requires a non-empty desired postcondition")
        if "checked" in target and target["checked"] == desired.get("checked"):
            raise ValueError("Omit target.checked or select the opposite of desired.checked")
        if "region" in target:
            validate_box("target.region", target["region"], geometry=geometry)
        for key in ("label", "exact_label", "within"):
            val = target.get(key)
            if isinstance(val, str) and needs_review(val):
                raise ValueError("set_all cannot target consequential controls (send, buy, delete)")
        return
    if args["op"] == "goal":
        extra = set(args) - ALLOWED["goal"] - {"op", "close", "capture"}
        if extra:
            raise ValueError(f"goal allows only {sorted(ALLOWED['goal'])}, not {sorted(extra)}")
        target = args.get("target")
        if not isinstance(target, dict) or not target:
            raise ValueError("goal requires a non-empty target selector")
        if "region" in target:
            validate_box("target.region", target["region"], geometry=geometry)
        action_kind = args.get("goal_action", "tap")
        if action_kind == "type":
            if "text" not in args or not isinstance(args["text"], str) or not args["text"].strip():
                raise ValueError("goal with goal_action=type requires non-empty text")
            if args.get("clipboard") is False and not args["text"].isascii():
                raise ValueError("Unicode input needs clipboard permission")
        elif "text" in args or "mode" in args or "clipboard" in args:
            raise ValueError("text, mode, and clipboard require goal_action=type")
        if args.get("postcondition") and args.get("desired"):
            raise ValueError("Specify either postcondition or desired for goal, not both")
        return
    if args["op"] != "batch":
        validate_step({k: v for k, v in args.items() if k not in ("close", "capture")}, geometry=geometry)
        return
    if set(args) - {
        "op",
        "steps",
        "anticipate",
        "final_only",
        "source_box",
        "frame",
        "budget_ms",
        "close",
        "capture",
    }:
        raise ValueError("Batch accepts steps, optional frame, budget_ms and close")
    steps = args["steps"]
    if sum(s.get("count", s.get("max_swipes", 5 if "until" in s else 1)) for s in steps) > 32:
        raise ValueError("Split plans over 32 actions")
    token = {"frame": args["frame"]} if "frame" in args else {}
    saved = set()
    remembered = "source_box" in args
    if remembered:
        if "frame" not in args or not args["frame"].strip():
            raise ValueError("Batch source_box needs a current frame")
        validate_box("source_box", args["source_box"], geometry=geometry)
        if not any("verify_box" in step for step in steps):
            raise ValueError("Batch source_box requires a verify_box")
        if any("remember_box" in step for step in steps):
            raise ValueError("Choose a batch source_box or step remember_box")
    for idx, step in enumerate(steps):
        if step["op"] == "wait_for":
            if "region" in step and "wait_region" in step:
                raise ValueError(f"Step {idx + 1}: choose one wait region")
            step = simplify(step, geometry=geometry)
        if "verify_box" in step and not remembered:
            raise ValueError("verify_box needs an earlier remember_box")
        if "remember_box" in step:
            remembered = True
        for key in ("use", "subtract"):
            if key in step and step[key] not in saved:
                raise ValueError(f"Step {idx + 1}: {key} requires a variable saved by an earlier step")
        if "save" in step:
            saved.add(step["save"])
        if step.get("strict") or step.get("navigation"):
            raise ValueError("Use standalone calls for strict or moving-media actions")
        if step["op"] == "tap" and step.get("label") and needs_review(step["label"]):
            raise ValueError("Consequential controls need separate authorization and a standalone tap")
        merged = (
            {**step, **token}
            if idx == 0 and ("source_box" not in args or step["op"] in ("tap", "type", "swipe"))
            else step
        )
        try:
            validate_step(merged, in_batch=True, step_index=idx, geometry=geometry)
        except ValueError as exc:
            raise ValueError(f"Step {idx + 1}: {exc}") from exc


def validate_step(
    args: dict, *, in_batch: bool = False, step_index: int = 0, geometry: ScreenGeometry = DEFAULT_GEOMETRY,
    verified_request: bool = False,
) -> None:
    args = checked_expectation(args)
    op = args["op"]
    allowed = ALLOWED[op] | {"op"}
    if set(args) - allowed:
        raise ValueError(f"{op} allows only {sorted(allowed)}")
    if any(isinstance(v, str) and not v.strip() for v in args.values()):
        raise ValueError("Blank argument")

    for k in ("x", "to_x"):
        if k in args and not (0 <= args[k] < geometry.width):
            raise ValueError(f"{k} out of bounds for width {geometry.width}")
    for k in ("y", "to_y"):
        if k in args and not (0 <= args[k] < geometry.height):
            raise ValueError(f"{k} out of bounds for height {geometry.height}")

    for key in ("field_box", "wait_box", "context_box", "remember_box", "verify_box", "source_box"):
        if key in args:
            validate_box(key, args[key], geometry=geometry)
    if "remember_box" in args and (not in_batch or "expect" not in args or "when" in args):
        raise ValueError("remember_box requires an unconditional batch step with expect")
    if "source_box" in args and (in_batch or "frame" not in args or "verify_box" not in args):
        raise ValueError("source_box requires standalone frame and verify_box")
    if "verify_box" in args and not in_batch and "source_box" not in args:
        raise ValueError("Standalone verify_box requires source_box")
    if {"remember_box", "verify_box"} & args.keys() and {"count", "until", "field_box", "mask_top"} & args.keys():
        raise ValueError("Visual checks need a single unmasked action")
    if "wait_box" in args and "wait_region" in args:
        raise ValueError("Choose one wait area")
    if verified_request or op == "verify_field" or (
        op == "tap" and {"authorized", "text", "field_box", "context_box"} & args.keys()
    ):
        missing = sorted(FIELD_REQUIRED - args.keys() - {"op"})
        forbidden = sorted({"region", "label", "navigation", "near", "index", "offset_x", "offset_y"} & args.keys())
        if in_batch or missing or forbidden:
            raise ValueError(
                "Field verification is a standalone call with frame, guard, text, field_box and x,y"
                + (f". Missing {missing}" if missing else "")
                + (f". Remove {forbidden}" if forbidden else "")
                + (". Move it out of the batch" if in_batch else "")
                + ". For a plain tap drop text, field_box, context_box and authorized."
            )
        control_geometry(args, geometry=geometry)
        if op == "tap" and not (args.get("strict") and (verified_request or args.get("authorized") or args.get("approval_id"))):
            raise ValueError(
                "Separate explicit authorization and strict verification required. "
                "After host approval call verified_tap with the same fields and the new frame"
            )
    if args.get("prefer_region") and (
        not args.get("region")
        or not args.get("label")
        or any(
            k in args for k in ("navigation", "strict", "near", "index", "offset_x", "offset_y", "x", "y")
        )
    ):
        raise ValueError("Preferred regions require a plain navigation label and region")
    if "mask_top" in args and in_batch:
        raise ValueError("Masked observations are standalone")
    if not in_batch and {"save", "prefix", "when", "subtract", "use"} & args.keys():
        raise ValueError("Variables and conditions require a batch")
    if ("save" in args) != ("prefix" in args) or ("subtract" in args and "save" not in args):
        raise ValueError("Capture needs save and prefix")
    if "use" in args and "expect" in args:
        raise ValueError("Use one expectation")
    if "when" in args and "guard" in args and args["when"] != args["guard"]:
        raise ValueError("Conditional guard must match when")
    if op == "control":
        if args.get("action") == "drag":
            if not {"to_x", "to_y"} <= args.keys():
                raise ValueError("Drag requires an end point")
        elif {"to_x", "to_y", "duration_ms"} & args.keys():
            raise ValueError("Only drag takes an endpoint and duration")
        if args.get("action") == "lock" and "expect" in args:
            raise ValueError("Lock closes without screen capture")
        if args.get("action") == "paste" and not args.get("clipboard"):
            raise ValueError("Explicit clipboard permission required")
        if args.get("action") == "search" and not args.get("expect"):
            raise ValueError("Search needs an explicit results marker")
        if not args.get("strict") or not {"frame", "guard", "action", "x", "y"} <= args.keys():
            raise ValueError("Control requires strict, frame, guard, action and x,y")
        if (args["action"] == "paste") != ("text" in args):
            raise ValueError("Only paste accepts and requires text")
        if any(not c.isprintable() for c in args.get("text", "")):
            raise ValueError("Single line paste only")
        if args["action"].startswith("zoom") and not (95 <= args["x"] <= geometry.width - 96):
            raise ValueError("Zoom too close to edge")
    if op == "sample" and args.get("label") and args.get("count", 3) < 2:
        raise ValueError("Playback comparison requires at least two samples")
    if op == "inspect" and {"x", "y", "to_x", "to_y"} & args.keys():
        if (
            not {"x", "y", "to_x", "to_y"} <= args.keys()
            or args["x"] >= args["to_x"]
            or args["y"] >= args["to_y"]
        ):
            raise ValueError("Invalid crop")
    if op == "tap" and needs_review(args.get("label", "")) and not args.get("strict"):
        raise ValueError("Separate strict action required")
    if op == "observe" and args.get("stable_ms", 0) > args.get("wait_ms", 5000):
        raise ValueError("Stability interval exceeds wait")
    if op == "swipe":
        if (
            "until" in args
            and {
                "count",
                "expect",
                "absent",
                "changed",
                "require",
                "stable_ms",
                "wait_region",
                "wait_box",
            }
            & args.keys()
        ):
            raise ValueError("Use until alone")
        if "count" in args and (args.get("strict") or args.get("navigation")):
            raise ValueError("Strict/navigation actions cannot repeat")
    if op == "pick" and not {"frame", "guard", "x", "y", "value"} <= args.keys():
        raise ValueError("pick requires frame, guard, value and x,y of the wheel's selection band")
    if op == "apps" and "query" not in args:
        raise ValueError("apps requires query")
    if op == "launch":
        if bool(args.get("bundle")) == bool(args.get("app")):
            raise ValueError("launch requires exactly one of bundle or app")

    if args.get("strict") and {"index", "near", "offset_x", "offset_y"} & args.keys():
        raise ValueError("Strict point actions cannot use relocation hints")
    if semantic_target(args):
        if {"field_box", "context_box", "authorized", "x", "y", "offset_x", "offset_y", "near", "navigation"} & args.keys():
            raise ValueError("Keep semantic targets separate from coordinates and verified field actions")
        if "absent" in args and "expect" in args:
            raise ValueError("Use one expectation for a semantic action")
    if op in ("tap", "type"):
        has_xy = "x" in args or "y" in args
        if has_xy and not ("x" in args and "y" in args):
            raise ValueError(f"{op} requires both x and y when giving coordinates")
        if ("offset_x" in args or "offset_y" in args) and not (args.get("label") or args.get("near")):
            raise ValueError("offset_x/offset_y require label or near")
        if args.get("strict") and args.get("navigation"):
            raise ValueError("Strict checks cannot use moving-media navigation")

    if op == "tap":
        if not (
            args.get("label")
            or args.get("near")
            or _has_semantic_target(args)
            or ("x" in args and "y" in args)
        ):
            raise ValueError("tap requires label, near, semantic target/ref, or x and y")
        if args.get("strict") and not (
            {"frame", "guard", "x", "y"} <= args.keys() or args.get("ref")
        ):
            raise ValueError("strict tap requires frame, guard, x and y (or ref)")
        if args.get("navigation") and not {"frame", "guard", "x", "y"} <= args.keys():
            raise ValueError("navigation tap requires frame, guard, x and y")
        if in_batch and step_index > 0 and not (
            args.get("label") or args.get("near") or _has_semantic_target(args)
        ):
            raise ValueError(
                "Follow-up batch taps require label, near, or semantic selector so the bridge can read what it taps. "
                "Tap by label, or split the batch at this step"
            )
        if not in_batch and _needs_frame(args) and "frame" not in args:
            raise ValueError("Coordinate tap without label or near requires frame")
        if in_batch and step_index == 0 and _needs_frame(args) and "frame" not in args:
            raise ValueError("Starting a batch with a raw coordinate tap requires frame")

    if op == "type":
        if args.get("focused") and (in_batch or "near" in args or "label" in args):
            raise ValueError("Focused typing needs a standalone field point")
        if args.get("focused") and not {"frame", "x", "y", "guard"} <= args.keys():
            raise ValueError("Focused typing requires current frame, guard and field x,y")
        if args.get("mode") in ("clear", "submit"):
            raise ValueError("Use a separate reviewed control for clearing or submitting a field")
        if "text" not in args:
            raise ValueError("type requires text")
        raw_text = args.get("text", "")
        if args.get("clipboard") is False and raw_text and not raw_text.isascii():
            raise ValueError("Unicode input needs clipboard permission")
        if raw_text:
            multiline = bool(args.get("multiline"))
            valid_chars = all(c.isprintable() or (multiline and c == "\n") for c in raw_text)
            if len(raw_text) > (1000 if multiline else 256) or not valid_chars:
                raise ValueError(
                    "Type up to 1000 printable characters with line breaks"
                    if multiline
                    else "Type 1 to 256 printable characters on one line. Set multiline=true for line breaks"
                )
        if not (
            args.get("label")
            or args.get("near")
            or args.get("focused")
            or _has_semantic_target(args)
            or ("x" in args and "y" in args)
        ):
            raise ValueError("Use type(label=visible field, text=value) to focus and type, or focused=true with frame, guard, x, y and text")
        if args.get("strict") and not (
            {"frame", "guard", "x", "y"} <= args.keys() or args.get("ref")
        ):
            raise ValueError("strict type requires frame, guard, x and y")
        if (
            in_batch
            and step_index > 0
            and not (args.get("label") or args.get("near") or args.get("focused") or _has_semantic_target(args))
        ):
            raise ValueError("Follow-up batch type requires label, near, semantic target, or focused=true")
        if not in_batch and _needs_frame(args) and "frame" not in args:
            raise ValueError("Coordinate type without label, near or focused requires frame")
        if in_batch and step_index == 0 and _needs_frame(args) and "frame" not in args:
            raise ValueError("Starting a batch with a coordinate type requires frame")

    if op == "swipe":
        coord_keys = {"x", "y", "to_x", "to_y"}
        present = coord_keys & args.keys()
        if present and present != coord_keys:
            raise ValueError("Explicit swipe requires all of x, y, to_x, to_y")
        if not present and "direction" not in args:
            raise ValueError("swipe requires direction or x, y, to_x, to_y")
        if "max_swipes" in args and "until" not in args:
            raise ValueError("max_swipes requires until")
        if args.get("strict") and args.get("navigation"):
            raise ValueError("Strict checks cannot use moving-media navigation")
        if (args.get("strict") or args.get("navigation")) and (
            "until" in args or not {"frame", "guard", *coord_keys} <= args.keys()
        ):
            raise ValueError("strict/navigation swipe requires frame, guard and explicit coordinates")
