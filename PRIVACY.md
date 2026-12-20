# Privacy and local data

Kestrel runs locally on your Mac with zero telemetry, analytics, or cloud upload in the engine.

The MCP client receives screenshots and recognized text. Its provider may process or retain them remotely. Only connect clients you trust.

## What the engine stores and processes

- **Live video and screenshots.** Captured frames stay in memory and are never written to disk by the engine. Preview streams stay local over stdio or a `0600` UNIX domain socket.
- **Vision OCR.** Text recognition runs in-process through Apple's on-device Vision framework.
- **Paired device metadata.** Stored in `~/.local/share/kestrel/device.json` (or `$KESTREL_STATE_DIR`) with `0600` file permissions inside a `0700` directory. Contains UDID, display geometry, device name, and iOS version. Raw iOS pairing certificates remain managed by macOS and `pymobiledevice3`.
- **Cached installed app list.** Stored in `~/.local/share/kestrel/apps-cache.json` (`0600`) to avoid repeated device listings.
- **Navigation recipes and verification hints.** Stored in `~/Library/Application Support/Kestrel/` (or `$KESTREL_DATA_DIR`) as local SQLite databases (`recipes.sqlite3`, `verification.sqlite3`). Neither stores screenshots, passwords, or consequential actions.

## Clipboard use

For ordinary text, the Mac asks once per request before using the iPhone
clipboard. Review the proposed values before approving. Kestrel temporarily
reads the previous clipboard and tries to restore it after each paste if it
still contains the pasted text. Sync or interruption can leave text on the
clipboard. Use `clipboard: false` for keyboard-only ASCII input. Keep passwords,
verification codes and other secrets out of requests.

## Clearing data and uninstalling

Remove paired device state and cached app names:

```bash
kestrel pair --unpair
```

Remove all Kestrel state and local caches:

```bash
rm -rf ~/.local/share/kestrel "~/Library/Application Support/Kestrel"
```

## Notes for AI integrations

When Kestrel is connected to an external AI model (through the future desktop app or MCP), only the observations and action results you explicitly pass to that provider leave your Mac. Continuous preview video never needs to be sent to a remote model.
