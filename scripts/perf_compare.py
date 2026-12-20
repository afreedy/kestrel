#!/usr/bin/env python3
"""Phase 0A Task 14: Apples-to-apples performance regression comparison.

Compares Kestrel against Mobile Use 4.5 on real, visibly changing UI transitions:
1. Cold session open + launch Settings (`expect="Settings"`)
2. Launch Clock (`expect="World Clock"`)
3. Tap Stopwatch tab (`region="bottom"`, `expect="Start"`)
4. Tap World Clock tab (`region="bottom"`, `expect="Edit"`)

Requires `verified=True` on every step so no trial can silently measure a no-op
relaunch of an already-foreground app.
"""

import argparse
import json
import os
from pathlib import Path
import statistics
import subprocess
import time

KESTREL_ROOT = Path(__file__).resolve().parent.parent


def run_worker_trial(cmd: list[str], cwd: Path, env: dict, build: str, steps: list[dict]) -> dict:
    t0 = time.monotonic()
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    results = []
    try:
        for req in steps:
            payload = {**req, "_build": build, "_progress": False}
            s0 = time.monotonic()
            proc.stdin.write(json.dumps(payload) + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            if not line:
                raise RuntimeError("Worker exited prematurely")
            msg = json.loads(line)
            msg["_wall_ms"] = round((time.monotonic() - s0) * 1000, 1)
            results.append(msg)
            if msg.get("error") or not msg.get("verified"):
                break
    finally:
        try:
            proc.stdin.close()
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
            proc.wait()
    all_verified = len(results) == len(steps) and all(
        r.get("verified") is True and not r.get("error") for r in results
    )
    return {
        "total_ms": round((time.monotonic() - t0) * 1000, 1),
        "all_verified": all_verified,
        "startup": results[0].get("startup") if results else None,
        "steps": [
            {
                "op": req["op"],
                "expect": req.get("expect"),
                "wall_ms": res.get("_wall_ms"),
                "worker_ms": res.get("ms"),
                "verified": res.get("verified"),
                "stages": res.get("stages"),
                "error": res.get("error"),
            }
            for req, res in zip(steps, results)
        ],
    }


def summarize(trials: list[dict]) -> dict:
    ok_trials = [t for t in trials if t["all_verified"]]
    totals = [t["total_ms"] for t in ok_trials]
    opens = [t["startup"]["open_ms"] for t in ok_trials if t.get("startup") and "open_ms" in t["startup"]]
    step_ms = [
        [t["steps"][i]["wall_ms"] for t in ok_trials if len(t["steps"]) > i]
        for i in range(4)
    ]

    def stats(vals):
        if not vals:
            return None
        return {
            "n": len(vals),
            "median_ms": round(statistics.median(vals), 1),
            "min_ms": round(min(vals), 1),
            "max_ms": round(max(vals), 1),
            "spread_ms": round(max(vals) - min(vals), 1),
        }

    return {
        "verified_trials": len(ok_trials),
        "total_trials": len(trials),
        "total": stats(totals),
        "open": stats(opens),
        "launch_settings": stats(step_ms[0]),
        "launch_clock": stats(step_ms[1]),
        "tap_stopwatch": stats(step_ms[2]),
        "tap_world_clock": stats(step_ms[3]),
        "trials": trials,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare Kestrel vs Mobile Use 4.5 live latency.")
    parser.add_argument("--baseline-dir", type=Path, required=True, help="Path to Mobile Use 4.5 repo.")
    parser.add_argument("--python", type=Path, required=True, help="Python executable for Kestrel.")
    parser.add_argument("--baseline-python", type=Path, default=None, help="Optional Python executable for Mobile Use 4.5.")
    parser.add_argument("--trials", type=int, default=3, help="Number of paired trials per engine.")
    args = parser.parse_args(argv)
    baseline_py = args.baseline_python or args.python

    kestrel_build = subprocess.check_output(
        [str(args.python), "-c", "import kestrel; print(kestrel.BUILD)"],
        env={**os.environ, "PYTHONPATH": str(KESTREL_ROOT / "src")},
        text=True,
    ).strip()
    baseline_build = subprocess.check_output(
        [str(baseline_py), "-c", "import dispatch_protocol; print(dispatch_protocol.BUILD)"],
        cwd=args.baseline_dir,
        text=True,
    ).strip()

    steps = [
        {"op": "launch", "bundle": "com.apple.Preferences", "expect": "Settings"},
        {"op": "launch", "bundle": "com.apple.mobiletimer", "expect": "World Clock"},
        {"op": "tap", "label": "Stopwatch", "region": "bottom", "expect": "Start"},
        {"op": "tap", "label": "World Clock", "region": "bottom", "expect": "Edit"},
    ]

    kestrel_trials, baseline_trials = [], []
    for _ in range(args.trials):
        k_env = {**os.environ, "PYTHONPATH": str(KESTREL_ROOT / "src"), "KESTREL_SPARE": "0"}
        kestrel_trials.append(
            run_worker_trial(
                [str(args.python), "-B", "-m", "kestrel.session"],
                KESTREL_ROOT,
                k_env,
                kestrel_build,
                steps,
            )
        )
        time.sleep(0.8)
        b_env = {**os.environ, "MOBILE_USE_SPARE": "0"}
        baseline_trials.append(
            run_worker_trial(
                [str(baseline_py), "-B", str(args.baseline_dir / "dispatch_v2.py")],
                args.baseline_dir,
                b_env,
                baseline_build,
                steps,
            )
        )
        time.sleep(0.8)

    k_sum = summarize(kestrel_trials)
    b_sum = summarize(baseline_trials)
    delta_pct = None
    if k_sum["total"] and b_sum["total"] and b_sum["total"]["median_ms"] > 0:
        delta_pct = round(
            (k_sum["total"]["median_ms"] - b_sum["total"]["median_ms"]) / b_sum["total"]["median_ms"] * 100,
            1,
        )

    passed = (
        k_sum["verified_trials"] == args.trials
        and b_sum["verified_trials"] == args.trials
        and delta_pct is not None
        and delta_pct <= 15.0
    )
    report = {
        "trials_per_engine": args.trials,
        "kestrel_build": kestrel_build,
        "baseline_build": baseline_build,
        "kestrel": k_sum,
        "mobile_use_4_5": b_sum,
        "median_total_delta_pct": delta_pct,
        "regression_threshold_pct": 15.0,
        "passed": passed,
    }
    print(json.dumps(report, indent=2))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
