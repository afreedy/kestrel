"""Shared Kestrel release fingerprint, protocol limits, and action classification."""

import hashlib
from pathlib import Path
import re

from .geometry import DEFAULT_GEOMETRY

DEFAULT_MS = 12000
MAX_MS = 25000
VERSION = "0.1.0-alpha.1"
PROTOCOL_VERSION = "1.0"

ACTIONS = (
    "drag",
    "lock",
    "search",
    "home",
    "volume_up",
    "volume_down",
    "play",
    "pause",
    "next",
    "previous",
    "dismiss",
    "left",
    "right",
    "select_left",
    "select_right",
    "backspace",
    "select_all",
    "paste",
    "long_press",
    "double_tap",
    "zoom_in",
    "zoom_out",
    "back",
    "control_center",
    "notifications",
    "app_switcher",
    "spotlight",
)

# Default portrait edge swipes; runtime actions always scale via ScreenGeometry.system_swipes.
SYSTEM_SWIPES = DEFAULT_GEOMETRY.system_swipes

ROOT = Path(__file__).resolve().parent

SOURCES = (
    "__init__.py",
    "config.py",
    "action_router.py",
    "adoption.py",
    "goal_executor.py",
    "guards.py",
    "recovery.py",
    "route_memory.py",
    "verifier.py",
    "world_model.py",
    "geometry.py",
    "state.py",
    "interrupt.py",
    "approval.py",
    "protocol.py",
    "stream.py",
    "validator.py",
    "worker.py",
    "session.py",
    "mcp_server.py",
    "guidance.py",
    "plans.py",
    "visual_check.py",
    "recipes.py",
    "targeting.py",
    "ax_archive.py",
    "ax_remote.py",
    "snapshot.py",
    "execution.py",
    "agent_loop.py",
    "handoff.py",
    "runner.py",
    "bridge.py",
    "still.py",
    "actions.py",
    "workflow.py",
    "readback.py",
    "recovery_lessons.py",
    "routines.py",
    "keyboard_hid.py",
    "screen.py",
    "wireless.py",
    "video.py",
    "feeds.py",
    "pairing.py",
    "doctor.py",
    "cli.py",
    "consent.py",
    "setup.py",
    "onboarding.py",
    "native/PhoneStream.swift",
)

_built = None


def build_id() -> str:
    """Hash the Kestrel engine sources. Warm calls only stat existing files."""
    global _built
    existing = [ROOT / name for name in SOURCES if (ROOT / name).exists()]
    signature = tuple((p.name, st.st_mtime_ns, st.st_size) for p, st in ((p, p.stat()) for p in existing))
    if _built and _built[0] == signature:
        return _built[1]
    digest = hashlib.sha256()
    for p in existing:
        digest.update(p.read_bytes())
    _built = signature, VERSION + "+" + digest.hexdigest()[:12]
    return _built[1]


BUILD = build_id()


# Defense in depth for labelled controls. An icon may have no OCR label.
def needs_review(text: str) -> bool:
    return bool(
        re.match(
            r"^(?:send|submit|confirm|buy|purchase|pay|order now|place order|checkout|"
            r"delete|remove|erase|transfer|post|publish|share|subscribe|allow|approve|"
            r"follow|like|sign in|log in|sign out|accept|install|book now|make offer)\b",
            text.strip().casefold().lstrip("•·✓✔›‹←→+ "),
        )
    )
