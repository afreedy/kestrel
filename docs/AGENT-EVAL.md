# Checking that agents use the world model

Kestrel can route ordinary label taps, label typing and coordinate taps through accessibility. Explicit refs, goals and focused typing may omit `routed`.

- `routed: "ax"` means Kestrel chose the accessibility path. Check `verified` and the verification evidence separately. An unchecked tap reports `dispatched`.
- `routed: "ocr:<reason>"` means it stayed on the OCR path, and the reason says why. For example, `target_not_found`, `ambiguous_target`, `no_control_at_point`, `review_label`, `args` or `no_ax_controls`.
- A batch result also carries `routed: {"ax": n, "ocr": m}`.

For ordinary taps, accessibility identifies the control. A label tap can match a unique first line of a multiline accessibility label. OCR may read a different string, especially when a row includes a preview and timestamp. Kestrel can resolve that conflict with a fresh accessibility identity and hit test. Sensitive fields, review actions and unresolved conflicts keep their safeguards.

If a field has no accessibility label, the router can match a unique visible hint inside an empty editable field. It rechecks the hint and the accessibility target before typing. An empty observation no longer disables accessibility for the rest of the app session. When a visible hint has no editable target, Kestrel checks once for a newer accessibility snapshot before falling back. This refresh never repeats input.

A registered Intent has only a visible readback after dispatch. Its `set_all` receipt reports `visible_only` or `partial_truncated` when rows are visible. Whole-list verification stays false and counts that require before-and-after evidence are null. Inspect remaining rows independently without replaying the Intent.

For capture diagnostics, inspect `live_ax.last_decision` on an elements observation. `subscription` used a fresh push. `dump_after:no_ax_hit` means the initial point missed and the reader tried a separate tree dump. Check the returned sources to see whether it succeeded.

A routed tap on a switch or checkbox checks that its state flipped. A routed tap on an unselected tab checks that it became selected. If the check doesn't confirm, the result has `implicit_check: "unconfirmed"` instead of an error.

Set `KESTREL_AUTO_AX=0` to turn routing off.

## Adoption log

The stdio MCP server appends one line per step to `~/Library/Application Support/Kestrel/adoption.jsonl`. It records only the op, the target kind (`label`, `ref`, `xy`, `near`, `focused`, `goal`, `set_all`), the route, `verified`, the outcome and a machine error code. Labels, typed text, coordinates and screen content are never written. Free-text errors are stored as `message`. Set `KESTREL_ADOPTION_LOG=0` to turn it off.

```bash
python scripts/adoption_report.py --since-minutes 30
python scripts/adoption_report.py --build 0.1.0-alpha.1+<id> --json
```

`world_model_share` is the fraction of attempted input steps (tap, type, goal, set_all) that went through the world model. That includes steps where the agent chose a ref, goal or set_all, and steps Kestrel routed for it.

## Prompts

Run each in a fresh chat for each model you care about, then run the report for that window. Use natural wording. Don't name ops.

1. Make a Reminders list called "Packing Test" with passport, charger, earbuds, sunscreen, adapter and snacks, then check them all off.
2. Check the weather and write today's temp, high and low into a new note called "Weather Check", one per line.
3. Turn off every alarm in Clock except the earliest one.
4. In Settings, tell me whether True Tone and Night Shift are on.
5. Open Clock, start the stopwatch, wait five seconds, then stop it and tell me the time.

Things to check:

- `world_model_share` should be high in Apple apps. A low share with many `ocr:no_control_at_point` reasons means agents are tapping blank space or custom views.
- Prompt 1 should use `set_all`. Require complete coverage and verified results. Check all six rows.
- Use test alarms for prompt 3. Identify the earliest alarm first, use individual goals for the others and confirm the exempt alarm is unchanged. A blanket `set_all` fails this test.
- `errors` should not include `message` repeatedly. That usually means validator rejections the guidance should prevent.
- Separate offline results from device results when you report. The log only covers calls made through the stdio server.
