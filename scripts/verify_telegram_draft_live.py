#!/usr/bin/env python3
"""Live First-Milestone check on Telegram Saved Messages (strictly privacy-safe).

Verifies on a real paired iPhone without installing any iPhone app:
  1. Opens Telegram and navigates ONLY to Saved Messages (never another person's chat).
  2. Identifies the composer input field when empty (placeholder vs value distinct).
  3. Types a harmless canary draft ("Kestrel test draft") without pressing Send.
  4. Identifies the composer value, distinguishes value from placeholder, and locates
     the enabled Send control WITHOUT pressing it, recording exact source/evidence
     and noting if Vision took over anywhere.
  5. Clears the canary draft so Saved Messages is left clean.

Outputs ONLY structural booleans, allowlisted UI chrome cues, sources, timings,
and control geometry/evidence. Never prints private messages, contacts, device IDs,
or screenshots.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from kestrel.session import Session, open_phone, paired_device

TELEGRAM_BUNDLE = "ph.telegra.Telegraph"
CANARY = "Kestrel test draft"

# Strict allowlist of generic Telegram UI chrome tokens safe to report for navigation diagnostics.
SAFE_CHROME_TOKENS = (
    "saved messages",
    "settings",
    "chats",
    "contacts",
    "calls",
    "back",
    "search",
    "cancel",
    "close",
    "message",
    "send",
    "attach",
    "voice",
    "record",
    "sticker",
    "emoji",
    "passcode",
    "unlock",
)


def _all_controls(sess: Session, obs: dict[str, Any]) -> list[dict[str, Any]]:
    """Return full control list from the latest fused snapshot (falling back to obs elements)."""
    snap = sess.refs.latest
    if snap is not None:
        return [c.to_compact_dict() for c in snap.controls]
    return list(obs.get("elements", []))


def _vision_lines(sess: Session, obs: dict[str, Any]) -> list[tuple[str, float, float]]:
    """Return Vision OCR (text, cx, cy) from latest screen observation."""
    screen = sess.previous
    if screen is not None and getattr(screen, "lines", None):
        out: list[tuple[str, float, float]] = []
        for line in screen.lines:
            out.append((str(line.text), float(line.center[0]), float(line.center[1])))
        return out
    return [
        (str(row[0]), float(row[1]), float(row[2]))
        for row in obs.get("lines", [])
        if len(row) >= 3
    ]


def _safe_chrome_summary(controls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for e in controls:
        lbl = (e.get("label") or e.get("placeholder") or "").strip()
        low = lbl.casefold()
        matched = next((tok for tok in SAFE_CHROME_TOKENS if tok in low), None)
        if matched:
            found.append(
                {
                    "token": matched,
                    "role": e.get("role"),
                    "source": e.get("source"),
                    "bounds": e.get("bounds"),
                }
            )
    return found[:25]


def _find_composer(controls: list[dict[str, Any]], vision_lines: list[tuple[str, float, float]]) -> dict[str, Any] | None:
    # Prefer actual AX/fused text_field or text_area in the composer bar (not the right-side voice button)
    candidates = [
        e
        for e in controls
        if e.get("role") in ("text_field", "text_area")
        and e.get("bounds")
        and e["bounds"][1] >= 350
        and e["bounds"][0] < 340
    ]
    if candidates:
        return max(candidates, key=lambda e: (e["bounds"][2] - e["bounds"][0], e["bounds"][1]))
    # Secondary: non-button element labeled "Message" in composer bar (x between 50 and 350)
    mid = [
        e
        for e in controls
        if e.get("role") != "button"
        and "message" in ((e.get("label") or "") + " " + (e.get("placeholder") or "")).casefold()
        and e.get("bounds")
        and e["bounds"][1] >= 400
        and 40 <= e["bounds"][0] <= 340
    ]
    if mid:
        return mid[0]
    # Vision fallback: "Message" placeholder text in composer area
    for text, cx, cy in vision_lines:
        if text.strip().casefold() == "message" and cy >= 400 and 50 <= cx <= 340:
            return {
                "ref": None,
                "role": "text_field",
                "label": "Message",
                "placeholder": "Message",
                "source": "vision",
                "bounds": [cx - 40, cy - 16, cx + 160, cy + 16],
                "value": None,
                "value_present": False,
                "focused": False,
            }
    return None


def _find_send(controls: list[dict[str, Any]], composer: dict[str, Any] | None) -> dict[str, Any] | None:
    cy = None
    if composer and composer.get("bounds"):
        cy = (composer["bounds"][1] + composer["bounds"][3]) / 2.0
    send_btns = []
    for e in controls:
        low_lbl = (e.get("label") or "").casefold()
        low_id = (e.get("identifier") or "").casefold()
        bounds = e.get("bounds")
        if not bounds:
            continue
        # Must be on the RIGHT side of the composer (exclude left-side Attach / Send media button at x < 240)
        if bounds[0] < 240:
            continue
        if "media" in low_lbl or "attach" in low_lbl or "voice" in low_lbl or "video" in low_lbl:
            continue
        if "send" not in low_lbl and "send" not in low_id:
            continue
        if e.get("role") not in ("button", "image", "other", "text"):
            continue
        if cy is not None and abs(((bounds[1] + bounds[3]) / 2.0) - cy) > 120:
            continue
        send_btns.append(e)
    if not send_btns:
        return None
    send_btns.sort(
        key=lambda e: (
            0 if e.get("role") == "button" else 1,
            -(e.get("bounds") or [0, 0, 0, 0])[0],
        )
    )
    return send_btns[0]


def _is_in_saved_messages(
    controls: list[dict[str, Any]],
    vision_lines: list[tuple[str, float, float]],
) -> tuple[bool, str | None]:
    for e in controls:
        if (
            "saved messages" in (e.get("label") or "").casefold()
            and e.get("bounds")
            and e["bounds"][1] <= 190
        ):
            return True, f"control:{e.get('source')}"
    for text, _cx, cy in vision_lines:
        if "saved messages" in text.casefold() and cy <= 190:
            return True, "vision_header"
    return False, None


def _find_settings_tab(controls: list[dict[str, Any]]) -> dict[str, Any] | None:
    tabs = [
        e
        for e in controls
        if "settings" in (e.get("label") or "").casefold()
        and e.get("bounds")
        and e["bounds"][1] >= 760
        and e.get("ref")
    ]
    if not tabs:
        return None
    tabs.sort(key=lambda e: -(e.get("bounds") or [0, 0, 0, 0])[0])
    return tabs[0]


async def _clear_composer_hid(b, sess: Session, composer: dict[str, Any] | None, max_chars: int = 32) -> bool:
    """Clear any canary draft using focus + Cmd+A + repeated Backspaces (NEVER presses Send)."""
    from kestrel.keyboard_hid import type_reports

    if b.keyboard is None:
        return False
    if composer and composer.get("bounds"):
        cb = composer["bounds"]
        # Tap toward the right side of the text field so cursor lands at end of text
        tx = int(round(cb[0] + (cb[2] - cb[0]) * 0.85))
        ty = int(round((cb[1] + cb[3]) / 2.0))
        await sess.run({"op": "tap", "at": [tx, ty]})
        await asyncio.sleep(0.25)
    # Cmd+A + Backspace, then burst of Backspaces to handle custom text views that ignore Cmd+A
    reports = [(227, 4), (0, 42)] + [(0, 42)] * max_chars
    await type_reports(b.hid, b.keyboard, reports)
    await asyncio.sleep(0.35)
    obs_clean = await sess.run({"op": "observe", "view": "elements"})
    ctrls_clean = _all_controls(sess, obs_clean)
    vlines_clean = _vision_lines(sess, obs_clean)
    comp_clean = _find_composer(ctrls_clean, vlines_clean)
    clean_in_ax = bool(
        comp_clean and CANARY.casefold() in str(comp_clean.get("value") or "").casefold()
    )
    clean_in_vis = any(
        CANARY.casefold() in text.casefold() for text, _cx, _cy in vlines_clean
    )
    return not (clean_in_ax or clean_in_vis)


async def run_telegram_check() -> dict[str, Any]:
    serial = paired_device()
    report: dict[str, Any] = {
        "milestone": "telegram_draft_saved_messages",
        "pressed_send": False,
        "nav_steps": [],
    }
    t0 = time.monotonic()
    async with open_phone(serial, still=False) as (transport, b):
        report["transport"] = transport
        report["ios_version"] = getattr(b.info.rsd, "product_version", None)
        report["geometry"] = b.geometry.to_dict()
        sess = Session(b, serial=serial)
        try:
            apps = await sess._installed_apps()
            installed = any(bundle == TELEGRAM_BUNDLE for _, bundle in apps)
            report["telegram_installed"] = installed
            if not installed:
                report["status"] = "skipped_not_installed"
                return report

            await sess.run({"op": "launch", "bundle": TELEGRAM_BUNDLE})
            await asyncio.sleep(0.9)
            obs0 = await sess.run({"op": "observe", "view": "elements"})
            ctrls0 = _all_controls(sess, obs0)
            vlines0 = _vision_lines(sess, obs0)
            in_saved, header_src = _is_in_saved_messages(ctrls0, vlines0)

            if not in_saved:
                settings_tab = _find_settings_tab(ctrls0)
                if settings_tab is None:
                    back_btn = next(
                        (
                            e
                            for e in ctrls0
                            if (
                                "back" in (e.get("label") or "").casefold()
                                or (e.get("label") or "").strip().casefold() == "chats"
                            )
                            and e.get("bounds")
                            and e["bounds"][1] <= 150
                            and e["bounds"][0] <= 140
                            and e.get("ref")
                        ),
                        None,
                    )
                    if back_btn is not None:
                        await sess.run({"op": "tap", "ref": back_btn["ref"]})
                        report["nav_steps"].append("tapped_back_to_root")
                        await asyncio.sleep(0.6)
                        obs0 = await sess.run({"op": "observe", "view": "elements"})
                        ctrls0 = _all_controls(sess, obs0)
                        settings_tab = _find_settings_tab(ctrls0)

                if settings_tab is not None:
                    await sess.run({"op": "tap", "ref": settings_tab["ref"]})
                    report["nav_steps"].append("tapped_settings_tab")
                    await asyncio.sleep(0.6)
                    obs_set = await sess.run({"op": "observe", "view": "elements"})
                    ctrls_set = _all_controls(sess, obs_set)
                    saved_row = next(
                        (
                            e
                            for e in ctrls_set
                            if "saved messages" in (e.get("label") or "").casefold()
                            and e.get("bounds")
                            and e["bounds"][1] > 140
                            and e.get("ref")
                        ),
                        None,
                    )
                    if saved_row is not None:
                        await sess.run({"op": "tap", "ref": saved_row["ref"]})
                        report["nav_steps"].append("tapped_saved_messages_row")
                        await asyncio.sleep(0.8)

            obs_chat = await sess.run({"op": "observe", "view": "elements"})
            ctrls_chat = _all_controls(sess, obs_chat)
            vlines_chat = _vision_lines(sess, obs_chat)
            in_saved_messages, header_source = _is_in_saved_messages(ctrls_chat, vlines_chat)
            report["in_saved_messages"] = in_saved_messages
            report["saved_messages_header_source"] = header_source
            if not in_saved_messages:
                report["status"] = "withheld_not_in_saved_messages"
                report["sources"] = obs_chat.get("sources")
                report["final_chrome"] = _safe_chrome_summary(ctrls_chat)
                return report

            composer_empty = _find_composer(ctrls_chat, vlines_chat)
            # If a leftover canary draft from a prior run is present, clear it first so before_typing is genuinely empty
            has_leftover = any(
                CANARY.casefold() in text.casefold() for text, _cx, _cy in vlines_chat
            ) or bool(
                composer_empty and CANARY.casefold() in str(composer_empty.get("value") or "").casefold()
            )
            if has_leftover and composer_empty is not None:
                await _clear_composer_hid(b, sess, composer_empty, max_chars=len(CANARY) + 12)
                obs_chat = await sess.run({"op": "observe", "view": "elements"})
                ctrls_chat = _all_controls(sess, obs_chat)
                vlines_chat = _vision_lines(sess, obs_chat)
                composer_empty = _find_composer(ctrls_chat, vlines_chat)

            report["before_typing"] = {
                "sources": obs_chat.get("sources"),
                "composer_found": composer_empty is not None,
                "composer_ref": composer_empty.get("ref") if composer_empty else None,
                "composer_role": composer_empty.get("role") if composer_empty else None,
                "composer_source": composer_empty.get("source") if composer_empty else None,
                "composer_bounds": composer_empty.get("bounds") if composer_empty else None,
                "value_present": bool(composer_empty.get("value_present")) if composer_empty else None,
                "placeholder_distinct": bool(
                    composer_empty
                    and (composer_empty.get("placeholder") or composer_empty.get("label"))
                    and not composer_empty.get("value_present")
                ),
                "send_visible_when_empty": _find_send(ctrls_chat, composer_empty) is not None,
                "composer_bar_chrome": [
                    c for c in _safe_chrome_summary(ctrls_chat) if c.get("bounds") and c["bounds"][1] >= 750
                ],
            }
            if composer_empty is None:
                report["status"] = "composer_not_found"
                return report

            # Focus and type harmless canary draft (NEVER pressing Send!)
            vision_took_over: list[str] = []
            if composer_empty.get("ref"):
                r_type = await sess.run(
                    {"op": "type", "ref": composer_empty["ref"], "text": CANARY, "mode": "replace"}
                )
            else:
                vision_took_over.append("composer_focused_via_vision_coords")
                cb = composer_empty["bounds"]
                cx = int(round((cb[0] + cb[2]) / 2.0))
                cy = int(round((cb[1] + cb[3]) / 2.0))
                await sess.run({"op": "tap", "at": [cx, cy]})
                await asyncio.sleep(0.4)
                r_type = await sess.run({"op": "type", "text": CANARY})
            await asyncio.sleep(0.6)

            obs_draft = await sess.run({"op": "observe", "view": "elements"})
            ctrls_draft = _all_controls(sess, obs_draft)
            vlines_draft = _vision_lines(sess, obs_draft)
            composer_draft = _find_composer(ctrls_draft, vlines_draft)
            send_btn = _find_send(ctrls_draft, composer_draft)

            canary_in_ax_value = bool(
                composer_draft and CANARY.casefold() in str(composer_draft.get("value") or "").casefold()
            )
            canary_in_ax_label = bool(
                composer_draft and CANARY.casefold() in str(composer_draft.get("label") or "").casefold()
            )
            canary_in_vision = any(
                CANARY.casefold() in text.casefold() for text, _cx, _cy in vlines_draft
            )
            if not canary_in_ax_value and canary_in_vision:
                vision_took_over.append("composer_value_confirmed_by_vision")
            if send_btn and send_btn.get("source") == "vision":
                vision_took_over.append("send_button_located_by_vision")

            report["draft_verified"] = {
                "typed_executed": bool(r_type.get("executed", True)),
                "observation_id": obs_draft.get("observation_id"),
                "sources": obs_draft.get("sources"),
                "keyboard_visible": obs_draft.get("keyboard_visible"),
                "composer": (
                    {
                        "ref": composer_draft.get("ref"),
                        "role": composer_draft.get("role"),
                        "source": composer_draft.get("source"),
                        "focused": composer_draft.get("focused"),
                        "identifier": composer_draft.get("identifier"),
                        "value_matches_canary": canary_in_ax_value,
                        "label_matches_canary": canary_in_ax_label,
                        "vision_confirms_canary": canary_in_vision,
                        "value_distinct_from_placeholder": (
                            (canary_in_ax_value or canary_in_vision)
                            and str(composer_draft.get("value") or "").casefold()
                            != str(composer_draft.get("placeholder") or "Message").casefold()
                        ),
                        "bounds": composer_draft.get("bounds"),
                    }
                    if composer_draft
                    else None
                ),
                "send_control": (
                    {
                        "ref": send_btn.get("ref"),
                        "role": send_btn.get("role"),
                        "label": send_btn.get("label"),
                        "identifier": send_btn.get("identifier"),
                        "enabled": send_btn.get("enabled"),
                        "source": send_btn.get("source"),
                        "bounds": send_btn.get("bounds"),
                        "pressed": False,
                    }
                    if send_btn
                    else None
                ),
                "composer_bar_chrome_after": [
                    c for c in _safe_chrome_summary(ctrls_draft) if c.get("bounds") and c["bounds"][1] >= 420
                ],
                "vision_takeover_points": vision_took_over,
                "ax_fallback_error": sess.ax_reader.last_error,
                "coverage_warnings": obs_draft.get("coverage_warnings", []),
            }

            # Clean up canary draft reliably (NEVER pressing Send!)
            report["draft_cleared"] = await _clear_composer_hid(
                b, sess, composer_draft or composer_empty, max_chars=len(CANARY) + 12
            )
            report["status"] = "completed"
        finally:
            await sess.aclose()
    report["elapsed_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
    return report


if __name__ == "__main__":
    print(json.dumps(asyncio.run(run_telegram_check()), indent=2))
