"""Interactive first run. No phone input or persistent service."""

import asyncio
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib

from .doctor import run_doctor
from .pairing import pair_device
from .state import read_device_record

CLIENTS = ("codex", "claude", "cursor", "manual")


def yes(prompt):
    return input(prompt + " [y/N] ").strip().lower() in ("y", "yes")


def server_command(approvals):
    binary = Path(sys.argv[0]).absolute() if Path(sys.argv[0]).name == "kestrel" else Path(sys.executable).with_name("kestrel")
    cmd = [str(binary)] if binary.is_file() else [sys.executable, "-m", "kestrel"]
    return [*cmd, "mcp", "--approvals", approvals]


def configure(client, cmd, dry_run=False):
    entry = {"command": cmd[0], "args": cmd[1:]}
    snippet = json.dumps({"mcpServers": {"kestrel": entry}}, indent=2)
    if client == "manual":
        print("Merge this entry into your MCP configuration:\n" + snippet)
        return False
    if client == "cursor":
        path = Path.home() / ".cursor" / "mcp.json"
        print(f"Cursor · {path}\n{snippet}")
        if dry_run or not yes("Add Kestrel to Cursor for this user?"):
            return False
        if path.is_symlink():
            raise ValueError("Cursor settings are symlinked. Use manual setup.")
        original = path.read_bytes() if path.exists() else None
        data = json.loads(original) if original is not None else {}
        if not isinstance(data, dict) or not isinstance(data.setdefault("mcpServers", {}), dict):
            raise ValueError("Expected an mcpServers object. Use manual setup.")
        servers = data["mcpServers"]
        if "kestrel" in servers:
            if servers["kestrel"] == entry:
                print("Cursor already has this configuration.")
                return True
            raise ValueError("Cursor already has a different kestrel entry. Review it manually.")
        servers["kestrel"] = entry
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as tmp:
            json.dump(data, tmp, indent=2)
            tmp.write("\n")
        try:
            if (path.read_bytes() if path.exists() else None) != original:
                raise ValueError("Cursor settings changed. Run setup again.")
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
        return True

    args = [client, "mcp", "add"]
    if client == "claude":
        args += ["--scope", "user", "--transport", "stdio"]
    args += ["kestrel", "--", *cmd]
    print(shlex.join(args))
    if dry_run or not yes(f"Register this server in your {client} user settings?"):
        return False
    if not shutil.which(client):
        raise ValueError(f"Cannot find {client} on PATH. Install its CLI or use manual setup.")
    if client == "codex":
        path = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"
        if path.exists():
            existing = tomllib.loads(path.read_text()).get("mcp_servers", {})
            if "kestrel" in existing:
                if existing["kestrel"] == entry:
                    print("Codex already has this configuration.")
                    return True
                raise ValueError("Codex already has a kestrel entry. Review it with codex mcp get kestrel.")
    subprocess.run(args, check=True)
    return True


def check_host(offline):
    report = asyncio.run(run_doctor(offline=offline, transport="usb"))
    for check in report["checks"]:
        if check["status"] in ("warn", "fail"):
            print(check["summary"])
            if check.get("remediation"):
                print(check["remediation"])
    if not offline and any(c["status"] != "pass" for c in report["checks"]
                           if c["name"] in {"usb_device", "coredevice_tunnel"}):
        print("Reconnect your trusted iPhone by USB and run kestrel setup again.")
        return False
    return report["ok"]


def observe_once():
    from .mcp_server import MCPServer, confirm_on_mac
    server = MCPServer(confirm=confirm_on_mac)
    server.interrupts.create_marker("setup")
    try:
        result = server.handle_call({"arguments": {"op": "observe", "close": True}, "_batch_id": "setup"})
        if result["isError"] or not any(item["type"] == "image" and item.get("data") for item in result["content"]):
            raise ValueError("No screen image received. Check kestrel doctor --transport usb and retry.")
    finally:
        server.interrupts.finish_marker("setup")
        server.worker.shutdown()


def setup(args):
    print("Kestrel  /  iPhone setup")
    try:
        if not args.dry_run:
            print("1. Checking this Mac, capture tools and Apple Vision…")
            if not check_host(True):
                return 1
            print("2. Connect one unlocked iPhone by USB. Enable Developer Mode under Settings > Privacy & Security.")
            print("Accept Trust on both devices. Keep the phone upright and open Clock.")
            saved = read_device_record()
            if not saved:
                if not yes("Pair the connected phone with this Mac?"):
                    return 1
                result = asyncio.run(pair_device())
                if not result.ok:
                    print(result.remediation or result.error)
                    return 1
            else:
                print("Using your paired iPhone. To replace it, run kestrel pair separately.")
            if not check_host(False):
                return 1
            if not yes("3. Check one screen image locally? It stays in memory and is discarded."):
                return 1
            observe_once()
            print("Screen received. Local check complete.")
        else:
            print("Preview only. Skipping pairing, screen capture and configuration writes.")
        print("Client access includes screenshots and text. Your client may forward them to its provider.")
        client = args.client or input("Client (codex / claude / cursor / manual) [manual] ").strip().lower() or "manual"
        if client not in CLIENTS:
            raise ValueError("Unknown client. Choose codex, claude, cursor or manual.")
        print("Mac dialogs are the default. Client forms can be answered by hooks or automation.")
        mode = args.approvals or ("client" if yes("Trust this client to collect one-time decisions when supported?") else "mac")
        saved = configure(client, server_command(mode), args.dry_run)
        if saved:
            print("Registered Kestrel. Restart your client and check for the kestrel tool.")
        elif not args.dry_run:
            print("No client settings changed.")
        print('After connecting, try “Observe my iPhone, describe Clock and close the session.”')
        return 0
    except (KeyboardInterrupt, EOFError):
        print("\nSetup stopped. Run kestrel setup to resume.")
        return 1
    except (OSError, ValueError, subprocess.CalledProcessError, RuntimeError) as exc:
        print(f"Setup stopped: {exc}", file=sys.stderr)
        return 1
