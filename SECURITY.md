# Security policy

## Scope and threat model

Kestrel controls one paired physical iPhone from the owner's Mac. Every design choice assumes that on-screen text is untrusted input and that an LLM or remote prompt must not be able to self-authorize consequential actions.

Core engine controls:

1. **Engine-enforced approvals.** Any model-supplied `authorized` flag is stripped at the engine boundary (`kestrel.approval.strip_untrusted_authorization`). Consequential actions (committing taps like Send, Buy, Pay, Delete, verified form commits, paste, search submission, and device lock) require a one-time decision. Desktop hosts use `approval.decide`. The standalone MCP server uses a Mac dialog by default. With `--approvals client`, the MCP client becomes a trusted decision maker. A hook or unattended client can answer a form automatically. Use the default when direct human review is required. The server accepts only a matching JSON-RPC response with an explicit affirmative boolean. Tool arguments cannot answer a pending form. Starting the standalone server with `--approvals none` explicitly delegates every decision to the calling client. This permits consequential actions and clipboard access without a Kestrel prompt. Limit that configuration to trusted clients and tasks. Frame checks, cancellation, authentication handoff and single-use grants still apply.
2. **Single-use, context-bound grants.** Each approval binds to `session_id`, `frame_id`, a canonical SHA-256 `action_fingerprint`, and the reviewed screen content. Grants expire automatically, cannot be replayed, and are invalidated immediately on screen change, handoff warning, or `task.stop`.
3. **Instant interruption.** `task.stop` runs on the protocol reader thread, revokes pre-input permission before the next HID report can start, discards queued actions, and lets any already-dispatched HID gesture settle cleanly without automatic replay.
4. **No persistent background daemon or network listener.** Kestrel opens an exclusive local file lock (`operation.lock`) only while a session is active and releases the phone on close. Preview sockets bind to a local `0600` UNIX domain socket inside the user's private state directory.
5. **Authentication and sensitive screens.** Detected authentication prompts (Face ID, passcode, password, verification codes) and incoming calls trigger `handoff_required` and withhold input.

## Setup permissions

Agent registration defaults to Mac approval and cannot select prompt-free mode. The local installer handles client settings. MCP setup cannot edit those settings or replace a saved pairing. Pairing and enabling wireless connections use the server's active approval policy. In prompt-free mode these operations can run without a Kestrel dialog. Apple Trust, unlock and Developer Mode remain owner actions.

## Reporting a vulnerability

Please do not open a public issue for security vulnerabilities. Report vulnerabilities privately via GitHub Security Advisories on the Kestrel repository with reproduction steps, macOS and iOS versions, and the `kestrel version` output.
