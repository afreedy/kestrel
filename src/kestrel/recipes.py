"""Batches that worked right after an app launched, offered again on the next launch."""

from contextlib import closing
import json
import sqlite3
import time

from .state import data_root

TTL = 30 * 86400
OFFER = 3
KEEP = 10
DROP_AFTER = 2
ACTIONS = {"tap", "type", "swipe", "control", "pick"}


def canonical(steps):
    return json.dumps(steps, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def after_launch(steps, records, launched):
    """Return (bundle, steps run from a fresh launch), or None when the start is unknown."""
    for i in range(len(steps) - 1, -1, -1):
        if steps[i]["op"] == "launch":
            bundle = records[i].get("launch_hint") if i < len(records) else None
            return (bundle, steps[i + 1 :]) if bundle else None
    return (launched, steps) if launched else None


def succeeded(data):
    checkpoint = data.get("checkpoint") or {}
    return (
        "error" not in data
        and not checkpoint.get("uncertain")
        and not checkpoint.get("unattempted_after_stop")
        and not any(r.get("error") or r.get("no_visible_change") for r in data.get("steps", []))
    )


class Recipes:
    def __init__(self, path=None):
        self.path = path or (data_root() / "recipes.sqlite3")

    def _db(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=0.2)
        db.execute(
            """CREATE TABLE IF NOT EXISTS recipes (
            app TEXT, steps TEXT, uses INTEGER, fails INTEGER, updated INTEGER,
            PRIMARY KEY(app, steps))"""
        )
        return db

    def offer(self, bundle):
        if not bundle or not self.path.exists():
            return []
        try:
            with closing(self._db()) as db:
                rows = db.execute(
                    """SELECT steps, uses, updated FROM recipes WHERE app=? AND updated>=?
                    ORDER BY uses DESC, updated DESC LIMIT ?""",
                    (bundle, int(time.time()) - TTL, OFFER),
                ).fetchall()
        except (OSError, sqlite3.Error, ValueError):
            return []
        return [
            {
                "steps": json.loads(steps),
                "uses": uses,
                "last_ok": time.strftime("%Y-%m-%d", time.localtime(updated)),
            }
            for steps, uses, updated in rows
        ]

    def record(self, bundle, steps, ok):
        if not bundle or not any(s["op"] in ACTIONS for s in steps):
            return
        key = (bundle, canonical(steps))
        now = int(time.time())
        try:
            with closing(self._db()) as db, db:
                if ok:
                    db.execute(
                        """INSERT INTO recipes VALUES (?,?,1,0,?) ON CONFLICT(app,steps) DO UPDATE
                        SET uses=uses+1, fails=0, updated=excluded.updated""",
                        (*key, now),
                    )
                    db.execute("DELETE FROM recipes WHERE updated < ?", (now - TTL,))
                    db.execute(
                        """DELETE FROM recipes WHERE app=? AND steps NOT IN (SELECT steps FROM recipes
                        WHERE app=? ORDER BY uses DESC, updated DESC LIMIT ?)""",
                        (bundle, bundle, KEEP),
                    )
                else:
                    db.execute("UPDATE recipes SET fails=fails+1 WHERE app=? AND steps=?", key)
                    db.execute(
                        "DELETE FROM recipes WHERE app=? AND steps=? AND fails>=?",
                        (*key, DROP_AFTER),
                    )
        except (OSError, sqlite3.Error):
            pass
