"""Agent-friendly setup and auto-linking for the optional Kestrel iOS companion app and runner.

Ordinary Mac MCP control over USB or Wi-Fi does NOT require installing this iOS app.
When a user asks an agent setting up Kestrel MCP to also install and link the optional iOS app,
this module provides deterministic preflight checks, signing/build/install orchestration,
local pairing credential generation, and deep-link auto-onboarding (`kestrel://link?...`).
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import tempfile
from typing import Any

from .harness_bridge import build_pairing_uri
from .state import state_root

IOS_PAIRING_FILE = "ios_pairing.json"


def _repo_ios_dir(ios_dir: Path | None = None) -> Path | None:
    if ios_dir is not None:
        return ios_dir if (ios_dir / "project.yml").is_file() else None
    here = Path(__file__).resolve()
    for parent in [here.parent.parent.parent, Path.cwd()]:
        cand = parent / "ios"
        if (cand / "project.yml").is_file():
            return cand
    return None


def _count_signing_identities() -> int:
    if not shutil.which("security"):
        return 0
    try:
        proc = subprocess.run(
            ["security", "find-identity", "-v", "-p", "codesigning"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        for line in proc.stdout.splitlines():
            if "valid identities found" in line:
                tok = line.strip().split()[0]
                if tok.isdigit():
                    return int(tok)
    except Exception:
        pass
    return 0


def _detect_local_team_id() -> str | None:
    """Resolve an Apple Development Team ID (certificate OU field) locally at runtime."""
    env_team = os.environ.get("KESTREL_DEVELOPMENT_TEAM", "").strip()
    if env_team:
        return env_team
    if shutil.which("security") and shutil.which("openssl"):
        try:
            pem = subprocess.run(
                ["security", "find-certificate", "-c", "Apple Development", "-p"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if pem.returncode == 0 and "BEGIN CERTIFICATE" in pem.stdout:
                subj = subprocess.run(
                    ["openssl", "x509", "-noout", "-subject"],
                    input=pem.stdout,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                m = re.search(r"\bOU\s*=\s*([A-Z0-9]{10})\b", subj.stdout)
                if m:
                    return m.group(1)
        except Exception:
            pass
    return None


def derive_bundle_prefix(team_id: str) -> str:
    clean = re.sub(r"[^a-z0-9]", "", team_id.lower())
    if len(clean) >= 6:
        return f"dev.kestrel.{clean[:12]}"
    digest = hashlib.sha256(f"kestrel-ios-{team_id}".encode("utf-8")).hexdigest()[:10]
    return f"dev.kestrel.{digest}"


def _list_available_coredevices() -> list[dict[str, str]]:
    if not shutil.which("xcrun"):
        return []
    try:
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
            tmp_path = Path(tf.name)
        try:
            subprocess.run(
                ["xcrun", "devicectl", "list", "devices", "--json-output", str(tmp_path)],
                capture_output=True,
                text=True,
                timeout=12,
                check=False,
            )
            if not tmp_path.is_file() or tmp_path.stat().st_size == 0:
                return []
            data = json.loads(tmp_path.read_text(encoding="utf-8"))
        finally:
            tmp_path.unlink(missing_ok=True)
    except Exception:
        return []

    out: list[dict[str, str]] = []
    for dev in data.get("result", {}).get("devices", []):
        props = dev.get("hardwareProperties") or {}
        conn = dev.get("connectionProperties") or {}
        if props.get("platform") != "iOS":
            continue
        state = str(conn.get("tunnelState") or conn.get("pairingState") or "")
        ident = str(dev.get("identifier") or "")
        if ident:
            out.append(
                {
                    "identifier": ident,
                    "model": str(props.get("marketingName") or props.get("productType") or "iPhone"),
                    "state": state,
                }
            )
    return out


def ensure_local_ios_pairing(*, rotate: bool = False) -> dict[str, Any]:
    """Create or load local runner pairing credentials in `~/.kestrel/ios_pairing.json` (0600)."""
    root = state_root()
    root.mkdir(parents=True, exist_ok=True)
    path = root / IOS_PAIRING_FILE
    if path.is_file() and not rotate:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("runner_token_id") and data.get("runner_secret"):
                return data
        except Exception:
            pass
    record = {
        "runner_host": "127.0.0.1",
        "runner_port": 8200,
        "runner_token_id": "rtok_" + secrets.token_hex(6),
        "runner_secret": secrets.token_hex(32),
    }
    path.write_text(json.dumps(record, indent=2), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return record


def diagnose_ios_setup(*, ios_dir: Path | None = None) -> dict[str, Any]:
    """Return a privacy-safe readiness check for an agent setting up the optional iOS app."""
    resolved_ios = _repo_ios_dir(ios_dir)
    xcodebuild = shutil.which("xcodebuild") is not None
    xcodegen = shutil.which("xcodegen") is not None
    devicectl = shutil.which("xcrun") is not None
    signing_count = _count_signing_identities()
    devices = _list_available_coredevices()

    missing: list[str] = []
    if resolved_ios is None:
        missing.append("ios/project.yml not found in current checkout")
    if not xcodebuild:
        missing.append("Install Xcode.app from the App Store and run xcode-select")
    if not xcodegen:
        missing.append("Install xcodegen (brew install xcodegen)")
    if signing_count < 1:
        missing.append("Sign into an Apple ID in Xcode > Settings > Accounts to create an Apple Development certificate")
    if not devices:
        missing.append("Connect an unlocked iPhone via USB (or paired Wi-Fi) with Developer Mode enabled")

    ready = not missing
    return {
        "optional": True,
        "required_for_mac_mcp": False,
        "ready_to_install": ready,
        "checks": {
            "ios_project_present": resolved_ios is not None,
            "xcodebuild_available": xcodebuild,
            "xcodegen_available": xcodegen,
            "devicectl_available": devicectl,
            "valid_codesigning_identities": signing_count,
            "connected_ios_devices": len(devices),
        },
        "missing": missing,
        "next_steps": [
            "Run `kestrel ios-setup --install --harness-url <url> --harness-kind <kind>` to build, sign, install, and auto-link the iOS app.",
            "Or start `kestrel harness-bridge` so the iPhone app discovers your harness over Bonjour or a one-tap kestrel://link URI.",
            "On first install with a personal Apple Development team, the owner must tap Settings > General > VPN & Device Management > Trust once on the iPhone.",
        ],
    }


def build_and_install_ios_app(
    *,
    ios_dir: Path | None = None,
    team_id: str | None = None,
    bundle_prefix: str | None = None,
    harness_name: str | None = None,
    harness_kind: str = "kestrel_bridge",
    harness_url: str | None = None,
    harness_token: str | None = None,
    harness_model: str | None = None,
    harness_reasoning: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Build, sign, install KestrelPhoneApp onto the connected iPhone, and optionally auto-link a harness."""
    diag = diagnose_ios_setup(ios_dir=ios_dir)
    resolved_ios = _repo_ios_dir(ios_dir)
    resolved_team = team_id or _detect_local_team_id()
    resolved_prefix = bundle_prefix or (derive_bundle_prefix(resolved_team) if resolved_team else "com.example.kestrel")
    phone_bundle_id = f"{resolved_prefix}.phone"
    pairing = ensure_local_ios_pairing()

    pairing_uri: str | None = None
    if harness_url:
        pairing_uri = build_pairing_uri(
            name=harness_name or "Kestrel Harness",
            url=harness_url,
            kind=harness_kind,
            token=harness_token,
            model=harness_model,
            reasoning_effort=harness_reasoning,
        )

    if dry_run:
        return {
            "ok": diag["ready_to_install"],
            "dry_run": True,
            "bundle_id": phone_bundle_id,
            "pairing_uri_generated": pairing_uri is not None,
            "runner_token_id": pairing["runner_token_id"],
            "diagnostics": diag,
        }

    if not diag["ready_to_install"] or resolved_ios is None or not resolved_team:
        return {
            "ok": False,
            "status": "prerequisites_missing",
            "diagnostics": diag,
        }

    devices = _list_available_coredevices()
    if not devices:
        return {"ok": False, "status": "no_device", "diagnostics": diag}
    device_id = devices[0]["identifier"]

    # 1. Generate Xcode project via xcodegen
    gen = subprocess.run(["xcodegen", "generate"], cwd=resolved_ios, capture_output=True, text=True, check=False)
    if gen.returncode != 0:
        return {"ok": False, "status": "xcodegen_failed", "error": gen.stderr.strip()[-400:]}

    # 2. Build & sign KestrelPhoneApp (+ embedded KestrelWidgets)
    derived = Path(tempfile.gettempdir()) / "kestrel-ios-build"
    build_cmd = [
        "xcodebuild",
        "-project",
        str(resolved_ios / "KestrelIOS.xcodeproj"),
        "-scheme",
        "KestrelPhoneApp",
        "-destination",
        "generic/platform=iOS",
        "-derivedDataPath",
        str(derived),
        "-allowProvisioningUpdates",
        f"DEVELOPMENT_TEAM={resolved_team}",
        f"KESTREL_BUNDLE_PREFIX={resolved_prefix}",
        "build",
    ]
    built = subprocess.run(build_cmd, cwd=resolved_ios, capture_output=True, text=True, check=False)
    if built.returncode != 0:
        combined = (built.stdout or "") + "\n" + (built.stderr or "")
        err_lines = [ln.strip() for ln in combined.splitlines() if ": error:" in ln or "error:" in ln]
        summary = "\n".join(err_lines[:6]) if err_lines else combined.strip()[-600:]
        return {"ok": False, "status": "build_failed", "error": summary}

    app_path = derived / "Build" / "Products" / "Debug-iphoneos" / "KestrelPhoneApp.app"
    if not app_path.is_dir():
        return {"ok": False, "status": "app_artifact_missing"}

    # 3. Install onto the iPhone
    inst = subprocess.run(
        ["xcrun", "devicectl", "device", "install", "app", "--device", device_id, str(app_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if inst.returncode != 0:
        return {"ok": False, "status": "install_failed", "error": (inst.stderr or inst.stdout).strip()[-400:]}

    # 4. Launch app (and pass pairing deep link if provided)
    launch_cmd = ["xcrun", "devicectl", "device", "process", "launch", "--device", device_id, phone_bundle_id]
    if pairing_uri:
        launch_cmd = [
            "xcrun",
            "devicectl",
            "device",
            "process",
            "launch",
            "--device",
            device_id,
            "--payload-url",
            pairing_uri,
            phone_bundle_id,
        ]
    launched = subprocess.run(launch_cmd, capture_output=True, text=True, check=False)
    launch_out = (launched.stderr or launched.stdout or "").strip()

    if launched.returncode != 0 and ("Untrusted" in launch_out or "Security" in launch_out or "10002" in launch_out):
        return {
            "ok": True,
            "installed": True,
            "launched": False,
            "status": "untrusted_developer_handoff",
            "owner_action_required": True,
            "bundle_id": phone_bundle_id,
            "next": (
                "Kestrel is installed on your iPhone. Open Settings > General > VPN & Device Management "
                "on the iPhone and tap Trust once, then open Kestrel."
            ),
            "pairing_uri_generated": pairing_uri is not None,
        }

    return {
        "ok": True,
        "installed": True,
        "launched": launched.returncode == 0,
        "status": "installed_and_launched" if launched.returncode == 0 else "installed_launch_deferred",
        "bundle_id": phone_bundle_id,
        "pairing_uri_generated": pairing_uri is not None,
        "runner_token_id": pairing["runner_token_id"],
    }
