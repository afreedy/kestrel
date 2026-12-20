"""Reviewed navigation templates. Parameters stay literal and never become operation names."""

from .config import needs_review

NAMES = ("find_text", "read_pages", "watch_result", "search_field")


def expand(a):
    name = a["routine"]
    marker = a["guard"]
    if name == "watch_result":
        return [
            {"op": "observe", "expect": marker},
            {
                "op": "observe",
                "expect": marker,
                "stable_ms": 1000,
                "wait_ms": 10000,
                "absent": a["label"],
            },
        ]
    if name == "search_field":
        if needs_review(a["label"]) or "search" not in a["label"].casefold().split():
            raise ValueError("Use a named Search field")
        return [
            {"op": "observe", "expect": marker, "require": [a["label"]]},
            {"op": "type", "label": a["label"], "guard": marker, "text": a["text"]},
        ]
    scroll = {"op": "swipe", "direction": a.get("direction", "up"), "guard": marker, "collect": True}
    if name == "find_text":
        scroll.update(until=a["label"], max_swipes=a.get("count", 5))
    elif name == "read_pages":
        scroll.update(count=a.get("count", 2), changed=True)
    else:
        raise ValueError("Unknown routine")
    return [{"op": "observe", "expect": marker}, scroll]
