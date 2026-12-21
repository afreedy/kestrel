# Kestrel engine protocol (v1.0)

`kestrel engine` speaks versioned line-delimited JSON (NDJSON) over stdin and stdout. Each line is one UTF-8 JSON object containing `protocol_version` (`"1.0"`) and `type`.

## Concurrency model

Commands are split into two lanes:

- **Immediate lane (reader thread):** `hello`, `ping`, `task.stop`, `approval.decide`, and `preview.configure`. These run without waiting for an active device action or batch.
- **Execution lane (worker thread):** `session.open`, `session.close`, `action.execute`, and `device.doctor`. One phone action runs at a time while holding the exclusive `operation.lock`.

When `task.stop` arrives on the immediate lane:

1. Input permission is revoked immediately via the shared `InterruptController`.
2. Every pending `action.execute` in the execution queue is discarded and emits an `action.receipt` with `executed: false` and `outcome: "skipped"`.
3. Every pending or unused approval is invalidated.
4. Any already-dispatched HID input settles safely without replay, and remaining batch steps are aborted.

## Client commands (stdin)

| `type` | Purpose | Key fields |
|---|---|---|
| `hello` | Handshake and capability discovery | `request_id` |
| `ping` | Liveness check | `request_id` |
| `session.open` | Open USB or Wi-Fi phone session | `capture` (`"video"` \| `"still"`), `udid` (optional), `preview` (`{enabled, max_fps, quality, transport}`) |
| `session.close` | Stop preview stream and release device | `request_id` |
| `action.execute` | Validate and execute an action or batch | `request_id`, `turn_id`, `action`, `approval_id` (optional) |
| `approval.decide` | Host-only approval decision | `approval_id`, `decision` (`"approve"` \| `"deny"`), `session_id`, `frame_id` |
| `task.stop` | Instant interruption | `reason` (optional), `turn_id` (optional) |
| `preview.configure` | Enable, disable, or tune preview stream | `enabled`, `max_fps` (`1..30`), `quality` (`30..95`), `transport` (`"ndjson"` \| `"socket"` \| `"both"`) |
| `device.doctor` | Run host and device diagnostics | `offline` (bool), `transport` (`"auto"` \| `"usb"` \| `"wifi"`) |
| `task.pause` | Pause execution lane before next queued action (Stop still overrides) | `request_id`, `reason` (optional) |
| `task.resume` | Resume paused execution lane | `request_id` |
| `voice.transcript` | Submit partial or final speech transcript for local commands, speculation, or correction | `request_id`, `text`, `is_final` (bool) |
| `stream.delta` | Feed streamed model text chunk for completed-line action parsing | `request_id`, `turn_id`, `delta`, `observation_id` (optional) |
| `stream.finish` | Finalize active action stream and drop incomplete trailing fragments | `request_id`, `turn_id` |
| `handoff.request` | Transfer control between `mac`, `phone`, `idle`, or `manual` after stopping and fresh observation | `request_id`, `target_owner`, `fresh_observation_id`, `input_reconciled`, `explicit_handback` |
| `handoff.complete` | Alias for completing a verified control transfer | `request_id`, `target_owner`, `fresh_observation_id` |

## Engine events (stdout)

| `type` | Emitted when | Key fields |
|---|---|---|
| `engine.ready` | Response to `hello` | `version`, `build`, `capabilities` |
| `pong` | Response to `ping` | `request_id` |
| `session.state` | Session lifecycle changes | `state` (`connecting` \| `ready` \| `closed`), `session_id`, `transport`, `capture`, `geometry`, `preview` |
| `observation` | Fresh recognized screen | `session_id`, `turn_id`, `step_id`, `frame_id`, `size`, `lines`, `lines_unchanged`, `warnings`, `received_ns` |
| `preview.frame` | Bounded live preview frame (`ndjson` / `both`) | `session_id`, `seq`, `ts_ms`, `width`, `height`, `dropped_since_last`, `jpeg_b64` |
| `preview.state` | Response to `preview.configure` | `enabled`, `max_fps`, `quality`, `transport`, `socket_path`, `delivered`, `dropped`, `seq` |
| `step.started` | Execution of an action begins | `request_id`, `session_id`, `turn_id`, `step_id`, `op` |
| `step.finished` | Execution of an action finishes | `request_id`, `session_id`, `turn_id`, `step_id`, `op`, `executed`, `verified`, `uncertain`, `outcome`, `error` |
| `approval.requested` | Consequential action blocked pending host decision | `approval_id`, `session_id`, `frame_id`, `action_fingerprint`, `reason`, `summary`, `target`, `content`, `status`, `expires_in_ms` |
| `approval.resolved` | Host decision recorded | `approval_id`, `status` (`approved` \| `denied`) |
| `task.stopped` | Response to `task.stop` | `generation`, `reason`, `cancelled_turns`, `discarded_queued` |
| `action.receipt` | Final outcome of `action.execute` | `request_id`, `session_id`, `turn_id`, `frame_id`, `executed`, `verified`, `uncertain`, `outcome`, `error`, `checkpoint`, `result` |
| `doctor.report` | Response to `device.doctor` | `report` |
| `task.paused` | Response to `task.pause` | `request_id`, `session_id`, `reason` |
| `task.resumed` | Response to `task.resume` | `request_id`, `session_id` |
| `voice.update` | Response to `voice.transcript` | `request_id`, `handled_locally`, `command`, `interrupted_prior_plan`, `resolved_app`, `permitted_action` |
| `stream.parsed` | Emitted for each completed line in `stream.delta` / `stream.finish` | `request_id`, `turn_id`, `status`, `reason`, `action`, `generation` |
| `handoff.state` | Control owner state after `handoff.request` / `handoff.complete` | `owner`, `mac_required`, `manual_takeover`, `last_observation_id`, `generation` |
| `error` | Malformed command or recoverable failure | `request_id`, `code`, `message`, `recoverable` |

## UNIX domain socket preview binary frame format

When `preview.transport` is `"socket"` or `"both"`, Kestrel serves a local `0600` UNIX stream socket at `preview.socket_path`. Each frame is preceded by a 28-byte big-endian header (`struct >4sIHHIQI`):

| Offset | Type | Field |
|---:|---|---|
| 0 | `4s` | Magic `b"KSTR"` |
| 4 | `uint32` | Monotonic frame sequence number (`seq`) |
| 8 | `uint16` | Logical portrait width in points |
| 10 | `uint16` | Logical portrait height in points |
| 12 | `uint32` | Frames dropped since the previous delivered preview |
| 16 | `uint64` | Host Unix timestamp in milliseconds |
| 24 | `uint32` | JPEG payload length in bytes |
| 28 | `bytes` | Raw JPEG payload |
