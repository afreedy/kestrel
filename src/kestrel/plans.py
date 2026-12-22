"""Bind whole text fields only. All substituted steps still need ordinary validation."""

FIELDS = {"app", "label", "guard", "expect", "when", "absent", "text", "near"}


def semantic_target(step):
    return step.get("op") in ("tap", "type") and any(
        step.get(k) for k in ("ref", "role", "exact_label", "identifier", "within")
    )


def checked_expectation(step):
    """Choose the result checker before sending input, including in direct engine calls."""
    condition = step.get("expect")
    if not isinstance(condition, dict):
        return step
    if not condition or any(
        (isinstance(v, str) and not v.strip()) or (not isinstance(v, (str, bool)))
        for v in condition.values()
    ):
        raise ValueError("Provide a nonblank expectation")
    if "absent" in step or "remember_box" in step:
        raise ValueError("Do not combine structured expect with absent or remember_box")
    if semantic_target(step):
        return step
    if (
        set(condition) != {"absent"}
        or not isinstance(condition.get("absent"), str)
        or step.get("op") not in ("tap", "type", "observe", "wait_for", "swipe", "launch")
    ):
        raise ValueError("Use text or absent for this action. Structured control checks require a semantic tap or type")
    # Use the existing disappearance wait, which also rejects unreadable screens.
    action = dict(step)
    action["absent"] = action.pop("expect")["absent"]
    return action


def bind(request):
    if "inputs" not in request:
        return request
    if request.get("op") != "batch":
        raise ValueError("inputs require batch")
    slots = {f"${i}": value for i, value in enumerate(request["inputs"], 1)}
    used = set()
    steps = []
    for step in request["steps"]:
        step = step.copy()
        for key in FIELDS & step.keys():
            token = step[key]
            if isinstance(token, str) and token.startswith("$") and token[1:].isdigit():
                if token not in slots:
                    raise ValueError("Missing input")
                step[key] = slots[token]
                used.add(token)
        steps.append(step)
    if used != slots.keys():
        raise ValueError("Unused input")
    return {**{k: v for k, v in request.items() if k != "inputs"}, "steps": steps}


def anticipate(current, following):
    """Wait for an unconditional named destination as part of the preceding action."""
    if current["op"] not in ("launch", "tap", "swipe") or any(
        k in current
        for k in (
            "expect",
            "any_of",
            "absent",
            "require",
            "changed",
            "use",
            "until",
            "count",
            "stable_ms",
            "mark",
            "wait_box",
            "wait_region",
        )
    ):
        return
    if following["op"] not in ("tap", "type") or not following.get("label"):
        return
    if {"when", "near", "index", "offset_x", "offset_y"} & following.keys():
        return
    current["expect"] = following["label"]
    current["_anticipated"] = True
    if following.get("region"):
        current["wait_region"] = following["region"]


def reusable(steps):
    """Renumber surviving parameters after stripping a recipe's launch prefix."""
    slots = {}
    output = []
    reference = False
    for step in steps:
        if "verify_box" in step and not reference:
            return None
        reference |= "remember_box" in step
        copy = step.copy()
        for key in sorted(FIELDS & step.keys()):
            token = step[key]
            if isinstance(token, str) and token.startswith("$") and token[1:].isdigit():
                copy[key] = slots.setdefault(token, f"${len(slots)+1}")
        output.append(copy)
    return {"steps": output, **({"required_inputs": len(slots)} if slots else {})}


def transition(current, following):
    """Only a named navigation handoff can use a decorated target line."""
    if current["op"] not in ("launch", "tap", "swipe") or not current.get("expect"):
        return
    if following["op"] != "tap" or following.get("label") != current["expect"]:
        return
    if {
        "guard",
        "when",
        "near",
        "offset_x",
        "offset_y",
        "index",
        "prefer_region",
    } & following.keys():
        return
    if "region" in following and following["region"] != current.get("wait_region"):
        return
    current["_menu_label"] = True
