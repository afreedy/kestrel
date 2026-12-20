"""Exercise the installed MCP command offline, declining before any device work."""

import json
import os
import select
import subprocess
import sys
import tempfile


def main():
    with tempfile.TemporaryDirectory() as tmp, subprocess.Popen(
        [sys.executable, "-m", "kestrel", "mcp", "--approvals", "client"],
        cwd=tmp, env=dict(os.environ, HOME=tmp, KESTREL_STATE_DIR=tmp, KESTREL_DATA_DIR=tmp, KESTREL_SPARE="0"),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    ) as process:
        def send(**message):
            print(json.dumps({"jsonrpc": "2.0", **message}), file=process.stdin, flush=True)

        def read():
            if not select.select([process.stdout], [], [], 10)[0]:
                process.kill()
                raise TimeoutError("Kestrel did not reply")
            return json.loads(process.stdout.readline())

        send(id=1, method="initialize", params={"protocolVersion": "2025-11-25",
             "clientInfo": {"name": "offline-check", "version": "1"},
             "capabilities": {"elicitation": {"form": {}}}})
        assert read()["result"]["serverInfo"]["name"] == "kestrel"
        send(method="notifications/initialized")
        send(id=2, method="tools/list")
        assert [tool["name"] for tool in read()["result"]["tools"]] == ["kestrel"]
        send(id=3, method="tools/call", params={"name": "kestrel", "arguments": {
            "op": "type", "label": "City", "text": "Oslo"}})
        request = read()
        assert request["method"] == "elicitation/create"
        assert "Oslo" in request["params"]["message"]
        send(id=request["id"], result={"action": "decline"})
        reply = read()
        assert reply["id"] == 3
        receipt = json.loads(reply["result"]["content"][0]["text"])
        assert receipt["error"] == "approval_denied" and receipt["executed"] is False
        process.stdin.close()
        assert process.wait(timeout=10) == 0
        print("MCP discovery and clipboard denial passed.")


if __name__ == "__main__":
    main()
