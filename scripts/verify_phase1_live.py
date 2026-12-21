#!/usr/bin/env python3
"""Live physical iPhone end-to-end verification for Phase 1A + 1B (reversible safe workflows).

Tests easy-to-hard workflows over paired Wi-Fi or USB using Kestrel's Session:
  1. Calculator: structured observe(view=elements), semantic ref taps (7 + 5 = 12), clear.
  2. Clock: World Clock -> Add (+) -> search 'Oslo' -> verify -> Cancel (no city added).
  3. Settings: structured observe(view=elements), inspect(ref, subtree), scroll tracking,
     changes_since delta, and safe crop_ref.
  4. Still capture + legacy feature-off regression check (view=legacy & ax=off).
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from kestrel.session import Session, open_phone, paired_device


async def _run_op(sess: Session, op_dict: dict[str, Any]) -> dict[str, Any]:
    return await sess.run(op_dict)


async def run_live_suite() -> dict[str, Any]:
    serial = paired_device()
    report: dict[str, Any] = {"workflows": {}}

    # Session 1: Mirror video (default) across Calculator, Clock, Settings
    t0 = time.monotonic()
    async with open_phone(serial, still=False) as (transport, b):
        report["transport"] = transport
        report["ios_version"] = getattr(b.info.rsd, "product_version", None)
        report["geometry"] = b.geometry.to_dict()
        report["mirror_open_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
        sess = Session(b, serial=serial)
        try:
            # -----------------------------------------------------------------
            # 1. Calculator (Easy): observe(elements) + semantic taps + clear
            # -----------------------------------------------------------------
            calc_out: dict[str, Any] = {}
            await _run_op(sess, {"op": "launch", "bundle": "com.apple.calculator"})
            obs_calc = await _run_op(sess, {"op": "observe", "view": "elements"})
            calc_out["observation_id"] = obs_calc.get("observation_id")
            calc_out["sources"] = obs_calc.get("sources")
            calc_out["compact_count"] = len(obs_calc.get("elements", []))
            calc_out["jpeg_omitted"] = "jpeg" not in obs_calc

            # Clear first if AC or C exists, then tap 7, +, 5, =
            for key_lbl in ("All Clear", "Clear", "AC"):
                el = next((e for e in obs_calc.get("elements", []) if e.get("label") == key_lbl), None)
                if el:
                    await _run_op(sess, {"op": "tap", "ref": el["ref"]})
                    break
            t_seq = time.monotonic()
            tap_receipts = []
            for label_opts in (("7",), ("Add", "+"), ("5",), ("Equals", "=")):
                cur = await _run_op(sess, {"op": "observe", "view": "elements"})
                match = next(
                    (e for e in cur.get("elements", []) if (e.get("label") or "") in label_opts),
                    None,
                )
                if match:
                    r = await _run_op(sess, {"op": "tap", "ref": match["ref"]})
                    tap_receipts.append({
                        "label": match.get("label"),
                        "executed": r.get("executed"),
                        "source": r.get("receipt", {}).get("chosen_source"),
                        "reval_ms": r.get("receipt", {}).get("stage_ms", {}).get("revalidation"),
                    })
            after_calc = await _run_op(sess, {"op": "observe", "view": "elements"})
            texts_calc = [
                str(e.get("value") or e.get("label") or "") for e in after_calc.get("elements", [])
            ]
            calc_out["taps"] = tap_receipts
            calc_out["sequence_ms"] = round((time.monotonic() - t_seq) * 1000.0, 1)
            calc_out["saw_12"] = any("12" in t for t in texts_calc)
            # Clean up calculator display
            for key_lbl in ("All Clear", "Clear", "AC"):
                el = next((e for e in after_calc.get("elements", []) if e.get("label") == key_lbl), None)
                if el:
                    await _run_op(sess, {"op": "tap", "ref": el["ref"]})
                    break
            report["workflows"]["calculator"] = calc_out

            # -----------------------------------------------------------------
            # 2. Clock (Medium): World Clock -> Add -> Search Oslo -> Cancel
            # -----------------------------------------------------------------
            clock_out: dict[str, Any] = {}
            await _run_op(sess, {"op": "launch", "bundle": "com.apple.mobiletimer"})
            obs_clk1 = await _run_op(sess, {"op": "observe", "view": "elements"})
            wc = next(
                (e for e in obs_clk1.get("elements", []) if "World Clock" in (e.get("label") or "")),
                None,
            )
            if wc:
                await _run_op(sess, {"op": "tap", "ref": wc["ref"]})
            obs_clk2 = await _run_op(sess, {"op": "observe", "view": "elements"})
            clock_out["world_clock_obs"] = obs_clk2.get("observation_id")
            clock_out["world_clock_elements"] = len(obs_clk2.get("elements", []))

            add_btn = next(
                (
                    e
                    for e in obs_clk2.get("elements", [])
                    if e.get("role") == "button"
                    and (e.get("label") or "").strip().casefold() in ("add", "+")
                ),
                None,
            )
            clock_out["found_add_button"] = add_btn is not None
            if add_btn:
                r_add = await _run_op(sess, {"op": "tap", "ref": add_btn["ref"]})
                clock_out["add_tap_executed"] = r_add.get("executed")
                await asyncio.sleep(0.4)
                obs_sheet = await _run_op(sess, {"op": "observe", "view": "elements"})
                clock_out["sheet_modal_state"] = obs_sheet.get("modal_state")
                search_el = next(
                    (
                        e
                        for e in obs_sheet.get("elements", [])
                        if e.get("role") in ("search_field", "text_field")
                        or (e.get("label") or "").strip().casefold() == "search"
                    ),
                    None,
                )
                clock_out["found_search_field"] = search_el is not None
                if search_el:
                    r_type = await _run_op(
                        sess,
                        {"op": "type", "ref": search_el["ref"], "text": "Oslo", "mode": "replace"},
                    )
                    clock_out["typed_oslo"] = r_type.get("executed")
                    await asyncio.sleep(0.8)
                    obs_oslo = await _run_op(
                        sess,
                        {
                            "op": "observe",
                            "view": "changes_since",
                            "since_observation": obs_sheet.get("observation_id"),
                        },
                    )
                    clock_out["changes_since_ok"] = "delta" in obs_oslo or "elements" in obs_oslo
                    obs_oslo_full = await _run_op(sess, {"op": "observe", "view": "elements"})
                    clock_out["saw_oslo_norway"] = any(
                        "oslo" in (str(e.get("label") or "") + " " + str(e.get("value") or "")).casefold()
                        for e in obs_oslo_full.get("elements", [])
                    )
                # Always Cancel without adding any city
                obs_cancel = await _run_op(sess, {"op": "observe", "view": "elements"})
                cancel_btn = next(
                    (
                        e
                        for e in obs_cancel.get("elements", [])
                        if (e.get("label") or "").strip().casefold() in ("cancel", "close", "dismiss")
                    ),
                    None,
                )
                if cancel_btn:
                    await _run_op(sess, {"op": "tap", "ref": cancel_btn["ref"]})
                    clock_out["cancelled_cleanly"] = True
            report["workflows"]["clock_city_picker"] = clock_out

            # -----------------------------------------------------------------
            # 3. Settings (Medium-Hard): inspect subtree, crop_ref, scroll tracking
            # -----------------------------------------------------------------
            set_out: dict[str, Any] = {}
            await _run_op(sess, {"op": "launch", "bundle": "com.apple.Preferences"})
            obs_set1 = await _run_op(sess, {"op": "observe", "view": "elements"})
            set_out["observation_id"] = obs_set1.get("observation_id")
            set_out["element_count"] = len(obs_set1.get("elements", []))
            set_out["switches_seen"] = sum(
                1 for e in obs_set1.get("elements", []) if e.get("role") == "switch"
            )
            # Inspect first visible non-secure button subtree + safe icon crop
            sample_el = next(
                (e for e in obs_set1.get("elements", []) if e.get("label") and not e.get("secure")),
                None,
            )
            if sample_el:
                insp = await _run_op(
                    sess,
                    {"op": "inspect", "ref": sample_el["ref"], "subtree": True, "crop_ref": sample_el["ref"]},
                )
                set_out["inspect_subtree_count"] = len(insp.get("subtree", []))
                set_out["crop_returned"] = bool(insp.get("crop"))
            # Scroll tracking down and back up (read-only)
            snap1 = sess.refs.latest
            if snap1:
                sess.scroll_tracker.record_snapshot(snap1)
            await _run_op(sess, {"op": "swipe", "direction": "up"})
            obs_set2 = await _run_op(sess, {"op": "observe", "view": "elements"})
            snap2 = sess.refs.latest
            if snap2:
                sc_rep = sess.scroll_tracker.record_snapshot(snap2)
                set_out["scroll_down"] = {
                    "moved": sc_rep.moved,
                    "overlap_ratio": sc_rep.overlap_ratio,
                    "new_items_count": len(sc_rep.new_items),
                    "end_of_list": sc_rep.end_of_list,
                }
            await _run_op(sess, {"op": "swipe", "direction": "down"})
            report["workflows"]["settings_structured"] = set_out
        finally:
            await sess.aclose()

    # Session 2: Still capture + feature-off (ax="off") + legacy default regression check
    t_still = time.monotonic()
    async with open_phone(serial, still=True) as (transport2, b2):
        sess2 = Session(b2, serial=serial)
        try:
            leg = await _run_op(sess2, {"op": "observe"})
            vis_only = await _run_op(sess2, {"op": "observe", "view": "elements", "ax": "off"})
            report["workflows"]["still_and_legacy"] = {
                "transport": transport2,
                "still_open_ms": round((time.monotonic() - t_still) * 1000.0, 1),
                "legacy_has_jpeg": bool(leg.get("jpeg")),
                "legacy_has_lines": isinstance(leg.get("lines"), list),
                "ax_off_sources": vis_only.get("sources"),
                "ax_off_elements": len(vis_only.get("elements", [])),
            }
        finally:
            await sess2.aclose()

    return report


if __name__ == "__main__":
    print(json.dumps(asyncio.run(run_live_suite()), indent=2))
