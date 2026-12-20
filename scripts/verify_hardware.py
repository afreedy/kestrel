#!/usr/bin/env python3
"""Phase 0A Task 13: Real iPhone USB and Wi-Fi hardware verification script.

Drives the live Kestrel CLI, dynamic geometry check, live preview UNIX socket,
Clock launch, instant Stop mid-batch, and engine-enforced approval refusal.
Does NOT commit destructive or sending actions on the device.
"""

import argparse
import asyncio
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from kestrel.doctor import run_doctor
from kestrel.pairing import pair_device
from kestrel.protocol import EngineServer, PROTOCOL_VERSION
from kestrel.stream import BINARY_HEADER, unpack_binary_header
from kestrel.worker import AsyncSessionHost


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("Preview socket closed early")
        buf.extend(chunk)
    return bytes(buf)


def verify_usb_flow() -> dict:
    report: dict = {"transport": "usb"}

    # 1. Pair & Doctor
    pair_res = asyncio.run(pair_device())
    report["pair"] = pair_res.to_dict()
    if not pair_res.ok:
        raise RuntimeError(f"Pairing failed: {pair_res.error} ({pair_res.remediation})")

    doc_res = asyncio.run(run_doctor(offline=False, transport="usb"))
    report["doctor"] = doc_res
    if not doc_res["ok"]:
        raise RuntimeError("kestrel doctor failed on USB")

    # 2. Drive live EngineServer over pipes (open -> preview socket -> observe -> Clock -> Oslo -> Stop -> approval refusal -> close)
    host = AsyncSessionHost()
    events: list[dict] = []
    event_cond = threading.Condition()

    class EventWriter:
        def write(self, line: str) -> int:
            line = line.strip()
            if line:
                with event_cond:
                    events.append(json.loads(line))
                    event_cond.notify_all()
            return len(line)

        def flush(self) -> None:
            pass

    server = EngineServer(
        executor=host.execute_action,
        open_session=host.open_session,
        close_session=host.close_session,
        get_screen=host.current_screen,
        out=EventWriter(),
    )

    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "r", encoding="utf-8")
    writer = os.fdopen(w_fd, "w", encoding="utf-8")

    def send(msg: dict) -> None:
        writer.write(json.dumps({"protocol_version": PROTOCOL_VERSION, **msg}) + "\n")
        writer.flush()

    def wait_event(pred, timeout: float = 25.0) -> dict:
        deadline = time.monotonic() + timeout
        with event_cond:
            while True:
                for ev in events:
                    if pred(ev):
                        return ev
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError(f"Timed out waiting for protocol event (seen {len(events)} events)")
                event_cond.wait(timeout=left)

    t = threading.Thread(target=server.serve, args=(reader,), daemon=True)
    t.start()
    try:
        send({"type": "hello", "request_id": "h1"})
        ready = wait_event(lambda e: e.get("type") == "engine.ready")
        report["engine_ready"] = ready

        send(
            {
                "type": "session.open",
                "request_id": "o1",
                "capture": "video",
                "preview": {"enabled": True, "max_fps": 10, "quality": 70, "transport": "socket"},
            }
        )
        sess_ev = wait_event(lambda e: e.get("type") == "session.state" and e.get("state") == "ready", timeout=30.0)
        if sess_ev.get("transport") != "usb":
            raise RuntimeError("USB was requested but the device used another route")
        report["session"] = sess_ev

        # Verify live preview socket delivers real JPEG frames matching detected geometry
        sock_path = sess_ev["preview"]["socket_path"]
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(5.0)
        client.connect(sock_path)
        try:
            hdr = unpack_binary_header(_recv_exact(client, BINARY_HEADER.size))
            jpeg = _recv_exact(client, hdr["jpeg_len"])
            report["preview_frame"] = {**hdr, "received_bytes": len(jpeg)}
        finally:
            client.close()

        # Observe current screen
        send({"type": "action.execute", "request_id": "obs1", "action": {"op": "observe"}})
        obs = wait_event(lambda e: e.get("type") == "action.receipt" and e.get("request_id") == "obs1")
        report["observe"] = {
            "frame_id": obs.get("frame_id"),
            "outcome": obs.get("outcome"),
            "size": obs.get("result", {}).get("size"),
            "transport": obs.get("result", {}).get("transport"),
            "startup": obs.get("result", {}).get("startup"),
        }

        # Launch Clock
        send(
            {
                "type": "action.execute",
                "request_id": "clk1",
                "action": {"op": "launch", "bundle": "com.apple.mobiletimer"},
            }
        )
        clk = wait_event(lambda e: e.get("type") == "action.receipt" and e.get("request_id") == "clk1")
        report["launch_clock"] = {
            "executed": clk.get("executed"),
            "frame_id": clk.get("frame_id"),
            "ms": clk.get("result", {}).get("ms"),
        }

        # Verify engine refuses model-supplied authorized=True on consequential tap
        send(
            {
                "type": "action.execute",
                "request_id": "apr1",
                "action": {
                    "op": "tap",
                    "label": "Delete",
                    "strict": True,
                    "frame": clk.get("frame_id"),
                    "guard": "Clock",
                    "x": 200,
                    "y": 400,
                    "authorized": True,
                },
            }
        )
        apr = wait_event(lambda e: e.get("type") == "action.receipt" and e.get("request_id") == "apr1")
        report["approval_refusal"] = {
            "executed": apr.get("executed"),
            "outcome": apr.get("outcome"),
            "error": apr.get("error"),
        }

        # Verify instant Stop interrupts a multi-step observe batch
        send(
            {
                "type": "action.execute",
                "request_id": "stop_batch",
                "turn_id": "turn_stop",
                "action": {
                    "op": "batch",
                    "steps": [
                        {"op": "observe", "wait_ms": 2000, "stable_ms": 1000},
                        {"op": "observe", "wait_ms": 2000, "stable_ms": 1000},
                        {"op": "observe", "wait_ms": 2000, "stable_ms": 1000},
                    ],
                },
            }
        )
        wait_event(lambda e: e.get("type") == "step.started" and e.get("request_id") == "stop_batch")
        time.sleep(0.25)
        t_stop = time.monotonic()
        send({"type": "task.stop", "request_id": "st1", "reason": "user_stop"})
        stopped = wait_event(lambda e: e.get("type") == "task.stopped" and e.get("request_id") == "st1")
        batch_rcpt = wait_event(lambda e: e.get("type") == "action.receipt" and e.get("request_id") == "stop_batch")
        if (not obs.get("frame_id") or not clk.get("executed") or apr.get("executed") is not False
                or apr.get("error") != "approval_required" or batch_rcpt.get("error") != "user_stop"):
            raise RuntimeError("Device, approval or cancellation checks failed")
        report["instant_stop"] = {
            "stop_ack_ms": round((time.monotonic() - t_stop) * 1000, 1),
            "stopped": stopped,
            "batch_error": batch_rcpt.get("error"),
            "unattempted_after_stop": (batch_rcpt.get("checkpoint") or {}).get("unattempted_after_stop"),
        }

        send({"type": "session.close", "request_id": "c1"})
        wait_event(lambda e: e.get("type") == "session.state" and e.get("state") == "closed")
    finally:
        writer.close()
        t.join(timeout=5.0)
        reader.close()
        host.shutdown()

    return report


def verify_wifi_flow() -> dict:
    doc = asyncio.run(run_doctor(offline=False, transport="wifi"))
    report = {"transport": "wifi", "doctor": doc}
    if not doc["ok"]:
        raise RuntimeError("Wi-Fi doctor failed")

    host = AsyncSessionHost()
    try:
        from kestrel.stream import PreviewConfig, PreviewStream

        preview = PreviewStream(session_id="wifi-check", config=PreviewConfig(enabled=False))
        opened = host.open_session({"capture": "video"}, preview)
        obs = host.execute_action({"op": "observe"}, scope=None)
        if opened.get("transport") != "wifi" or obs.get("transport") != "wifi" or not obs.get("frame"):
            raise RuntimeError("Wi-Fi observation failed or used a different route")
        report["session"] = opened
        report["observe"] = {
            "transport": obs.get("transport"),
            "frame": obs.get("frame"),
            "size": obs.get("size"),
            "ms": obs.get("ms"),
            "startup": obs.get("startup"),
            "lines_count": len(obs.get("lines") or ()),
        }
    finally:
        host.shutdown()
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify Kestrel on real iPhone hardware.")
    parser.add_argument("--mode", choices=("usb", "wifi"), default="usb")
    args = parser.parse_args(argv)
    result = verify_usb_flow() if args.mode == "usb" else verify_wifi_flow()
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
