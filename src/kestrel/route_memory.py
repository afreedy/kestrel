"""Per-app and per-screen route memory stored alongside recipes in recipes.sqlite3.

Learns which action and verification channels work for each (bundle_id, screen_key)
so Kestrel skips wasted AX probes on canvas/game screens and goes straight to the
proven channel on native screens.

Safety invariant: ONLY learns from verified outcomes (or explicitly confirmed
unverifiable canvas screens). Never learns from uncertain, withheld, or failed runs.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import hashlib
import sqlite3
import time
from typing import Any

from .snapshot import ScreenSnapshot
from .state import data_root
from .verifier import OutcomeStatus

ROUTE_TTL = 30 * 86400
ROUTE_DROP_AFTER = 2


@dataclass(frozen=True)
class RouteHint:
    bundle_id: str
    screen_key: str
    act_channel: str
    verify_channel: str
    ax_coverage: str
    successes: int
    failures: int
    avg_latency_ms: float
    updated_at: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "bundle_id": self.bundle_id,
            "screen_key": self.screen_key,
            "act_channel": self.act_channel,
            "verify_channel": self.verify_channel,
            "ax_coverage": self.ax_coverage,
            "successes": self.successes,
            "failures": self.failures,
            "avg_latency_ms": round(self.avg_latency_ms, 1),
        }


def compute_screen_key(snapshot: ScreenSnapshot | None, *, scope: str | None = None) -> str:
    """Privacy-safe structural screen fingerprint (roles + nav/header markers, never raw private values)."""
    if scope:
        return f"scope:{scope.strip()}"
    if snapshot is None:
        return "unknown"
    headers = sorted(
        (c.label or "")[:32]
        for c in snapshot.controls
        if c.role in ("header", "tab") and c.label and not c.redacted
    )[:4]
    role_counts: dict[str, int] = {}
    for c in snapshot.controls:
        if c.role == "application" or c.visible is False:
            continue
        role_counts[c.role] = role_counts.get(c.role, 0) + 1
    sig = f"modal={snapshot.modal_state}|headers={headers}|roles={sorted(role_counts.items())}"
    digest = hashlib.sha256(sig.encode("utf-8")).hexdigest()[:12]
    return f"{snapshot.modal_state}:{digest}"


class RouteMemory:
    """SQLite-backed per-app/screen channel preference store sharing recipes.sqlite3."""

    def __init__(self, path=None):
        self.path = path or (data_root() / "recipes.sqlite3")

    def _db(self) -> sqlite3.Connection:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=0.2)
        db.execute(
            """CREATE TABLE IF NOT EXISTS route_memory (
                bundle_id TEXT NOT NULL,
                screen_key TEXT NOT NULL,
                act_channel TEXT NOT NULL,
                verify_channel TEXT NOT NULL,
                ax_coverage TEXT NOT NULL,
                successes INTEGER NOT NULL DEFAULT 0,
                failures INTEGER NOT NULL DEFAULT 0,
                avg_latency_ms REAL NOT NULL DEFAULT 0.0,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (bundle_id, screen_key)
            )"""
        )
        return db

    def lookup(self, bundle_id: str | None, screen_key: str | None) -> RouteHint | None:
        if not bundle_id or not screen_key or not self.path.exists():
            return None
        try:
            with closing(self._db()) as db:
                row = db.execute(
                    """SELECT bundle_id, screen_key, act_channel, verify_channel, ax_coverage,
                              successes, failures, avg_latency_ms, updated_at
                       FROM route_memory
                       WHERE bundle_id=? AND screen_key=? AND updated_at>=?""",
                    (bundle_id, screen_key, int(time.time()) - ROUTE_TTL),
                ).fetchone()
        except (OSError, sqlite3.Error):
            return None
        if not row:
            return None
        return RouteHint(*row)

    def record_outcome(
        self,
        *,
        bundle_id: str | None,
        screen_key: str | None,
        act_channel: str,
        verify_channel: str,
        ax_coverage: str,
        outcome: OutcomeStatus,
        latency_ms: float = 0.0,
        unverifiable: bool = False,
    ) -> bool:
        """Record route evidence. Only verified outcomes (or confirmed unverifiable canvas) reinforce a route."""
        if not bundle_id or not screen_key:
            return False

        # Never learn from withheld or unconfirmed uncertain outcomes!
        if outcome == "withheld":
            return False
        if outcome == "uncertain" and not unverifiable:
            return False

        now = int(time.time())
        try:
            with closing(self._db()) as db, db:
                if outcome in ("verified", "already_satisfied") or (outcome == "uncertain" and unverifiable):
                    existing = db.execute(
                        "SELECT successes, avg_latency_ms FROM route_memory WHERE bundle_id=? AND screen_key=?",
                        (bundle_id, screen_key),
                    ).fetchone()
                    if existing:
                        prev_n, prev_avg = existing
                        new_n = prev_n + 1
                        new_avg = ((prev_avg * prev_n) + latency_ms) / new_n
                        db.execute(
                            """UPDATE route_memory
                               SET act_channel=?, verify_channel=?, ax_coverage=?,
                                   successes=?, failures=0, avg_latency_ms=?, updated_at=?
                               WHERE bundle_id=? AND screen_key=?""",
                            (act_channel, verify_channel, ax_coverage, new_n, new_avg, now, bundle_id, screen_key),
                        )
                    else:
                        db.execute(
                            """INSERT INTO route_memory
                               (bundle_id, screen_key, act_channel, verify_channel, ax_coverage,
                                successes, failures, avg_latency_ms, updated_at)
                               VALUES (?,?,?,?,?,1,0,?,?)""",
                            (bundle_id, screen_key, act_channel, verify_channel, ax_coverage, latency_ms, now),
                        )
                    db.execute("DELETE FROM route_memory WHERE updated_at < ?", (now - ROUTE_TTL,))
                    return True

                if outcome == "failed":
                    db.execute(
                        "UPDATE route_memory SET failures=failures+1, updated_at=? WHERE bundle_id=? AND screen_key=?",
                        (now, bundle_id, screen_key),
                    )
                    db.execute(
                        "DELETE FROM route_memory WHERE bundle_id=? AND screen_key=? AND failures>=?",
                        (bundle_id, screen_key, ROUTE_DROP_AFTER),
                    )
                    return True
        except (OSError, sqlite3.Error):
            return False
        return False
