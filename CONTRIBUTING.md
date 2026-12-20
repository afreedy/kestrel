# Contributing to Kestrel

Run `./install.sh --dry-run --client manual --approvals mac` to install without pairing or writing client settings. You can run the offline checks without pairing an iPhone.

```bash
source .venv/bin/activate
python -m pip install --no-deps -e .
python -B -m unittest discover -s tests
kestrel doctor --offline --json
python scripts/privacy_audit.py
```

For bug reports, include your macOS and iOS versions, MCP client, transport, Kestrel version and the smallest set of steps that reproduces the problem. Remove device identifiers, screenshots of private apps and message content. Follow the [security policy](SECURITY.md) for sensitive reports.

For pull requests, describe what changed and how you verified it. Separate offline tests from physical device checks. Use harmless actions such as navigating Clock when testing approvals. See the [release checklist](docs/MCP-RELEASE.md) for device coverage.
