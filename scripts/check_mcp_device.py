"""On-demand, read-only device checks. No image or recognized text leaves memory."""
import argparse
import json
import subprocess
import sys
import time
from unittest.mock import patch

from kestrel.stream import PreviewConfig, PreviewStream, _encode_preview_jpeg
from kestrel.worker import AsyncSessionHost


def preview_check(route):
    host = AsyncSessionHost()
    preview = PreviewStream(config=PreviewConfig(enabled=True, transport="ndjson", max_fps=25))
    try:
        with patch("kestrel.stream._encode_preview_jpeg", wraps=_encode_preview_jpeg) as encode:
            preview.start()
            session = host.open_session({"capture": "video"}, preview)
            assert session["transport"] == route
            time.sleep(1.5)
            preview.stop()
            print("Preview frames", preview.delivered, "encodes", encode.call_count)
            assert preview.delivered > 0 and encode.call_count > 0
    finally:
        preview.stop()
        host.shutdown()


def cancel_check(route):
    with subprocess.Popen([sys.executable, "-B", "-m", "kestrel", "mcp"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
        def send(i, action):
            msg = dict(jsonrpc="2.0", id=i, method="tools/call",
                       params=dict(name="kestrel", arguments=action))
            print(json.dumps(msg), file=proc.stdin, flush=True)

        def read(i):
            msg = json.loads(proc.stdout.readline())
            assert msg["id"] == i
            return json.loads(msg["result"]["content"][0]["text"])

        print(json.dumps(dict(jsonrpc="2.0", id=0, method="initialize",
                              params=dict(protocolVersion="2024-11-05", capabilities={},
                                          clientInfo=dict(name="test", version="1")))), file=proc.stdin, flush=True)
        assert json.loads(proc.stdout.readline())["id"] == 0
        print(json.dumps(dict(jsonrpc="2.0", method="notifications/initialized")), file=proc.stdin, flush=True)
        send(1, dict(op="observe"))
        assert read(1).get("transport") == route
        send(2, dict(op="batch", steps=[dict(op="observe", stable_ms=2000)] * 3))
        time.sleep(.3)
        start = time.monotonic()
        print(json.dumps(dict(jsonrpc="2.0", method="notifications/cancelled",
                              params=dict(requestId=2))), file=proc.stdin, flush=True)
        result = read(2)
        print("Cancel", result.get("error"), "receipt ms", round((time.monotonic()-start)*1000))
        assert result.get("error") == "interrupted" and not result.get("executed_steps")
        send(3, dict(op="close"))
        assert read(3)["closed"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("route", choices=["usb", "wifi"])
    mode = parser.parse_args().route
    preview_check(mode)
    cancel_check(mode)
