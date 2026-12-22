"""Behavioral tests for protocol v1.0, live preview streaming, instant Stop, and engine approvals."""

import os

os.environ.setdefault("KESTREL_ADOPTION_LOG", "0")  # serve() must not write to the owner's adoption log

import io
import json
import os
from pathlib import Path
import socket
import stat
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock

from PIL import Image

from kestrel.approval import (
    ApprovalError,
    ApprovalManager,
    classify_action,
    strip_untrusted_authorization,
)
from kestrel.geometry import ScreenGeometry
from kestrel.interrupt import InterruptController
from kestrel.mcp_server import MCPServer, TOOL_NAME
from kestrel.protocol import EngineServer, PROTOCOL_VERSION
from kestrel.screen import Line, Screen
from kestrel.stream import (
    BINARY_HEADER,
    PreviewConfig,
    PreviewStream,
    unpack_binary_header,
)
from kestrel.video import PixelFrame, Video


def make_screen(lines_spec, *, geom=ScreenGeometry(393, 852, 3), color=(240, 240, 240)):
    img = Image.new("RGB", geom.size, color)
    frame = PixelFrame(time.monotonic_ns(), img, geometry=geom)
    lines = tuple(Line(t, b, 0.99) for t, b in lines_spec)
    return Screen(frame, lines, geometry=geom)


class PreviewStreamTests(unittest.TestCase):
    def test_single_capture_feeds_preview_and_drops_old_frames_without_blocking(self):
        geom = ScreenGeometry(393, 852, 3)
        received = []
        stream = PreviewStream(
            session_id="s1",
            config=PreviewConfig(enabled=True, max_fps=10.0, quality=70, transport="ndjson"),
            on_event=received.append,
        )
        video = Video(geometry=geom, on_frame=stream.offer)
        stream.start()
        try:
            # Burst 25 frames immediately; offer() must stay O(1) and drop intermediate frames
            t0 = time.monotonic()
            for i in range(25):
                img = Image.new("RGB", geom.size, (i * 5, 20, 40))
                video.publish(PixelFrame(time.monotonic_ns() + i, img, geometry=geom))
            elapsed_ms = (time.monotonic() - t0) * 1000
            self.assertLess(elapsed_ms, 500)
            # Wait briefly for at least 1 frame to be encoded and delivered
            deadline = time.monotonic() + 2.0
            while not received and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertGreaterEqual(len(received), 1)
            self.assertEqual((received[-1]["width"], received[-1]["height"]), (393, 852))
            self.assertGreater(stream.dropped_total, 0)
            self.assertEqual(video.count, 25)
        finally:
            stream.stop()

    def test_unix_socket_binary_stream_delivers_valid_framed_jpeg(self):
        geom = ScreenGeometry(402, 874, 3)
        stream = PreviewStream(
            session_id="socktest",
            config=PreviewConfig(
                enabled=True, max_fps=20.0, quality=75, transport="socket"
            ),
        )
        stream.start()
        sock_path = stream.socket_path
        self.assertIsNotNone(sock_path)
        try:
            self.assertEqual(stat.S_IMODE(sock_path.stat().st_mode), 0o600)
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.settimeout(2.0)
            client.connect(str(sock_path))
            try:
                time.sleep(0.05)
                stream.offer(PixelFrame(time.monotonic_ns(), Image.new("RGB", geom.size, (30, 60, 90)), geometry=geom))
                hdr_bytes = _recv_exact(client, BINARY_HEADER.size)
                hdr = unpack_binary_header(hdr_bytes)
                self.assertEqual((hdr["width"], hdr["height"]), (402, 874))
                self.assertGreater(hdr["jpeg_len"], 100)
                jpeg = _recv_exact(client, hdr["jpeg_len"])
                with Image.open(io.BytesIO(jpeg)) as decoded:
                    self.assertEqual(decoded.size, (402, 874))
            finally:
                client.close()
        finally:
            stream.stop()
        self.assertFalse(sock_path.exists())


class ApprovalTests(unittest.TestCase):
    def test_model_authorization_is_stripped_and_host_grant_is_single_use_and_context_bound(self):
        mgr = ApprovalManager(ttl_s=30.0)
        screen = make_screen([("World Clock", (100, 70, 250, 95)), ("Send", (300, 780, 360, 810))])
        raw_action = {"op": "tap", "label": "Send", "strict": True, "frame": "f1", "guard": "World Clock", "x": 330, "y": 795, "authorized": True}

        cleaned = strip_untrusted_authorization(raw_action)
        self.assertNotIn("authorized", cleaned)
        req = classify_action(cleaned, screen=screen)
        self.assertTrue(req.required)

        # Cannot dispatch without approval_id
        with self.assertRaises(ApprovalError) as ctx:
            mgr.verify_and_consume(None, session_id="s1", frame_id="f1", action=cleaned, current_screen=screen)
        self.assertEqual(ctx.exception.code, "approval_required")

        rec = mgr.request_approval(session_id="s1", frame_id="f1", action=cleaned, screen=screen, requirement=req)
        # Pending approval still blocked
        with self.assertRaises(ApprovalError) as ctx:
            mgr.verify_and_consume(rec.approval_id, session_id="s1", frame_id="f1", action=cleaned, current_screen=screen)
        self.assertEqual(ctx.exception.code, "approval_pending")

        # Host approves
        mgr.decide(rec.approval_id, "approve", session_id="s1", frame_id="f1")

        # Tampered action is rejected
        tampered = dict(cleaned, x=100)
        with self.assertRaises(ApprovalError) as ctx:
            mgr.verify_and_consume(rec.approval_id, session_id="s1", frame_id="f1", action=tampered, current_screen=screen)
        self.assertEqual(ctx.exception.code, "approval_action_mismatch")

        # Valid dispatch succeeds once
        mgr.verify_and_consume(rec.approval_id, session_id="s1", frame_id="f1", action=cleaned, current_screen=screen)

        # Replay fails
        with self.assertRaises(ApprovalError) as ctx:
            mgr.verify_and_consume(rec.approval_id, session_id="s1", frame_id="f1", action=cleaned, current_screen=screen)
        self.assertEqual(ctx.exception.code, "approval_already_used")

    def test_screen_change_handoff_expiry_and_stop_invalidate_approval(self):
        mgr = ApprovalManager(ttl_s=30.0)
        before = make_screen([("Notes", (100, 70, 200, 95)), ("Delete", (300, 780, 360, 810))])
        changed = make_screen([("Notes", (100, 70, 200, 95)), ("Different Screen", (100, 400, 300, 430))])
        handoff = make_screen([("Notes", (100, 70, 200, 95)), ("Face ID", (140, 400, 240, 430))])
        action = {"op": "tap", "label": "Delete", "strict": True, "frame": "f1", "guard": "Notes", "x": 330, "y": 795}

        # Screen changed -> invalidated
        r1 = mgr.request_approval(session_id="s1", frame_id="f1", action=action, screen=before)
        mgr.decide(r1.approval_id, "approve")
        with self.assertRaises(ApprovalError) as ctx:
            mgr.verify_and_consume(r1.approval_id, session_id="s1", frame_id="f1", action=action, current_screen=changed)
        self.assertEqual(ctx.exception.code, "approval_context_changed")

        # Handoff appeared -> invalidated
        r2 = mgr.request_approval(session_id="s1", frame_id="f1", action=action, screen=before)
        mgr.decide(r2.approval_id, "approve")
        with self.assertRaises(ApprovalError) as ctx:
            mgr.verify_and_consume(r2.approval_id, session_id="s1", frame_id="f1", action=action, current_screen=handoff)
        self.assertEqual(ctx.exception.code, "approval_context_changed")

        # Expired -> refused
        r3 = mgr.request_approval(session_id="s1", frame_id="f1", action=action, screen=before, ttl_s=0.01)
        time.sleep(0.02)
        with self.assertRaises(ApprovalError) as ctx:
            mgr.decide(r3.approval_id, "approve")
        self.assertEqual(ctx.exception.code, "approval_expired")

        # Host deny -> refused
        r4 = mgr.request_approval(session_id="s1", frame_id="f1", action=action, screen=before)
        mgr.decide(r4.approval_id, "deny")
        with self.assertRaises(ApprovalError) as ctx:
            mgr.verify_and_consume(r4.approval_id, session_id="s1", frame_id="f1", action=action, current_screen=before)
        self.assertEqual(ctx.exception.code, "approval_denied")

        # Stop revokes approved grant
        r5 = mgr.request_approval(session_id="s1", frame_id="f1", action=action, screen=before)
        mgr.decide(r5.approval_id, "approve")
        mgr.revoke_all("user_stop")
        with self.assertRaises(ApprovalError) as ctx:
            mgr.verify_and_consume(r5.approval_id, session_id="s1", frame_id="f1", action=action, current_screen=before)
        self.assertEqual(ctx.exception.code, "approval_invalidated")

    def test_mcp_server_rejects_model_supplied_authorization_by_default(self):
        worker = Mock()
        server = MCPServer(worker)
        res = server.handle_call(
            {
                "name": TOOL_NAME,
                "arguments": {
                    "op": "tap",
                    "label": "Send",
                    "strict": True,
                    "frame": "f1",
                    "guard": "Chat",
                    "x": 380,
                    "y": 820,
                    "authorized": True,
                },
            }
        )
        payload = json.loads(res["content"][0]["text"])
        self.assertEqual(payload["error"], "approval_required")
        self.assertFalse(payload["executed"])
        worker.request.assert_not_called()


class ProtocolAndInterruptTests(unittest.TestCase):
    def test_instant_stop_aborts_remaining_steps_and_discards_queued_actions(self):
        out = io.StringIO()
        step2_started = threading.Event()
        executed_steps = []
        queued_ran = []

        def fake_executor(action, scope):
            if action["op"] == "batch":
                for idx, step in enumerate(action["steps"], 1):
                    if scope.stop_reason():
                        return {
                            "error": scope.stop_reason(),
                            "executed": bool(executed_steps),
                            "verified": False,
                            "steps": [{"op": s, "executed": True} for s in executed_steps],
                            "checkpoint": {"unattempted_after_stop": len(action["steps"]) - len(executed_steps)},
                        }
                    executed_steps.append(step["label"])
                    if idx == 2:
                        step2_started.set()
                        # Wait briefly so task.stop arrives while step 2 settles
                        deadline = time.monotonic() + 1.0
                        while not scope.stop_reason() and time.monotonic() < deadline:
                            time.sleep(0.01)
                return {"executed": True, "verified": True}
            queued_ran.append(action)
            return {"executed": True, "verified": True}

        server = EngineServer(executor=fake_executor, out=out)

        r_fd, w_fd = os.pipe()
        reader = os.fdopen(r_fd, "r", encoding="utf-8")
        writer = os.fdopen(w_fd, "w", encoding="utf-8")

        def send(msg):
            writer.write(json.dumps({"protocol_version": PROTOCOL_VERSION, **msg}) + "\n")
            writer.flush()

        t = threading.Thread(target=server.serve, args=(reader,), daemon=True)
        t.start()
        try:
            send({"type": "hello", "request_id": "h1"})
            send(
                {
                    "type": "action.execute",
                    "request_id": "r1",
                    "turn_id": "turn1",
                    "action": {
                        "op": "batch",
                        "steps": [
                            {"op": "tap", "label": "Step1"},
                            {"op": "tap", "label": "Step2"},
                            {"op": "tap", "label": "Step3"},
                            {"op": "tap", "label": "Step4"},
                        ],
                    },
                }
            )
            self.assertTrue(step2_started.wait(timeout=2.0))
            # Enqueue a follow-up action while batch is still active, then hit Stop immediately
            send({"type": "action.execute", "request_id": "r2", "turn_id": "turn2", "action": {"op": "tap", "label": "Queued"}})
            time.sleep(0.03)
            send({"type": "task.stop", "request_id": "stop1", "reason": "user_stop"})
            time.sleep(0.15)
        finally:
            writer.close()
            t.join(timeout=3.0)
            reader.close()

        events = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        types = [e["type"] for e in events]
        self.assertIn("engine.ready", types)
        self.assertIn("task.stopped", types)
        # Steps 3 and 4 never executed; queued action never ran
        self.assertEqual(executed_steps, ["Step1", "Step2"])
        self.assertEqual(queued_ran, [])

        r2_receipts = [e for e in events if e["type"] == "action.receipt" and e.get("request_id") == "r2"]
        self.assertEqual(len(r2_receipts), 1)
        self.assertFalse(r2_receipts[0]["executed"])
        self.assertEqual(r2_receipts[0]["outcome"], "skipped")

    def test_protocol_enforces_host_approval_end_to_end(self):
        out = io.StringIO()
        screen = make_screen([("Compose", (100, 70, 220, 95)), ("Send", (310, 780, 360, 810))])
        dispatched = []

        def fake_executor(action, _scope):
            dispatched.append(action)
            return {"executed": True, "verified": True, "frame": "f2", "session": "s1"}

        server = EngineServer(
            executor=fake_executor,
            open_session=lambda _cmd, _p: {"session_id": "s1", "transport": "usb", "capture": "video"},
            get_screen=lambda: screen,
            out=out,
        )

        r_fd, w_fd = os.pipe()
        reader = os.fdopen(r_fd, "r", encoding="utf-8")
        writer = os.fdopen(w_fd, "w", encoding="utf-8")

        def send(msg):
            writer.write(json.dumps({"protocol_version": PROTOCOL_VERSION, **msg}) + "\n")
            writer.flush()

        t = threading.Thread(target=server.serve, args=(reader,), daemon=True)
        t.start()
        try:
            send({"type": "session.open", "request_id": "o1"})
            send(
                {
                    "type": "action.execute",
                    "request_id": "a1",
                    "action": {
                        "op": "tap",
                        "label": "Send",
                        "strict": True,
                        "frame": "f1",
                        "guard": "Compose",
                        "x": 335,
                        "y": 795,
                        "authorized": True,  # Model attempt to self-authorize must be ignored
                    },
                }
            )
            deadline = time.monotonic() + 2.0
            approval_id = None
            while time.monotonic() < deadline and not approval_id:
                for line in out.getvalue().splitlines():
                    ev = json.loads(line)
                    if ev.get("type") == "approval.requested":
                        approval_id = ev["approval_id"]
                        break
                time.sleep(0.02)
            self.assertIsNotNone(approval_id)
            self.assertEqual(dispatched, [])

            # Now host approves explicitly and re-issues with approval_id
            send({"type": "approval.decide", "request_id": "d1", "approval_id": approval_id, "decision": "approve", "session_id": "s1", "frame_id": "f1"})
            time.sleep(0.05)
            send(
                {
                    "type": "action.execute",
                    "request_id": "a2",
                    "approval_id": approval_id,
                    "action": {
                        "op": "tap",
                        "label": "Send",
                        "strict": True,
                        "frame": "f1",
                        "guard": "Compose",
                        "x": 335,
                        "y": 795,
                    },
                }
            )
            time.sleep(0.15)
        finally:
            writer.close()
            t.join(timeout=3.0)
            reader.close()

        self.assertEqual(len(dispatched), 1)
        self.assertTrue(dispatched[0]["_engine_approved"])

    def test_clean_eof_drains_queued_commands_before_closing(self):
        out = io.StringIO()
        ran = []

        def slow_open(_cmd, _p):
            time.sleep(0.05)
            return {"session_id": "s_pipe", "transport": "usb", "capture": "video"}

        def exec_action(action, _scope):
            ran.append(action["op"])
            return {"executed": True, "verified": True, "frame": "f1", "session": "s_pipe"}

        server = EngineServer(executor=exec_action, open_session=slow_open, out=out)
        lines = [
            json.dumps({"protocol_version": PROTOCOL_VERSION, "type": "session.open", "request_id": "o1"}) + "\n",
            json.dumps({"protocol_version": PROTOCOL_VERSION, "type": "action.execute", "request_id": "a1", "action": {"op": "observe"}}) + "\n",
            json.dumps({"protocol_version": PROTOCOL_VERSION, "type": "session.close", "request_id": "c1"}) + "\n",
        ]
        server.serve(lines)
        self.assertEqual(ran, ["observe"])
        events = [json.loads(l) for l in out.getvalue().splitlines() if l.strip()]
        receipts = [e for e in events if e["type"] == "action.receipt" and e["request_id"] == "a1"]
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["outcome"], "verified")


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("Socket closed early")
        buf.extend(chunk)
    return bytes(buf)


if __name__ == "__main__":
    unittest.main()
