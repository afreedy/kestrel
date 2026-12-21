# Connect Kestrel

Start with [agent setup](../INSTALL.md). To run the wizard yourself, run `./install.sh` from the checkout on your Mac. To repeat setup later, use `.venv/bin/kestrel setup`. The phone check asks before observing a single screen. Choose a screen without personal information.

| Client | How setup registers Kestrel | Removal |
| --- | --- | --- |
| [Codex](https://developers.openai.com/codex/mcp/) | User configuration through `codex mcp add` | `codex mcp remove kestrel` |
| [Claude Code](https://code.claude.com/docs/en/mcp) | User scope through `claude mcp add` | `claude mcp remove --scope user kestrel` |
| [Cursor](https://cursor.com/docs/context/mcp) | Adds one server to `~/.cursor/mcp.json` | Remove only the `kestrel` key under `mcpServers` |
| Other local stdio clients | Manual JSON, printed without editing files | Remove the entry you added |

Use a local client that can launch a process on the paired Mac. Restart it after changes. Check for the `kestrel` tool and ask it to describe Clock, then close the session. A local image check verifies capture. The first request in your client verifies the integration.

## Approval modes

Choose a mode during setup. For an existing installation, update the server arguments in your client settings and restart the server. The default is `["mcp", "--approvals", "mac"]`.

| Mode | Who decides |
| --- | --- |
| `mac` | You review the Mac dialog. |
| `client` | Your MCP client handles a form, with Mac fallback if forms are unavailable. |
| `none` | Kestrel grants each action automatically, including messages, purchases, deletions and clipboard access. |

### Full access

Run `kestrel mcp --full-access` or set the server arguments to `["mcp", "--full-access"]` for a trusted client. To save this choice during registration, use `kestrel setup --full-access`. Setup writes the equivalent `--approvals none`. Check that `op=help` reports `approval_route` as `none`.

Kestrel will skip every approval dialog, even for clipboard access, sends, purchases and deletions. This applies to **every task and session** using that configuration. Restore `mac` and restart to turn prompts back on. The client may still require its own confirmations. Full access in the client never changes Kestrel’s startup mode.

Call `kestrel` with `{"op":"help"}` on the same connection to check `approvals` (configured mode), `approval_route` (actual handler) and `last_form_result`. An unchecked box, malformed answer, client error, decline, cancellation or timeout blocks the action. No form content is stored in this diagnostic.

## Who can approve?

The server defaults to `kestrel mcp --approvals mac`. The Mac dialog shows the request and any supplied target or draft. Check the actual phone before deciding. A label supplied by an agent can be inaccurate. The dialog defaults to denial.

To let a trusted client collect decisions, choose client forms in setup or change the server arguments to `["mcp", "--approvals", "client"]`. [Claude Code hooks](https://code.claude.com/docs/en/hooks#elicitation) can answer automatically. Review any hooks before opting in. Never enable automated approval for untrusted tasks.

Kestrel checks for [MCP form elicitation](https://modelcontextprotocol.io/specification/2025-11-25/client/elicitation) during initialization. Client names and versions alone cannot establish support. Clients offering only URL prompts or no elicitation use the Mac dialog. Once a form is sent, a decline, cancellation, timeout or invalid response ends the request. Kestrel never repeats the question through a second channel.

The form starts unchecked. To accept, select **Approve once** and submit. The client controls the layout and may also prompt for permission to invoke the tool. If your client cannot render forms reliably, use Mac approval and restart it.

## Wireless setup

Follow the [Finder steps](../README.md#enable-wi-fi-in-finder) while the cable is connected. Setup checks that a new capture actually used Wi-Fi. If USB is still attached, disconnect it and retry. A failed wireless check leaves USB available.

## Recovery

- If USB checks fail, unlock the phone, confirm Trust on both devices and check Developer Mode. Disconnect extra phones. Run `.venv/bin/kestrel doctor --transport usb` for details.
- If you switched phones, run `.venv/bin/kestrel pair` explicitly. Setup reuses the saved pairing.
- If registration conflicts with an existing entry, review it before replacing it. For Cursor settings with comments, use manual mode and merge the entry yourself.
- To inspect a configuration without pairing or saving changes, run `.venv/bin/kestrel setup --dry-run --client manual --approvals mac`.
- To remove Kestrel, close active sessions and remove the client entry first. See [local state cleanup](../PRIVACY.md) before removing the checkout.
