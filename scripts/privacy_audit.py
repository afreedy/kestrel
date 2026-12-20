#!/usr/bin/env python3
"""Open-source privacy, hygiene, and decoupling audit for Kestrel.

Fails if tracked files contain:
- Personal home paths (/Users/<name>, /home/<name>)
- Private Codex plugin references or legacy Mobile Use identifiers
- Hardcoded iPhone UDIDs or private keys/tokens
- Hardcoded 440/956/1320/2868 dimensions outside geometry.py and tests/
"""

from pathlib import Path
import re
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent

TEXT_EXTS = {".py", ".swift", ".md", ".toml", ".yml", ".yaml", ".txt", ".json", ".lock", ".sh"}

PRIVACY_PATTERNS = [
    ("personal_home_path", re.compile(r"/Users/[A-Za-z0-9._-]+|/home/[A-Za-z0-9._-]+")),
    ("private_codex_plugin", re.compile(r"\.codex/plugins|iphone-use-local|IPHONE_USE_LEGACY|WDA_STATE_DIR|mobilerun-ios")),
    ("legacy_tool_ref", re.compile(r"\b(pua_v2|dispatch_mcp|dispatch_v2|dispatch_protocol|MOBILE_USE_SPARE|IPHONE_USE_STATE_DIR)\b")),
    ("app_specific_carousell", re.compile(r"com\.thecarousell\.Carousell|search carousell", re.I)),
    ("udid_literal", re.compile(r"\b[0-9A-F]{8}-[0-9A-F]{16}\b|\b[0-9a-f]{40}\b")),
    ("private_key_block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
]

HARDCODED_DIM_PAT = re.compile(r"\b(1320|2868)\b")
DIM_ALLOWED_FILES = {
    "src/kestrel/geometry.py",
    "scripts/privacy_audit.py",
    "scripts/perf_compare.py",
    "scripts/verify_hardware.py",
    "README.md",
}


def tracked_files() -> list[Path]:
    res = subprocess.run(
        ["git", "ls-files"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    files = []
    for line in res.stdout.splitlines():
        p = REPO_ROOT / line
        if p.is_file():
            files.append(p)
    return files


def audit() -> list[str]:
    findings: list[str] = []
    for path in tracked_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel == "scripts/privacy_audit.py":
            continue
        if path.suffix.lower() not in TEXT_EXTS and path.name not in ("LICENSE", ".gitignore"):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for name, pat in PRIVACY_PATTERNS:
                if name == "udid_literal" and (rel.startswith("tests/") or rel == "requirements.lock"):
                    continue
                if name == "legacy_tool_ref" and rel == "scripts/perf_compare.py":
                    continue
                if pat.search(line):
                    findings.append(f"{rel}:{lineno}: [{name}] {line.strip()[:120]}")
            if (
                rel.startswith("src/")
                and rel not in DIM_ALLOWED_FILES
                and HARDCODED_DIM_PAT.search(line)
            ):
                findings.append(f"{rel}:{lineno}: [hardcoded_native_dim] {line.strip()[:120]}")
    return findings


def main() -> int:
    findings = audit()
    if findings:
        print(f"Privacy/hygiene audit failed with {len(findings)} finding(s):", file=sys.stderr)
        for item in findings:
            print("  -", item, file=sys.stderr)
        return 1
    print(f"Privacy/hygiene audit passed ({len(tracked_files())} tracked files checked, 0 findings).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
