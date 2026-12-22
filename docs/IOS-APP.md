# Optional iOS Companion App & Universal Harness Linking

Ordinary Mac control through Kestrel MCP over USB or Wi-Fi does **not** require installing an iPhone app or test runner.

When a user wants on-phone voice/text control, Dynamic Island status and Stop, or Mac-independent execution with any agent harness and model, an agent setting up Kestrel MCP can install and link the optional iOS app directly.

## 1. Check prerequisites

```bash
kestrel ios-setup --json
```

This checks `ios/project.yml`, `xcodebuild`, `xcodegen`, `xcrun devicectl`, whether at least one valid Apple Development signing identity exists (without exposing personal emails or certificate hashes), and whether an iPhone is connected.

## 2. Expose any agent harness (and all its models)

Start the universal bridge on the Mac so the iPhone app can link to any harness and choose any model it exposes:

```bash
# OpenAI-compatible proxy, router, or local server (auto-discovers /v1/models)
kestrel harness-bridge --name "My Harness" --upstream-kind openai_compatible \
  --upstream-url http://127.0.0.1:11434 --json

# Anthropic-compatible API
kestrel harness-bridge --name "Anthropic Harness" --upstream-kind anthropic_compatible \
  --upstream-url https://api.anthropic.com --upstream-key-env ANTHROPIC_API_KEY --json

# Custom local CLI or desktop harness (stdin JSON -> stdout step JSON)
kestrel harness-bridge --name "Local Agent" --upstream-kind command \
  --planner-cmd "python3 my_harness_adapter.py" --models "fast,reasoning" --json
```

The bridge:
- Exposes `GET /v1/harness/info`, `POST /v1/harness/plan`, and `POST /v1/harness/stop`.
- Advertises `_kestrel-harness._tcp` over Bonjour so the iPhone app discovers it automatically on local Wi-Fi.
- Outputs a `kestrel://link?...` pairing URI with bearer token so the iPhone app links in one tap.

## 3. Build, sign, install, and auto-link from an agent

```bash
kestrel ios-setup --install \
  --harness-name "My Harness" \
  --harness-kind kestrel_bridge \
  --harness-url "http://<mac-lan-ip>:8787" \
  --harness-token "<bridge-token>" \
  --json
```

What this does automatically:
1. Generates `ios/KestrelIOS.xcodeproj` with `xcodegen`.
2. Derives a unique per-team bundle prefix (`dev.kestrel.<hash>`) and builds `KestrelPhoneApp`, `KestrelWidgets`, and `KestrelRunnerUITests` with `xcodebuild -allowProvisioningUpdates`.
3. Installs `KestrelPhoneApp.app` onto the connected iPhone via `xcrun devicectl`.
4. Launches `KestrelPhoneApp` with `--payload-url "kestrel://link?..."` so the app saves the harness profile, stores the auth token in iOS Keychain, and fetches the harness's model list automatically.

If iOS returns `untrusted_developer_handoff` on a first personal-team install, ask the owner to tap **Settings > General > VPN & Device Management > Trust** once on the iPhone, then open Kestrel.

## 4. On-phone controls & safety

- **Hold to Talk**: press and hold the Voice button on the phone to start live transcription; release to send and start the task immediately. A quick tap toggles hands-free dictation, and the **Talk to Kestrel** App Shortcut can be bound to the iPhone Action Button.
- **Any model from your harness**: open **Harness & Setup** in the app to switch between any discovered model or enter a custom model ID.
- **Privacy and approvals**: secure text field values are redacted on the phone before any screen context leaves the device. Consequential actions (send, purchase, pay, delete, transfer, submit) always pause for affirmative approval bound to the current screen observation.
- **Always-available Stop**: tapping Stop in the app or in the Dynamic Island posts a cross-process Darwin notification that halts the orchestrator, local runner, and linked harness bridge immediately.
