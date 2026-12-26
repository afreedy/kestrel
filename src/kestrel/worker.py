"""Worker lifecycle management for Kestrel (subprocess worker and in-process async host)."""

import asyncio
from concurrent.futures import Future
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import threading
import time

from .config import BUILD, build_id
from .stream import PreviewStream
from .validator import normalize, simplify, validate


def _stop_proc(p: subprocess.Popen) -> None:
    try:
        if p.stdin:
            p.stdin.close()
        p.wait(timeout=5)
    except (BrokenPipeError, subprocess.TimeoutExpired, OSError):
        p.kill()
        p.wait()
    finally:
        if p.stdout:
            p.stdout.close()


class Worker:
    """Subprocess worker manager with optional warm spare worker."""

    proc = None
    spare = None
    spare_enabled = False
    _fresh = False
    _used_spare = False
    mode = None
    transport = None
    device = None
    needs_screen = False

    def __init__(self, *, python_exe: str | None = None, on_progress=None):
        self._python = python_exe or sys.executable
        self._on_progress = on_progress

    def _spawn(self, spare: bool = False) -> subprocess.Popen:
        env = dict(os.environ)
        if spare:
            env["KESTREL_SPARE"] = "1"
        return subprocess.Popen(
            [self._python, "-B", "-m", "kestrel.session"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env=env,
        )

    def enable_spare(self) -> None:
        self.spare_enabled = True
        self._prepare_spare()

    def _prepare_spare(self) -> None:
        if not self.spare_enabled or os.getenv("KESTREL_SPARE") == "0":
            return
        if self.spare is not None and self.spare.poll() is None:
            return
        if build_id() == BUILD:
            self.spare = self._spawn(spare=True)

    def close(self) -> None:
        p, self.proc = self.proc, None
        self.mode = self.transport = self.device = None
        if p is None:
            return
        _stop_proc(p)

    def shutdown(self) -> None:
        self.spare_enabled = False
        self.close()
        spare, self.spare = self.spare, None
        if spare is not None:
            _stop_proc(spare)

    def request(self, args: dict) -> dict:
        read = "frame" not in args and (
            (args.get("op") == "observe" and not args.get("changed"))
            or (args.get("op") == "batch" and args.get("steps") == [{"op": "observe"}])
        )
        if self.proc and self.proc.poll() is not None:
            self.needs_screen = True
            if read and self.mode:
                args = dict(args, capture=self.mode)
            self.close()
        requested_device = args.get("device")
        if self.proc is not None and requested_device is not None and requested_device != self.device:
            self.close()
        if self.needs_screen and not read:
            return {"error": "fresh_observation_required", "executed": False}
        mode = args.get("capture") or self.mode or "video"
        for attempt in range(2):
            try:
                data = self._request(dict(args, _retryable_read=True) if read and not attempt else args)
            except (EOFError, BrokenPipeError, ConnectionResetError, TimeoutError):
                data = {"error": "worker_disconnected", "uncertain": not read, "transport": self.transport}
            # If the active transport cannot switch capture live (e.g. AVFoundation USB), reopen cleanly on read.
            if (
                not attempt
                and read
                and args.get("capture")
                and data.get("error") == "Close the current capture session before switching modes"
            ):
                self.close()
                continue
            if attempt:
                data["capture_retried"] = True
            dropped = data.get("error") in {
                "ConnectionTerminatedError",
                "TimeoutError",
                "wifi_stream_lost",
                "usb_stream_lost",
                "BrokenPipeError",
                "ConnectionResetError",
                "EOFError",
                "worker_disconnected",
            }
            if not dropped and not data.get("uncertain"):
                break
            self.needs_screen = True
            wifi = data.get("transport") == "wifi" or data.get("error") == "wifi_stream_lost"
            self.close()
            if (
                attempt
                or not read
                or data.get("uncertain")
                or data.get("phase", "preflight") != "preflight"
                or not (mode == "still" or wifi)
            ):
                break
            time.sleep(0.3)
            if args.get("_marker") and not Path(args["_marker"]).exists():
                return {"error": "interrupted", "executed": False}
            args = dict(args, capture=mode)
        if read and data.get("frame") and data.get("jpeg") and not data.get("uncertain"):
            self.needs_screen = False
        if self.proc and data.get("transport"):
            self.transport = data["transport"]
        if self.proc and data.get("capture"):
            self.mode = data["capture"]
        return data

    def _request(self, args: dict) -> dict:
        if build_id() != BUILD:
            self.close()
            return {"error": "version_changed", "executed": False, "refresh_required": True}

        if self.proc is None:
            if "frame" in args:
                return {"error": "Session expired. Observe again."}
            self.transport = None
            self.mode = args.get("capture", "video")
            self.device = args.get("device")
            spare, self.spare = self.spare, None
            if spare is not None and spare.poll() is None:
                self.proc, self._used_spare = spare, True
            else:
                if spare is not None:
                    _stop_proc(spare)
                self.proc, self._used_spare = self._spawn(), False
            self._fresh = True
        p = self.proc
        sent = time.monotonic()
        token = args.get("_progress_token")
        payload = {k: v for k, v in args.items() if k != "_progress_token"}
        p.stdin.write(json.dumps({**payload, "_build": BUILD, "_progress": token is not None}) + "\n")
        p.stdin.flush()
        deadline = time.monotonic() + 50
        pending = bytearray()
        while True:
            while True:
                if not select.select([p.stdout], [], [], max(0, deadline - time.monotonic()))[0]:
                    raise TimeoutError()
                chunk = os.read(p.stdout.fileno(), 65536)
                if not chunk:
                    raise EOFError()
                pending.extend(chunk)
                if b"\n" in chunk:
                    break
            while b"\n" in pending:
                line, _, pending = pending.partition(b"\n")
                message = json.loads(line)
                if "_progress" not in message:
                    if self._fresh:
                        self._fresh = False
                        startup = message.setdefault("startup", {})
                        if isinstance(startup, dict):
                            startup.update(
                                worker_ms=round(1000 * (time.monotonic() - sent)),
                                spare=self._used_spare,
                            )
                    return message
                if token is not None and self._on_progress is not None:
                    self._on_progress(token, message["_progress"], message["total"], message["op"])


class AsyncSessionHost:
    """In-process async phone host used by `kestrel engine`.

    Runs one dedicated owner asyncio Task per session so Bridge's single-owner-task
    invariant and context manager entry/exit stay in the same task.
    """

    def __init__(self):
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="kestrel-async", daemon=True)
        self._thread.start()
        self._session = None
        self._req_queue: asyncio.Queue | None = None
        self._owner_future: Future | None = None

    def current_screen(self):
        return self._session.previous if self._session is not None else None

    def open_session(self, cmd: dict, preview: PreviewStream) -> dict:
        from .session import Session, open_phone, paired_device, safe_error
        self.close_session()
        still = cmd.get("capture") == "still"
        serial = cmd.get("udid") or paired_device(cmd.get("device"))
        ready_fut: Future = Future()

        async def _owner_task():
            req_q: asyncio.Queue = asyncio.Queue()
            try:
                async with open_phone(serial, still, on_frame=preview.offer) as (route, dev):
                    sess = Session(dev, serial, require_engine_approval=True)
                    self._session = sess
                    self._req_queue = req_q
                    capture_mode = "still" if still else "video"
                    ready_fut.set_result(
                        {
                            "session_id": sess.session_id,
                            "transport": route,
                            "capture": capture_mode,
                            "geometry": dev.geometry.to_dict(),
                        }
                    )
                    try:
                        while True:
                            item = await req_q.get()
                            if item is None:
                                break
                            prepared, scope, notes, reply_fut = item
                            try:
                                res = await sess.batch(prepared, scope=scope)
                                res["transport"] = route
                                res["capture"] = capture_mode
                                if notes:
                                    res["normalized"] = notes
                                reply_fut.set_result(res)
                            except Exception as exc:
                                reply_fut.set_result(
                                    {
                                        "error": safe_error(exc),
                                        "phase": sess.device.phase,
                                        "uncertain": sess.device.phase in ("input", "result"),
                                        "executed": False,
                                    }
                                )
                    finally:
                        self._session = None
                        self._req_queue = None
            except BaseException as exc:
                self._session = None
                self._req_queue = None
                if not ready_fut.done():
                    ready_fut.set_exception(exc)

        self._owner_future = asyncio.run_coroutine_threadsafe(_owner_task(), self._loop)
        return ready_fut.result(timeout=35.0)

    def execute_action(self, action: dict, scope) -> dict:
        sess = self._session
        req_q = self._req_queue
        if sess is None or req_q is None:
            return {"error": "session_not_open", "executed": False, "recoverable": True}
        geom = sess.geometry
        notes: list[str] = []
        engine_approved = bool(action.pop("_engine_approved", False))
        try:
            normalized = normalize(action, notes, geometry=geom)
            check_copy = dict(normalized)
            if engine_approved and check_copy.get("op") in ("verified_tap", "tap") and "field_box" in check_copy:
                check_copy["authorized"] = True
            validate(check_copy, geometry=geom)
            prepared = simplify(normalized, geometry=geom)
            if engine_approved:
                prepared["_engine_approved"] = True
        except ValueError as exc:
            return {"error": str(exc), "executed": False, "recoverable": True}

        reply_fut: Future = Future()
        self._loop.call_soon_threadsafe(req_q.put_nowait, (prepared, scope, notes, reply_fut))
        return reply_fut.result(timeout=55.0)

    def close_session(self) -> None:
        req_q = self._req_queue
        owner_fut = self._owner_future
        self._owner_future = None
        if req_q is not None:
            try:
                self._loop.call_soon_threadsafe(req_q.put_nowait, None)
            except RuntimeError:
                pass
        if owner_fut is not None:
            try:
                owner_fut.result(timeout=10.0)
            except Exception:
                pass

    def shutdown(self) -> None:
        self.close_session()
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=2.0)
