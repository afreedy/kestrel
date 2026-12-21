#!/bin/sh
set -eu
cd "$(dirname "$0")"
if [ "$(uname -sm)" != "Darwin arm64" ]; then
  echo "Kestrel requires Apple Silicon macOS. Use a native terminal." >&2
  exit 1
fi
if ! xcrun --find swiftc >/dev/null 2>&1; then
  echo "Install Apple's developer tools with xcode-select --install, then rerun this script." >&2
  exit 1
fi
if command -v python3.12 >/dev/null; then
  python3.12 -m venv .venv
elif command -v uv >/dev/null; then
  uv venv --python 3.12 --seed --allow-existing .venv
else
  echo "Install Python 3.12 (brew install python@3.12), then rerun this script." >&2
  exit 1
fi
.venv/bin/python -m pip install --no-input -r requirements.lock >&2
.venv/bin/python -m pip install --no-input --no-deps . >&2
echo "Installed in $PWD/.venv/bin. Run source .venv/bin/activate to use kestrel in this shell." >&2
exec .venv/bin/kestrel setup "$@"
