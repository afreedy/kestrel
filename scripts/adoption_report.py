"""Summarize which Kestrel paths agents used, from the local content-free adoption log.

    python scripts/adoption_report.py --since-minutes 30
    python scripts/adoption_report.py --build 0.1.0-alpha.1+abc --json

The headline number is world_model_share: the fraction of input steps (tap, type, goal,
set_all) that went through the AX world model, either because the agent chose a ref, goal or
set_all, or because Kestrel routed a label or coordinate tap.
"""

from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from kestrel.adoption import log_path  # noqa: E402

INPUT_OPS = ("tap", "type", "goal", "set_all")


def load(path: Path, since: float | None, build: str | None, client: str | None):
    rows = []
    for name in (path.with_suffix(".jsonl.1"), path):
        if not name.exists():
            continue
        for line in name.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if since is not None and row.get("ts", 0) < since:
                continue
            if build and row.get("build") != build:
                continue
            if client and row.get("client") != client:
                continue
            rows.append(row)
    return rows


def summarize(rows):
    inputs = [r for r in rows if r.get("op") in INPUT_OPS and r.get("error") != "not_attempted"]

    def world(r):
        return r.get("target") in ("ref", "goal", "set_all") or r.get("routed") == "ax"

    routed = Counter(r.get("routed") for r in inputs if r.get("routed"))
    return {
        "steps": len(rows),
        "input_steps": len(inputs),
        "world_model_share": round(sum(world(r) for r in inputs) / len(inputs), 3) if inputs else None,
        "verified_share": round(sum(r.get("verified") is True for r in inputs) / len(inputs), 3) if inputs else None,
        "ops": dict(Counter(r.get("op") for r in rows).most_common()),
        "targets": dict(Counter(r.get("target") for r in inputs).most_common()),
        "routed": dict(routed.most_common()),
        "observe_views": dict(Counter(r.get("view") or "image" for r in rows if r.get("op") == "observe").most_common()),
        "errors": dict(Counter(r.get("error") for r in rows if r.get("error")).most_common(8)),
        "builds": sorted({r.get("build") for r in rows if r.get("build")}),
        "clients": dict(Counter(r.get("client") for r in rows).most_common()),
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--since-minutes", type=float)
    ap.add_argument("--build")
    ap.add_argument("--client")
    ap.add_argument("--path", type=Path, default=log_path())
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    since = time.time() - a.since_minutes * 60 if a.since_minutes else None
    report = summarize(load(a.path, since, a.build, a.client))
    if a.json:
        print(json.dumps(report, indent=2))
        return 0
    if not report["steps"]:
        print(f"No adoption rows in {a.path}")
        return 0
    print(f"{report['input_steps']} input steps of {report['steps']} total")
    print(f"world model share: {report['world_model_share']}   verified share: {report['verified_share']}")
    for key in ("ops", "targets", "routed", "observe_views", "errors", "clients", "builds"):
        print(f"{key}: {report[key]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
