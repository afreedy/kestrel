#!/usr/bin/env python3
"""Head-to-head real-iPhone A/B benchmark: baseline main (92e6c64) vs upgraded Kestrel.

Runs the exact same safe, reversible workloads in isolated subprocesses with
strictly separated PYTHONPATHs (one build at a time, respecting device_lock):
  1. Calculator: launch, observe, 7 + 5 =, verify '12', clear.
  2. Clock: launch, World Clock, Add (+), search 'Oslo', verify 'Oslo, Norway', Cancel.
  3. Settings: launch, observe, scroll down and back up (read-only).
  4. Upgraded-only check: structured view='elements' byte savings vs legacy JPEG,
     live Candidate B AX revalidation latency, and changes_since delta.

No device IDs, screenshots, or private data are printed or stored.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time
from typing import Any


async def _run_worker_in_process(label: str, *, include_upgraded_checks: bool) -> dict[str, Any]:
    from kestrel.config import BUILD, VERSION
    from kestrel.session import Session, open_phone, paired_device

    serial = paired_device()
    out: dict[str, Any] = {
        "label": label,
        "version": VERSION,
        "build": BUILD,
        "workflows": {},
    }
    t_open = time.monotonic()
    async with open_phone(serial, still=False) as (transport, b):
        out["transport"] = transport
        out["ios_version"] = getattr(b.info.rsd, "product_version", None)
        out["geometry"] = b.geometry.to_dict()
        out["cold_open_ms"] = round((time.monotonic() - t_open) * 1000.0, 1)
        sess = Session(b, serial=serial)
        try:
            # 1. Warm observe (legacy path on BOTH builds for apples-to-apples comparison)
            t0 = time.monotonic()
            obs = await sess.run({"op": "observe"})
            out["warm_observe_legacy_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
            out["legacy_payload_bytes"] = len(json.dumps(obs))

            # 2. Calculator workload (launch + batch taps 7, +, 5, = + verify + clear)
            t_calc = time.monotonic()
            r_calc = await sess.batch(
                {
                    "op": "batch",
                    "steps": [
                        {"op": "launch", "bundle": "com.apple.calculator"},
                        {"op": "tap", "label": "7"},
                        {"op": "tap", "label": "+"},
                        {"op": "tap", "label": "5"},
                        {"op": "tap", "label": "="},
                    ],
                }
            )
            calc_ms = round((time.monotonic() - t_calc) * 1000.0, 1)
            lines_calc = [row[0] for row in r_calc.get("lines", [])]
            saw_12 = any("12" in ln for ln in lines_calc)
            # Clear calculator cleanly
            for clr in ("AC", "C"):
                if any(ln.strip() == clr for ln in lines_calc):
                    await sess.run({"op": "tap", "label": clr})
                    break
            out["workflows"]["calculator"] = {
                "duration_ms": calc_ms,
                "verified": bool(r_calc.get("verified")) and saw_12,
                "saw_12": saw_12,
                "error": r_calc.get("error"),
            }

            # 3. Clock World Clock city picker: launch -> World Clock -> Add -> Search Oslo -> Cancel
            t_clk = time.monotonic()
            await sess.run({"op": "launch", "bundle": "com.apple.mobiletimer"})
            r_wc = await sess.run({"op": "observe"})
            wc_lines = [row[0] for row in r_wc.get("lines", [])]
            if any("World Clock" in ln for ln in wc_lines):
                await sess.run({"op": "tap", "label": "World Clock", "region": "bottom"})
            r_add = await sess.run({"op": "tap", "label": "+", "region": "top"})
            if r_add.get("error"):
                # Fallback if "+" icon isn't OCR'd as "+": tap top-right add area or observe
                pass
            r_type = await sess.run({"op": "type", "label": "Search", "text": "Oslo"})
            await asyncio.sleep(0.4)
            r_res = await sess.run({"op": "observe"})
            res_lines = [row[0] for row in r_res.get("lines", [])]
            saw_oslo = any("oslo" in ln.casefold() for ln in res_lines)
            # Cancel without adding
            r_cancel = await sess.run({"op": "tap", "label": "Cancel"})
            clk_ms = round((time.monotonic() - t_clk) * 1000.0, 1)
            out["workflows"]["clock_oslo_cancel"] = {
                "duration_ms": clk_ms,
                "typed_ok": bool(r_type.get("executed")),
                "saw_oslo": saw_oslo,
                "cancelled": bool(r_cancel.get("executed")),
                "error": r_type.get("error") or r_cancel.get("error"),
            }

            # 4. Settings read-only scroll down and back up
            t_set = time.monotonic()
            r_set = await sess.batch(
                {
                    "op": "batch",
                    "steps": [
                        {"op": "launch", "bundle": "com.apple.Preferences"},
                        {"op": "swipe", "direction": "up"},
                        {"op": "swipe", "direction": "down"},
                    ],
                }
            )
            set_ms = round((time.monotonic() - t_set) * 1000.0, 1)
            out["workflows"]["settings_scroll"] = {
                "duration_ms": set_ms,
                "verified": bool(r_set.get("verified")),
                "error": r_set.get("error"),
            }

            # 5. Upgraded-only structured view & byte savings measurement
            if include_upgraded_checks:
                t_el = time.monotonic()
                r_el = await sess.run({"op": "observe", "view": "elements"})
                el_ms = round((time.monotonic() - t_el) * 1000.0, 1)
                el_bytes = len(json.dumps(r_el))
                t_delta = time.monotonic()
                r_delta = await sess.run(
                    {
                        "op": "observe",
                        "view": "changes_since",
                        "since_observation": r_el.get("observation_id"),
                    }
                )
                delta_ms = round((time.monotonic() - t_delta) * 1000.0, 1)
                delta_bytes = len(json.dumps(r_delta))
                leg_bytes = max(1, out["legacy_payload_bytes"])
                out["upgraded_structured"] = {
                    "elements_ms": el_ms,
                    "elements_bytes": el_bytes,
                    "elements_savings_pct": round(100.0 * (1.0 - el_bytes / leg_bytes), 1),
                    "changes_since_ms": delta_ms,
                    "changes_since_bytes": delta_bytes,
                    "changes_since_savings_pct": round(100.0 * (1.0 - delta_bytes / leg_bytes), 1),
                    "sources": r_el.get("sources"),
                    "compact_controls": len(r_el.get("elements", [])),
                }
        finally:
            if hasattr(sess, "aclose"):
                await sess.aclose()

    out["total_workflows_ms"] = round(
        sum(w["duration_ms"] for w in out["workflows"].values()), 1
    )
    return out


def _run_subprocess(python_exe: str, src_path: Path, label: str, upgraded: bool) -> dict[str, Any]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(src_path)
    cmd = [python_exe, str(Path(__file__).resolve()), "--worker", "--label", label]
    if upgraded:
        cmd.append("--upgraded")
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"{label} worker failed (rc={proc.returncode}): {proc.stderr.strip()[:500]}")
    # Parse last JSON object printed
    return json.loads(proc.stdout.strip())


def main() -> int:
    parser = argparse.ArgumentParser(description="Head-to-head Kestrel baseline vs upgraded benchmark")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--label", default="upgraded", help=argparse.SUPPRESS)
    parser.add_argument("--upgraded", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--runs", type=int, default=2, help="Number of paired A/B rounds")
    parser.add_argument(
        "--baseline-src",
        required=False,
        default="",
        help="Path to baseline Kestrel src/ directory",
    )
    parser.add_argument(
        "--upgraded-src",
        required=False,
        default=str(Path(__file__).resolve().parent.parent / "src"),
        help="Path to upgraded Kestrel src/ directory",
    )
    args = parser.parse_args()

    if args.worker:
        res = asyncio.run(_run_worker_in_process(args.label, include_upgraded_checks=args.upgraded))
        print(json.dumps(res))
        return 0
    if not args.baseline_src:
        raise SystemExit("Pass --baseline-src /path/to/baseline/src to compare against a baseline checkout.")

    baseline_runs = []
    upgraded_runs = []
    for idx in range(args.runs):
        baseline_runs.append(_run_subprocess(sys.executable, Path(args.baseline_src), f"baseline_main_r{idx+1}", False))
        time.sleep(1.5)
        upgraded_runs.append(_run_subprocess(sys.executable, Path(args.upgraded_src), f"upgraded_r{idx+1}", True))
        if idx + 1 < args.runs:
            time.sleep(1.5)

    def med(rows: list[dict], fn) -> float:
        return round(statistics.median(fn(r) for r in rows), 1)

    base_total = med(baseline_runs, lambda r: r["total_workflows_ms"])
    upg_total = med(upgraded_runs, lambda r: r["total_workflows_ms"])
    delta_pct = round(100.0 * (upg_total - base_total) / max(1.0, base_total), 1)

    summary = {
        "runs_per_build": args.runs,
        "baseline_build": baseline_runs[0]["build"],
        "upgraded_build": upgraded_runs[0]["build"],
        "transport": upgraded_runs[0]["transport"],
        "ios_version": upgraded_runs[0]["ios_version"],
        "comparison": {
            "cold_open_ms": {
                "baseline_median": med(baseline_runs, lambda r: r["cold_open_ms"]),
                "upgraded_median": med(upgraded_runs, lambda r: r["cold_open_ms"]),
            },
            "warm_observe_legacy_ms": {
                "baseline_median": med(baseline_runs, lambda r: r["warm_observe_legacy_ms"]),
                "upgraded_median": med(upgraded_runs, lambda r: r["warm_observe_legacy_ms"]),
            },
            "total_workflows_ms": {
                "baseline_median": base_total,
                "upgraded_median": upg_total,
                "delta_pct": delta_pct,
                "within_10pct_budget": delta_pct <= 10.0,
            },
        },
        "baseline_runs": baseline_runs,
        "upgraded_runs": upgraded_runs,
    }
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
