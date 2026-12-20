#!/usr/bin/env python3
"""Build a standalone, relocatable Kestrel runtime bundle for macOS.

Outputs under dist/runtime/ (or --output):
- bin/phone-stream: precompiled AVFoundation capture helper (no runtime swiftc)
- venv/: isolated Python environment installed from pinned requirements.lock
- manifest.json: SHA-256 checksums and build metadata
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import time

REPO_ROOT = Path(__file__).resolve().parent.parent


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def compile_phone_stream(output_bin: Path) -> Path:
    source = REPO_ROOT / "src" / "kestrel" / "native" / "PhoneStream.swift"
    if not source.is_file():
        raise FileNotFoundError(f"Missing Swift capture source: {source}")
    output_bin.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["swiftc", "-O", str(source), "-o", str(output_bin)]
    subprocess.run(cmd, check=True)
    os.chmod(output_bin, 0o755)
    return output_bin


def stage_venv(venv_dir: Path, *, offline_wheelhouse: Path | None = None) -> Path:
    uv = shutil.which("uv")
    lockfile = REPO_ROOT / "requirements.lock"
    if not lockfile.is_file():
        raise FileNotFoundError(f"Missing pinned lockfile: {lockfile}")

    if venv_dir.exists():
        shutil.rmtree(venv_dir)

    if uv:
        subprocess.run([uv, "venv", "--python", sys.executable, str(venv_dir)], check=True)
        install_cmd = [uv, "pip", "install", "--python", str(venv_dir / "bin" / "python")]
        if offline_wheelhouse:
            install_cmd.extend(["--no-index", "--find-links", str(offline_wheelhouse)])
        install_cmd.extend(["-r", str(lockfile), "--no-deps", str(REPO_ROOT)])
        subprocess.run(install_cmd, check=True)
    else:
        subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], check=True)
        pip_cmd = [str(venv_dir / "bin" / "python"), "-m", "pip", "install"]
        if offline_wheelhouse:
            pip_cmd.extend(["--no-index", "--find-links", str(offline_wheelhouse)])
        pip_cmd.extend(["-r", str(lockfile), "--no-deps", str(REPO_ROOT)])
        subprocess.run(pip_cmd, check=True)
    # Workers run with -B. Populate their import cache once during installation.
    py = venv_dir / "bin" / "python"
    subprocess.run([str(py), "-m", "compileall", "-q", "-j", "4", str(venv_dir / "lib")], check=True)
    return venv_dir


def smoke_check(runtime_dir: Path, *, skip_venv: bool) -> dict:
    phone_bin = runtime_dir / "bin" / "phone-stream"
    if not phone_bin.is_file() or not os.access(phone_bin, os.X_OK):
        raise RuntimeError(f"Precompiled phone-stream binary missing or not executable: {phone_bin}")
    if skip_venv:
        return {"phone_stream_ok": True, "venv_checked": False}

    py = runtime_dir / "venv" / "bin" / "python"
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(runtime_dir / ".smoke-home"),
        "KESTREL_STATE_DIR": str(runtime_dir / ".smoke-home" / "state"),
        "KESTREL_PHONE_STREAM_BIN": str(phone_bin),
    }
    Path(env["HOME"]).mkdir(parents=True, exist_ok=True)
    try:
        ver = subprocess.run(
            [str(py), "-m", "kestrel", "version", "--json"],
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        doc = subprocess.run(
            [str(py), "-m", "kestrel", "doctor", "--offline", "--json"],
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        return {
            "phone_stream_ok": True,
            "venv_checked": True,
            "version": json.loads(ver.stdout),
            "doctor_ok": json.loads(doc.stdout)["ok"],
        }
    finally:
        shutil.rmtree(env["HOME"], ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build standalone Kestrel runtime artifacts.")
    parser.add_argument("--output", type=Path, default=REPO_ROOT / "dist" / "runtime")
    parser.add_argument("--native-only", action="store_true", help="Compile phone-stream binary and manifest only.")
    parser.add_argument("--wheelhouse", type=Path, default=None, help="Optional local wheel directory for offline staging.")
    args = parser.parse_args(argv)

    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=True)

    phone_bin = compile_phone_stream(out / "bin" / "phone-stream")
    if not args.native_only:
        stage_venv(out / "venv", offline_wheelhouse=args.wheelhouse)
    smoke = smoke_check(out, skip_venv=args.native_only)

    manifest = {
        "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "artifacts": {
            "phone_stream": {
                "path": str(phone_bin.relative_to(out)),
                "sha256": sha256_file(phone_bin),
                "size": phone_bin.stat().st_size,
            }
        },
        "smoke_check": smoke,
    }
    manifest_path = out / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
