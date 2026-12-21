#!/usr/bin/env python3
"""Ambitious multi-workflow A/B benchmark: baseline main vs upgraded Kestrel.

Runs the exact same 3 ambitious reversible workflows on a single real paired iPhone
under both builds (in separate subprocesses so module imports and BUILD hashes stay
strictly isolated), plus an upgraded-only cross-app stale-ref safety test:

  W1. Deep Settings drill-down & return (Settings -> General -> About -> Back -> Back, read-only)
  W2. Clock multi-tab form & live timer (World Clock -> + -> search "Tokyo" -> Close/Cancel ->
      Stopwatch -> Start -> wait 0.8s -> Stop -> Reset)
  W3. Calculator multi-operation arithmetic (78 x 6 = 468, Clear, 125 + 375 = 500, Clear)
  W5. Cross-app stale-ref safety guard (Upgraded: capture ref in Clock, switch to Settings,
      verify stale ref is WITHHELD instead of mis-tapping)

Strict privacy hygiene: never prints private chats, contacts, device IDs, or screenshots.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


def _payload_bytes(obj: Any) -> int:
    return len(json.dumps(obj, separators=(",", ":"), default=str).encode("utf-8"))


async def _run_suite_worker(mode: str) -> dict[str, Any]:
    from kestrel.session import BUILD, Session, open_phone, paired_device

    serial = paired_device()
    upgraded = mode == "upgraded"
    out: dict[str, Any] = {
        "mode": mode,
        "build": BUILD,
        "workflows": {},
    }

    t_open = time.monotonic()
    async with open_phone(serial, still=False) as (transport, b):
        out["transport"] = transport
        out["cold_open_ms"] = round((time.monotonic() - t_open) * 1000.0, 1)
        sess = Session(b, serial=serial)

        async def obs(view: str | None = None) -> tuple[dict[str, Any], float, int]:
            t0 = time.monotonic()
            req: dict[str, Any] = {"op": "observe"}
            if upgraded:
                req["view"] = view or "elements"
                req["include_image"] = False
            res = await sess.run(req)
            return res, (time.monotonic() - t0) * 1000.0, _payload_bytes(res)

        def all_controls(res: dict[str, Any]) -> list[dict[str, Any]]:
            if upgraded and sess.refs.latest is not None:
                return [c.to_compact_dict() for c in sess.refs.latest.controls]
            return list(res.get("elements", []))

        def has_text(res: dict[str, Any], needle: str) -> bool:
            nl = needle.casefold()
            if any(nl in str(row[0]).casefold() for row in res.get("lines", [])):
                return True
            if sess.previous is not None and getattr(sess.previous, "lines", None):
                if any(nl in str(line.text).casefold() for line in sess.previous.lines):
                    return True
            if upgraded:
                for c in all_controls(res):
                    blob = f"{c.get('label') or ''} {c.get('value') or ''}".casefold()
                    if nl in blob:
                        return True
            return False

        def find_elem(
            res: dict[str, Any],
            needle: str,
            *,
            role: str | None = None,
            min_y: float = 0.0,
            max_y: float = 9999.0,
            max_x: float = 9999.0,
        ) -> dict[str, Any] | None:
            nl = needle.casefold()
            elems = res.get("elements", [])
            for exact in (True, False):
                for e in elems:
                    lbl = (e.get("label") or "").strip()
                    if not lbl:
                        continue
                    ok = (lbl.casefold() == nl) if exact else (nl in lbl.casefold())
                    if not ok:
                        continue
                    if role and e.get("role") != role:
                        continue
                    bd = e.get("bounds")
                    if bd and not (min_y <= bd[1] <= max_y and bd[0] <= max_x):
                        continue
                    if e.get("ref"):
                        return e
            return None

        def find_back_button(res: dict[str, Any]) -> dict[str, Any] | None:
            for lbl in ("Back", "General", "Settings", "Close", "Cancel"):
                e = find_elem(res, lbl, max_y=150, max_x=150)
                if e:
                    return e
            # iOS 27 chevron-only back button at top-left
            for e in res.get("elements", []):
                bd = e.get("bounds")
                if e.get("role") == "button" and bd and bd[0] <= 70 and 44 <= bd[1] <= 120 and e.get("ref"):
                    return e
            return None

        async def tap_ref_or_label(
            res: dict[str, Any],
            needle: str,
            *,
            role: str | None = None,
            min_y: float = 0.0,
            max_y: float = 9999.0,
            max_x: float = 9999.0,
        ) -> tuple[dict[str, Any], int]:
            if upgraded:
                e = find_elem(res, needle, role=role, min_y=min_y, max_y=max_y, max_x=max_x)
                if e is not None:
                    r = await sess.run({"op": "tap", "ref": e["ref"], "include_image": False})
                    return r, _payload_bytes(r)
            req: dict[str, Any] = {"op": "tap", "label": needle}
            if upgraded:
                req["include_image"] = False
            if getattr(sess, "token", None):
                req["frame"] = sess.token
            r = await sess.run(req)
            return r, _payload_bytes(r)

        try:
            # -----------------------------------------------------------------
            # W1: Deep Settings drill-down & return (Settings -> General -> About -> Back -> Back)
            # -----------------------------------------------------------------
            w1_t0 = time.monotonic()
            w1_bytes = 0
            w1_steps = 0
            w1_verified = 0
            w1_errors: list[str] = []
            w1_sources: list[list[str]] = []

            launch_req: dict[str, Any] = {"op": "launch", "bundle": "com.apple.Preferences"}
            if upgraded:
                launch_req["include_image"] = False
            r_l = await sess.run(launch_req)
            w1_bytes += _payload_bytes(r_l)
            await asyncio.sleep(0.45)

            # Reset Settings to root if left inside a sub-page
            for _ in range(3):
                o_chk, _, b_chk = await obs("elements")
                w1_bytes += b_chk
                if has_text(o_chk, "General") and not has_text(o_chk, "iOS Version") and not has_text(o_chk, "Software Update"):
                    break
                if upgraded:
                    bk = find_back_button(o_chk)
                    if bk:
                        r_b = await sess.run({"op": "tap", "ref": bk["ref"], "include_image": False})
                        w1_bytes += _payload_bytes(r_b)
                        await asyncio.sleep(0.35)
                        continue
                else:
                    # Tap top-left chevron/back position in baseline mode
                    r_b = await sess.run({"op": "tap", "x": 38, "y": 84, "frame": sess.token})
                    w1_bytes += _payload_bytes(r_b)
                    await asyncio.sleep(0.35)
                    continue
                break

            o1, _, b1 = await obs("elements")
            w1_bytes += b1
            if upgraded and o1.get("sources"):
                w1_sources.append(list(o1["sources"]))

            # Scroll up slightly if General is below fold
            for _ in range(2):
                if has_text(o1, "General"):
                    break
                sw_req: dict[str, Any] = {"op": "swipe", "direction": "up"}
                if upgraded:
                    sw_req["include_image"] = False
                r_sc = await sess.run(sw_req)
                w1_bytes += _payload_bytes(r_sc)
                await asyncio.sleep(0.35)
                o1, _, b1 = await obs("elements")
                w1_bytes += b1

            # Step 1: Tap General
            w1_steps += 1
            r_gen, b_gen = await tap_ref_or_label(o1, "General", min_y=150)
            w1_bytes += b_gen
            await asyncio.sleep(0.45)
            o2, _, b2 = await obs("elements")
            w1_bytes += b2
            if r_gen.get("executed") and not r_gen.get("error"):
                w1_verified += 1
            else:
                w1_errors.append(f"general:{r_gen.get('error')}")

            # Step 2: Tap About
            w1_steps += 1
            r_abt, b_abt = await tap_ref_or_label(o2, "About", min_y=130)
            w1_bytes += b_abt
            await asyncio.sleep(0.45)
            o3, _, b3 = await obs("elements")
            w1_bytes += b3
            if upgraded and o3.get("sources"):
                w1_sources.append(list(o3["sources"]))

            about_ok = has_text(o3, "iOS Version") or has_text(o3, "Model Name") or has_text(o3, "Version")
            if r_abt.get("executed") and not r_abt.get("error") and about_ok:
                w1_verified += 1
            else:
                w1_errors.append(f"about:{r_abt.get('error') or 'not_confirmed'}")

            # Steps 3 & 4: Back -> General -> Back -> Settings
            for step_name in ("back_to_general", "back_to_settings"):
                o_bk, _, b_bk = await obs("elements")
                w1_bytes += b_bk
                w1_steps += 1
                if upgraded:
                    bk = find_back_button(o_bk)
                    if bk:
                        r_bk = await sess.run({"op": "tap", "ref": bk["ref"], "include_image": False})
                    else:
                        r_bk = await sess.run({"op": "tap", "x": 38, "y": 84, "frame": sess.token, "include_image": False})
                else:
                    r_bk = await sess.run({"op": "tap", "x": 38, "y": 84, "frame": sess.token})
                w1_bytes += _payload_bytes(r_bk)
                await asyncio.sleep(0.35)
                if r_bk.get("executed") and not r_bk.get("error"):
                    w1_verified += 1
                else:
                    w1_errors.append(f"{step_name}:{r_bk.get('error')}")

            out["workflows"]["w1_settings_drilldown"] = {
                "ms": round((time.monotonic() - w1_t0) * 1000.0, 1),
                "payload_bytes": w1_bytes,
                "steps": w1_steps,
                "verified_steps": w1_verified,
                "about_confirmed": about_ok,
                "errors": w1_errors,
                "sources": w1_sources,
            }

            # -----------------------------------------------------------------
            # W2: Clock World Clock search+dismiss + Stopwatch start/stop/reset
            # -----------------------------------------------------------------
            w2_t0 = time.monotonic()
            w2_bytes = 0
            w2_steps = 0
            w2_verified = 0
            w2_errors: list[str] = []

            cl_req: dict[str, Any] = {"op": "launch", "bundle": "com.apple.mobiletimer"}
            if upgraded:
                cl_req["include_image"] = False
            r_cl = await sess.run(cl_req)
            w2_bytes += _payload_bytes(r_cl)
            await asyncio.sleep(0.45)

            # Dismiss any open sheet (e.g. Choose a City) before starting W2
            oc0, _, bc0 = await obs("elements")
            w2_bytes += bc0
            if has_text(oc0, "Choose a City"):
                if upgraded:
                    dis = find_elem(oc0, "Cancel", max_y=200) or find_elem(oc0, "Close", max_y=200)
                    if dis:
                        r_d = await sess.run({"op": "tap", "ref": dis["ref"], "include_image": False})
                    else:
                        r_d = await sess.run({"op": "tap", "x": 400, "y": 84, "frame": sess.token, "include_image": False})
                else:
                    r_d = await sess.run({"op": "tap", "x": 400, "y": 84, "frame": sess.token})
                w2_bytes += _payload_bytes(r_d)
                await asyncio.sleep(0.4)
                oc0, _, bc0 = await obs("elements")
                w2_bytes += bc0

            # Step 1: World Clock tab
            w2_steps += 1
            r_wc, b_wc = await tap_ref_or_label(oc0, "World Clock", min_y=780)
            w2_bytes += b_wc
            await asyncio.sleep(0.35)
            if r_wc.get("executed") and not r_wc.get("error"):
                w2_verified += 1
            else:
                w2_errors.append(f"world_clock:{r_wc.get('error')}")

            oc1, _, bc1 = await obs("elements")
            w2_bytes += bc1

            # Step 2: Add (+) button
            w2_steps += 1
            if upgraded:
                add_e = find_elem(oc1, "Add", max_y=160) or find_elem(oc1, "+", max_y=160)
                if add_e:
                    r_add = await sess.run({"op": "tap", "ref": add_e["ref"], "include_image": False})
                else:
                    r_add = await sess.run({"op": "tap", "x": 405, "y": 84, "frame": sess.token, "include_image": False})
            else:
                r_add = await sess.run({"op": "tap", "label": "Add", "frame": sess.token})
                if not r_add.get("executed"):
                    r_add = await sess.run({"op": "tap", "x": 405, "y": 84, "frame": sess.token})
            w2_bytes += _payload_bytes(r_add)
            await asyncio.sleep(0.45)
            if r_add.get("executed") and not r_add.get("error"):
                w2_verified += 1
            else:
                w2_errors.append(f"add:{r_add.get('error')}")

            oc2, _, bc2 = await obs("elements")
            w2_bytes += bc2

            # Step 3: Search "Tokyo"
            w2_steps += 1
            if upgraded:
                sf = find_elem(oc2, "Search", role="search_field") or find_elem(oc2, "Search")
                if sf:
                    r_ty = await sess.run({"op": "type", "ref": sf["ref"], "text": "Tokyo", "mode": "replace", "include_image": False})
                else:
                    r_ty = await sess.run({"op": "type", "label": "Search", "text": "Tokyo", "frame": sess.token, "include_image": False})
            else:
                r_ty = await sess.run({"op": "type", "label": "Search", "text": "Tokyo", "frame": sess.token})
            w2_bytes += _payload_bytes(r_ty)
            await asyncio.sleep(0.5)
            oc3, _, bc3 = await obs("elements")
            w2_bytes += bc3
            tokyo_found = has_text(oc3, "Tokyo")
            if tokyo_found:
                w2_verified += 1
            else:
                w2_errors.append("tokyo_not_found")

            # Step 4: Dismiss city picker (Cancel / Close / X button at top-right)
            w2_steps += 1
            if upgraded:
                can = find_elem(oc3, "Cancel", max_y=200) or find_elem(oc3, "Close", max_y=200)
                if can is None:
                    # iOS 27 X dismiss button at top-right of sheet
                    can = next(
                        (
                            e
                            for e in oc3.get("elements", [])
                            if e.get("role") == "button"
                            and e.get("bounds")
                            and e["bounds"][0] >= 340
                            and e["bounds"][1] <= 180
                            and e.get("ref")
                        ),
                        None,
                    )
                if can:
                    r_can = await sess.run({"op": "tap", "ref": can["ref"], "include_image": False})
                else:
                    r_can = await sess.run({"op": "tap", "x": 400, "y": 90, "frame": sess.token, "include_image": False})
            else:
                r_can = await sess.run({"op": "tap", "label": "Cancel", "frame": sess.token})
                if not r_can.get("executed"):
                    r_can = await sess.run({"op": "tap", "x": 400, "y": 90, "frame": sess.token})
            w2_bytes += _payload_bytes(r_can)
            await asyncio.sleep(0.45)
            if r_can.get("executed") and not r_can.get("error"):
                w2_verified += 1
            else:
                w2_errors.append(f"cancel:{r_can.get('error')}")

            # Step 5: Stopwatch tab
            oc4, _, bc4 = await obs("elements")
            w2_bytes += bc4
            w2_steps += 1
            r_sw, b_sw = await tap_ref_or_label(oc4, "Stopwatch", min_y=780)
            w2_bytes += b_sw
            await asyncio.sleep(0.35)
            if r_sw.get("executed") and not r_sw.get("error"):
                w2_verified += 1
            else:
                w2_errors.append(f"stopwatch_tab:{r_sw.get('error')}")

            # Step 6: Start stopwatch
            oc5, _, bc5 = await obs("elements")
            w2_bytes += bc5
            w2_steps += 1
            r_st, b_st = await tap_ref_or_label(oc5, "Start")
            w2_bytes += b_st
            await asyncio.sleep(0.7)
            if r_st.get("executed") and not r_st.get("error"):
                w2_verified += 1
            else:
                w2_errors.append(f"start:{r_st.get('error')}")

            # Step 7: Stop stopwatch
            oc6, _, bc6 = await obs("elements")
            w2_bytes += bc6
            w2_steps += 1
            r_sp, b_sp = await tap_ref_or_label(oc6, "Stop")
            w2_bytes += b_sp
            await asyncio.sleep(0.3)
            if r_sp.get("executed") and not r_sp.get("error"):
                w2_verified += 1
            else:
                w2_errors.append(f"stop:{r_sp.get('error')}")

            # Step 8: Reset stopwatch back to 00:00.00
            oc7, _, bc7 = await obs("elements")
            w2_bytes += bc7
            w2_steps += 1
            r_rs, b_rs = await tap_ref_or_label(oc7, "Reset")
            w2_bytes += b_rs
            await asyncio.sleep(0.3)
            if r_rs.get("executed") and not r_rs.get("error"):
                w2_verified += 1
            else:
                w2_errors.append(f"reset:{r_rs.get('error')}")

            out["workflows"]["w2_clock_search_and_stopwatch"] = {
                "ms": round((time.monotonic() - w2_t0) * 1000.0, 1),
                "payload_bytes": w2_bytes,
                "steps": w2_steps,
                "verified_steps": w2_verified,
                "tokyo_found": tokyo_found,
                "errors": w2_errors,
            }

            # -----------------------------------------------------------------
            # W3: Calculator multi-op arithmetic (78 x 6 = 468, Clear, 125 + 375 = 500, Clear)
            # -----------------------------------------------------------------
            w3_t0 = time.monotonic()
            w3_bytes = 0
            w3_errors: list[str] = []

            calc_req: dict[str, Any] = {"op": "launch", "bundle": "com.apple.calculator"}
            if upgraded:
                calc_req["include_image"] = False
            r_calc = await sess.run(calc_req)
            w3_bytes += _payload_bytes(r_calc)
            await asyncio.sleep(0.4)

            async def clear_calc() -> None:
                nonlocal w3_bytes
                o_c, _, bc = await obs("elements")
                w3_bytes += bc
                for lbl in ("All Clear", "Clear", "AC", "C"):
                    if upgraded:
                        e = find_elem(o_c, lbl)
                        if e:
                            r = await sess.run({"op": "tap", "ref": e["ref"], "include_image": False})
                            w3_bytes += _payload_bytes(r)
                            await asyncio.sleep(0.15)
                            return
                    else:
                        if any(str(row[0]).strip() == lbl for row in o_c.get("lines", [])):
                            r = await sess.run({"op": "tap", "label": lbl, "frame": sess.token})
                            w3_bytes += _payload_bytes(r)
                            await asyncio.sleep(0.15)
                            return

            async def calc_seq(keys: list[str]) -> bool:
                nonlocal w3_bytes
                o_k, _, bk = await obs("elements")
                w3_bytes += bk
                coords: dict[str, tuple[int, int]] = {}
                if upgraded:
                    for k in set(keys):
                        e = find_elem(o_k, k)
                        if e and e.get("bounds"):
                            bd = e["bounds"]
                            coords[k] = (int(round((bd[0] + bd[2]) / 2)), int(round((bd[1] + bd[3]) / 2)))
                else:
                    for row in o_k.get("lines", []):
                        txt = str(row[0]).strip()
                        if txt in keys and txt not in coords:
                            coords[txt] = (int(row[1]), int(row[2]))

                for k in keys:
                    if k in coords:
                        req: dict[str, Any] = {"op": "tap", "x": coords[k][0], "y": coords[k][1], "frame": sess.token}
                    else:
                        req = {"op": "tap", "label": k, "frame": sess.token}
                    if upgraded:
                        req["include_image"] = False
                    r = await sess.run(req)
                    w3_bytes += _payload_bytes(r)
                    if r.get("error"):
                        w3_errors.append(f"{k}:{r.get('error')}")
                        return False
                    if upgraded:
                        await asyncio.sleep(0.03)
                return True

            await clear_calc()
            seq1_keys = ["7", "8", "Multiply" if upgraded else "×", "6", "Equals" if upgraded else "="]
            await calc_seq(seq1_keys)
            await asyncio.sleep(0.25)
            oc_r1, _, br1 = await obs("elements")
            w3_bytes += br1
            res1_ok = has_text(oc_r1, "468")

            await clear_calc()
            seq2_keys = ["1", "2", "5", "Add" if upgraded else "+", "3", "7", "5", "Equals" if upgraded else "="]
            await calc_seq(seq2_keys)
            await asyncio.sleep(0.25)
            oc_r2, _, br2 = await obs("elements")
            w3_bytes += br2
            res2_ok = has_text(oc_r2, "500")
            await clear_calc()

            out["workflows"]["w3_calculator_multiop"] = {
                "ms": round((time.monotonic() - w3_t0) * 1000.0, 1),
                "payload_bytes": w3_bytes,
                "expr_78x6_468": res1_ok,
                "expr_125p375_500": res2_ok,
                "errors": w3_errors,
            }

            # -----------------------------------------------------------------
            # W5 (Upgraded only): Cross-app stale-ref safety guard
            # -----------------------------------------------------------------
            if upgraded:
                w5_t0 = time.monotonic()
                await sess.run({"op": "launch", "bundle": "com.apple.mobiletimer", "include_image": False})
                await asyncio.sleep(0.35)
                o_cl, _, _ = await obs("elements")
                clock_ref = next((e["ref"] for e in o_cl.get("elements", []) if e.get("ref")), None)
                await sess.run({"op": "launch", "bundle": "com.apple.Preferences", "include_image": False})
                await asyncio.sleep(0.4)
                await obs("elements")
                r_stale = (
                    await sess.run({"op": "tap", "ref": clock_ref, "include_image": False})
                    if clock_ref
                    else {"executed": False, "error": "no_ref"}
                )
                out["workflows"]["w5_cross_app_stale_ref_guard"] = {
                    "ms": round((time.monotonic() - w5_t0) * 1000.0, 1),
                    "withheld_safely": not bool(r_stale.get("executed")),
                    "error_code": r_stale.get("error"),
                }
        finally:
            if hasattr(sess, "aclose"):
                await sess.aclose()

    return out


def _run_subprocess(repo_root: Path, mode: str, py_exe: str) -> dict[str, Any]:
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{repo_root / 'src'}:{repo_root}"
    proc = subprocess.run(
        [py_exe, __file__, "--worker", mode],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", choices=["baseline", "upgraded"])
    parser.add_argument(
        "--baseline-repo",
        help="Path to baseline Kestrel checkout (required unless --worker is set)",
    )
    parser.add_argument(
        "--upgraded-repo",
        default=str(Path(__file__).resolve().parents[1]),
        help="Path to upgraded Kestrel checkout",
    )
    args = parser.parse_args()

    if args.worker:
        print(json.dumps(asyncio.run(_run_suite_worker(args.worker))))
        return
    if not args.baseline_repo:
        parser.error("--baseline-repo is required")

    py_exe = sys.executable
    baseline = _run_subprocess(Path(args.baseline_repo), "baseline", py_exe)
    time.sleep(0.8)
    upgraded = _run_subprocess(Path(args.upgraded_repo), "upgraded", py_exe)

    summary: dict[str, Any] = {
        "transport": upgraded.get("transport"),
        "baseline_build": baseline.get("build"),
        "upgraded_build": upgraded.get("build"),
        "cold_open_ms": {
            "baseline": baseline.get("cold_open_ms"),
            "upgraded": upgraded.get("cold_open_ms"),
        },
        "workflows": {},
    }
    b_total_ms = 0.0
    u_total_ms = 0.0
    b_total_bytes = 0
    u_total_bytes = 0
    for key in ("w1_settings_drilldown", "w2_clock_search_and_stopwatch", "w3_calculator_multiop"):
        bw = baseline["workflows"][key]
        uw = upgraded["workflows"][key]
        b_total_ms += bw["ms"]
        u_total_ms += uw["ms"]
        b_total_bytes += bw["payload_bytes"]
        u_total_bytes += uw["payload_bytes"]
        pct_bytes = round((1.0 - (uw["payload_bytes"] / max(1, bw["payload_bytes"]))) * 100.0, 1)
        pct_ms = round(((uw["ms"] - bw["ms"]) / max(1.0, bw["ms"])) * 100.0, 1)
        summary["workflows"][key] = {
            "baseline": bw,
            "upgraded": uw,
            "payload_reduction_pct": pct_bytes,
            "latency_delta_pct": pct_ms,
        }
    summary["workflows"]["w5_cross_app_stale_ref_guard"] = upgraded["workflows"].get("w5_cross_app_stale_ref_guard")
    summary["totals_shared_workflows"] = {
        "baseline_ms": round(b_total_ms, 1),
        "upgraded_ms": round(u_total_ms, 1),
        "latency_delta_pct": round(((u_total_ms - b_total_ms) / max(1.0, b_total_ms)) * 100.0, 1),
        "baseline_bytes": b_total_bytes,
        "upgraded_bytes": u_total_bytes,
        "payload_reduction_pct": round((1.0 - (u_total_bytes / max(1, b_total_bytes))) * 100.0, 1),
    }
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
