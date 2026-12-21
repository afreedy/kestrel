# Working on Kestrel

For installation or first pairing, follow [INSTALL.md](INSTALL.md). Use the agent installer for the current client and continue through `op=setup`.

For authorized iPhone tasks, follow [the Kestrel skill](skills/kestrel/SKILL.md). Keep default Mirror capture and batch all predictable navigation and typing up to the first decision or review. Use `capture:"still"` for camera, microphone and call tasks, because Mirror blocks those sensors. See [capture modes](docs/CAPTURE.md), which also covers how to investigate similar capture issues. Repository work and offline tests do not require phone access.

The MCP server sends its own instructions. Keep common advice in [guidance.py](src/kestrel/guidance.py), approval routing and examples in [mcp_server.py](src/kestrel/mcp_server.py), and Finder setup wording in [doctor.py](src/kestrel/doctor.py). Keep detailed examples in `op=help` so routine calls stay short. Check examples against the live input schema and validator.

Follow [CONTRIBUTING.md](CONTRIBUTING.md) for installation and offline tests. Run `python scripts/check_client_approval.py` after MCP changes. Distinguish simulated checks from physical phone results. Use harmless navigation for device checks and keep screenshots, messages and device identifiers out of commits.
