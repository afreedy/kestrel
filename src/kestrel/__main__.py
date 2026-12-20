"""Allow running Kestrel via `python -m kestrel`."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
