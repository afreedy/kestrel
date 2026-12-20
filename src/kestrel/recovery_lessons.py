"""Local verify_field techniques. No screen content or action authority on disk."""

from contextlib import closing
import hashlib
import math
import sqlite3
import time

from . import readback
from .geometry import DEFAULT_GEOMETRY, resolve_geometry
from .state import data_root

TECHNIQUES = {
    "header": "Inspect the header icon. Use the complete recognized header line as guard only after checking the intended identity visually.",
    "bounds": "Check the full field against the current text bounds before verify_field. Include every line.",
    "readback": "Inspect the whole field for OCR case or apostrophe errors. Refresh the readback if needed. Never change the intended value to pass a check.",
}
TTL = 30 * 86400


def ocr_shape(text):
    # Classify a failed read only. Never use this comparison to approve the value.
    return text.casefold().replace("’", "").replace("'", "")


def header(screen):
    geom = resolve_geometry(screen)
    box = (
        round(geom.width * 110 / 440),
        round(geom.height * 48 / 956),
        round(geom.width * 330 / 440),
        round(geom.height * 95 / 956),
    )
    rows = [line for line in screen.lines if line.inside(box)]
    return rows[0] if len(rows) == 1 else None


def layout(screen):
    geom = resolve_geometry(screen)
    bottom = (
        round(geom.width * 40 / 440),
        round(geom.height * 845 / 956),
        round(geom.width * 380 / 440),
        round(geom.height * 940 / 956),
    )
    return ("title" if header(screen) else "plain") + ("-bottom" if screen.within(bottom) else "-body")


def exact_bounds(screen, text):
    """Suggest bounds only for a unique, complete, high-confidence readback."""
    rows = sorted(screen.lines[:80], key=lambda row: row.center[1])
    found = []
    for i, row in enumerate(rows):
        if not text.startswith(row.text):
            continue
        for j in range(i + 1, min(len(rows), i + 12) + 1):
            group = rows[i:j]
            if not readback.complete(group, text):
                continue
            left, top, right, bottom = zip(*(line.box for line in group))
            box = [int(min(left)), int(min(top)), math.ceil(max(right)), math.ceil(max(bottom))]
            if readback.boxed(screen, box, text):
                found.append(box)
    return found[0] if len(found) == 1 else None


class Lessons:
    def __init__(self, path=None):
        self.path = path or (data_root() / "verification.sqlite3")
        self.app = None
        self.pending = {}
        self.offered = {}

    def launch(self, bundle):
        self.app = hashlib.sha256(bundle.encode()).hexdigest() if bundle else None
        self.reset()

    def reset(self):
        self.pending.clear()
        self.offered.clear()

    def _scores(self, view, changes=None):
        if not self.app or (not changes and not self.path.exists()):
            return {}
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            now = int(time.time())
            with closing(sqlite3.connect(self.path, timeout=0.05)) as db, db:
                db.execute(
                    """CREATE TABLE IF NOT EXISTS lessons (
                    app TEXT, view TEXT, technique TEXT, score INTEGER, updated INTEGER,
                    PRIMARY KEY(app, view, technique))"""
                )
                if changes:
                    db.execute("DELETE FROM lessons WHERE updated < ?", (now - TTL,))
                    for technique, delta in changes.items():
                        key = (self.app, view, technique)
                        if delta < 0:
                            db.execute(
                                "DELETE FROM lessons WHERE app=? AND view=? AND technique=?", key
                            )
                        else:
                            db.execute(
                                """INSERT INTO lessons VALUES (?,?,?,?,?)
                                ON CONFLICT(app,view,technique) DO UPDATE SET
                                score=min(2,score+excluded.score), updated=excluded.updated""",
                                (*key, min(2, delta), now),
                            )
                return dict(
                    db.execute(
                        """SELECT technique,score FROM lessons
                        WHERE app=? AND view=? AND updated>=?""",
                        (self.app, view, now - TTL),
                    )
                )
        except (OSError, sqlite3.Error):
            return {}

    def suggest(self, screen, data, text):
        view = layout(screen)
        scores = self._scores(view)
        hints = {}
        for technique, advice in TECHNIQUES.items():
            if scores.get(technique) != 2:
                continue
            if technique == "header":
                title = header(screen)
                if not title or not title.text.endswith(" *"):
                    continue
                advice += f" Inspect line {screen.lines.index(title)} (zero-based)."
            elif technique == "bounds":
                box = exact_bounds(screen, text)
                if box is None:
                    continue
                advice += f" Review field_box {box} against the entire visible field."
            hints[technique] = advice
            self.offered[view, technique] = 0
        if hints:
            data["verification_hints"] = hints

    def record(self, screen, args, error):
        if not self.app:
            return
        view = layout(screen)
        box = tuple(args["field_box"])
        title = header(screen)
        if error == "context_unverified" and title and title.text == args["guard"] + " *":
            technique = "header"
        elif error == "field_unverified":
            rows = sorted(screen.within(box), key=lambda line: line.center[1])
            seen = " ".join(line.text for line in rows)
            if not seen:
                return
            if seen == args["text"]:
                technique = "bounds"
            elif ocr_shape(seen) == ocr_shape(args["text"]):
                technique = "readback"
            else:
                return
        elif error is None:
            changes = {}
            for (scope, kind), (count, old_box, text, guard) in self.pending.items():
                if scope != view or text != args["text"]:
                    continue
                if kind == "header":
                    if not title or title.text != guard + " *" or args["guard"] != title.text:
                        continue
                elif guard != args["guard"] or (kind == "bounds" and old_box == box):
                    continue
                changes[kind] = count
            if changes:
                self._scores(view, changes)
            self.reset()
            return
        else:
            return
        key = (view, technique)
        if key in self.offered:
            self.offered[key] += 1
            if self.offered[key] >= 2:
                self._scores(view, {technique: -1})
                del self.offered[key]
                self.pending.pop(key, None)
                return
        old = self.pending.get(key)
        identity = (args["text"], args["guard"])
        count = old[0] + 1 if old and old[2:] == identity else 1
        self.pending[key] = (count, box, *identity)
