#!/usr/bin/env python3
"""Summarise how Kestrel was used, from local Claude Code and Codex session logs.

Only call metadata is read out: operation, duration, build, error template, and
verification flags. Labels, typed text, screen lines and images are never stored
or printed. Error text has quotes and digits removed; still read the output before sharing it.

scripts/adoption_report.py covers which routing paths ran. This one reads the client logs, so it
also sees how long each call took and how long the agent spent between calls.

  python3 -I scripts/usage_report.py --since 2026-12-20 [--jsonl calls.jsonl]
"""

import argparse
import collections
import datetime as dt
import glob
import json
import os
import re
import statistics

QUOTED = re.compile(r"""(["'`])(?:(?!\1).)*\1""")


def template(error):
    """An error with anything quoted or numeric removed, so no screen text survives."""
    text = QUOTED.sub("'…'", str(error))
    text = re.sub(r"\d+", "N", text)
    return text[:110]


def result_data(content, depth=0):
    """The engine's JSON object, unwrapping clients that nest the MCP result."""
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            return {"error": content} if content.lstrip().startswith(("Error", "MCP ")) else {}
    if isinstance(content, dict):
        if "content" in content and depth < 3:
            return result_data(content["content"], depth + 1)
        return content
    merged = {}
    for block in content or []:
        if isinstance(block, dict) and block.get("type") == "text":
            merged.update(result_data(block.get("text", ""), depth + 1))
    return merged


def record(client, session, start_ms, dur_ms, args, data):
    steps = args.get("steps") or []
    receipts = [s for s in data.get("steps") or [] if isinstance(s, dict)]
    error = data.get("error") or next((s["error"] for s in receipts if s.get("error")), None)
    return {
        "client": client, "session": session, "start_ms": start_ms, "dur_ms": dur_ms,
        "op": args.get("op"), "steps": [s.get("op") for s in steps if isinstance(s, dict)],
        "view": args.get("view"), "build": data.get("build"),
        "error": template(error) if error else None,
        "engine_ms": data.get("total_ms") or data.get("ms"),
        "verified": data.get("verified"), "executed": data.get("executed"),
        "uncertain": bool(data.get("uncertain")),
        "warnings": sorted({template(w) for w in data.get("warnings") or []}),
        "stages": data.get("stages"), "timing": data.get("timing"),
    }


def when(stamp):
    return int(dt.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp() * 1000)


def claude_calls(pattern):
    for path in glob.glob(pattern):
        pending = {}
        for line in open(path, errors="replace"):
            if "kestrel" not in line and "tool_result" not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            content = (row.get("message") or {}).get("content")
            if not isinstance(content, list) or not row.get("timestamp"):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use" and block.get("name", "").endswith("__kestrel"):
                    pending[block["id"]] = (when(row["timestamp"]), block.get("input") or {})
                elif block.get("type") == "tool_result" and block.get("tool_use_id") in pending:
                    start, args = pending.pop(block["tool_use_id"])
                    data = result_data(block.get("content"))
                    if block.get("is_error") and not data.get("error"):
                        data["error"] = "client_rejected_or_failed"
                    yield record("claude", os.path.basename(path)[:8], start,
                                 when(row["timestamp"]) - start, args, data)


def codex_calls(pattern):
    for path in glob.glob(pattern, recursive=True):
        for line in open(path, errors="replace"):
            if '"McpToolCall"' not in line or "kestrel" not in line:
                continue
            try:
                payload = json.loads(line).get("payload") or {}
            except ValueError:
                continue
            item = payload.get("item") or {}
            if item.get("tool") != "kestrel":
                continue
            took = item.get("duration") or {}
            yield record("codex", os.path.basename(path)[-41:-33], payload.get("started_at_ms"),
                         int(took.get("secs", 0) * 1000 + took.get("nanos", 0) / 1e6),
                         item.get("arguments") or {}, result_data(item.get("result")))


def pct(values, q):
    values = sorted(values)
    return values[min(len(values) - 1, int(len(values) * q))] if values else 0


def summarise(rows, gap_limit_ms):
    out = [f"calls {len(rows)}   sessions {len({(r['client'], r['session']) for r in rows})}"]
    failed = [r for r in rows if r["error"]]
    out.append(f"calls with an error {len(failed)} ({100 * len(failed) / max(1, len(rows)):.0f}%)")

    tasks, previous = [], {}
    for r in sorted(rows, key=lambda r: r["start_ms"]):
        key = (r["client"], r["session"])
        last = previous.get(key)
        gap = r["start_ms"] - last["start_ms"] - last["dur_ms"] if last else None
        if gap is None or gap > gap_limit_ms:
            tasks.append({"calls": 0, "tool": 0, "between": 0, "errors": 0})
            r["task"] = tasks[-1]
        else:
            r["task"] = last["task"]
            r["task"]["between"] += max(0, gap)
        r["task"]["calls"] += 1
        r["task"]["tool"] += r["dur_ms"]
        r["task"]["errors"] += bool(r["error"])
        previous[key] = r

    tool = sum(t["tool"] for t in tasks)
    between = sum(t["between"] for t in tasks)
    out.append(f"tasks {len(tasks)}   time inside Kestrel {tool / 1000:.0f}s   "
               f"time between calls {between / 1000:.0f}s "
               f"({100 * between / max(1, tool + between):.0f}% of task wall time)")
    multi = [t for t in tasks if t["calls"] > 1]
    for name, group in (("clean tasks", [t for t in multi if not t["errors"]]),
                        ("tasks with an error", [t for t in multi if t["errors"]])):
        if group:
            out.append(f"  {name}: n={len(group)} median calls "
                       f"{statistics.median(t['calls'] for t in group):.0f}, median wall "
                       f"{statistics.median(t['tool'] + t['between'] for t in group) / 1000:.0f}s")

    out.append("\nby operation (calls, errors, median ms, p90 ms)")
    by_op = collections.defaultdict(list)
    for r in rows:
        by_op[r["op"]].append(r)
    for op, group in sorted(by_op.items(), key=lambda kv: -len(kv[1])):
        durations = [r["dur_ms"] for r in group]
        out.append(f"  {str(op):16} {len(group):5} {sum(bool(r['error']) for r in group):5} "
                   f"{statistics.median(durations):8.0f} {pct(durations, .9):8.0f}")

    out.append("\nerrors (count, seconds spent in the failed calls, template)")
    by_error = collections.defaultdict(list)
    for r in failed:
        by_error[r["error"]].append(r["dur_ms"])
    for error, durations in sorted(by_error.items(), key=lambda kv: -len(kv[1])):
        out.append(f"  {len(durations):4} {sum(durations) / 1000:7.1f}s  {error}")

    warned = collections.Counter(w for r in rows for w in r["warnings"])
    if warned:
        out.append("\nwarnings")
        out.extend(f"  {n:4}  {w}" for w, n in warned.most_common(15))
    return "\n".join(out)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--since", default="2026-01-01", help="YYYY-MM-DD, local time")
    parser.add_argument("--claude", default="~/.claude/projects/*/*.jsonl")
    parser.add_argument("--codex", default="~/.codex/sessions/**/*.jsonl")
    parser.add_argument("--gap", type=float, default=90, help="seconds of quiet that end a task")
    parser.add_argument("--jsonl", help="also write one metadata row per call")
    args = parser.parse_args()
    since = dt.datetime.fromisoformat(args.since).timestamp() * 1000
    rows = [r for r in [*claude_calls(os.path.expanduser(args.claude)),
                        *codex_calls(os.path.expanduser(args.codex))]
            if r["start_ms"] and r["start_ms"] >= since]
    if args.jsonl:
        with open(args.jsonl, "w") as out:
            out.writelines(json.dumps(r) + "\n" for r in rows)
    print(summarise(rows, args.gap * 1000) if rows else "no Kestrel calls found")


if __name__ == "__main__":
    main()
