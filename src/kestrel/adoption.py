"""Local, content-free record of which Kestrel paths agents actually use.

Each step becomes one line: op, kind of target, route, verified and an error code. Labels,
typed text, coordinates and screen content are never written. Opt out with
KESTREL_ADOPTION_LOG=0. Read it with scripts/adoption_report.py.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from .config import BUILD
from .state import data_root

MAX_BYTES = 5_000_000
_CODE = re.compile(r"^[a-z][a-z0-9_:]{0,63}$")


def log_path() -> Path:
    return data_root() / "adoption.jsonl"


def target_kind(step: dict) -> str | None:
    op = step.get("op")
    if op in ("goal", "set_all"):
        return op
    if any(step.get(k) for k in ("ref", "role", "exact_label", "identifier", "within")):
        return "ref"
    if step.get("label"):
        return "label"
    if step.get("near"):
        return "near"
    if step.get("focused"):
        return "focused"
    if "x" in step and "y" in step:
        return "xy"
    return None


def _code(value):
    """Keep machine error codes only. Free-text messages can quote screen content."""
    if not isinstance(value, str):
        return None
    return value if _CODE.match(value) else "message"


def record(args: dict, data: dict, *, client: str | None = None, path: Path | None = None) -> None:
    if os.getenv("KESTREL_ADOPTION_LOG", "1") == "0" or not isinstance(args, dict) or not isinstance(data, dict):
        return
    try:
        batch = args.get("op") == "batch"
        steps = args.get("steps") if batch else [args]
        results = data.get("steps") if batch else [data]
        if not isinstance(steps, list):
            return
        now = round(time.time(), 3)
        rows = []
        for i, step in enumerate(steps):
            if not isinstance(step, dict) or step.get("op") in (None, "help"):
                continue
            result = results[i] if isinstance(results, list) and i < len(results) and isinstance(results[i], dict) else {}
            if batch and not result and i >= len(results or []):
                result = {"error": "not_attempted"}
            routed = result.get("routed")
            rows.append({
                "ts": now,
                "build": BUILD,
                "client": _code((client or "").lower().replace("-", "_").replace(" ", "_")) if client else None,
                "op": step.get("op"),
                "target": target_kind(step),
                "view": step.get("view") if step.get("op") == "observe" else None,
                "routed": _code(routed) if isinstance(routed, str) else None,
                "verified": result.get("verified") if isinstance(result.get("verified"), bool) else None,
                "outcome": _code(result.get("outcome")),
                "error": _code(result.get("error") or (data.get("error") if not batch else None)),
            })
        if not rows:
            return
        target = path or log_path()
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if target.exists() and target.stat().st_size > MAX_BYTES:
            target.replace(target.with_suffix(".jsonl.1"))
        with open(target, "a", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row) + "\n")
    except Exception:
        # Telemetry never affects a phone action.
        pass
