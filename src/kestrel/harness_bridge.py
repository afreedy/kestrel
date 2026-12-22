"""Universal Kestrel Harness Bridge for linking the optional iOS app to any agent harness or model.

Exposes three minimal HTTP endpoints:
  - GET  /v1/harness/info  -> harness name, protocol version, and all available models
  - POST /v1/harness/plan  -> plan the next phone action using any model exposed by the harness
  - POST /v1/harness/stop  -> immediately cancel any in-flight planning call

Supports three upstream modes:
  1. openai_compatible     (any OpenAI-compatible API, local proxy, gateway, or model router)
  2. anthropic_compatible  (any Anthropic-compatible Messages API)
  3. command               (any custom local agent harness invoked via stdin/stdout JSON)

Generates a one-tap `kestrel://link?...` pairing URI and optionally advertises `_kestrel-harness._tcp`
over Bonjour so the iPhone app discovers and links to the harness automatically.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import secrets
import shutil
import socket
import subprocess
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

HARNESS_BRIDGE_VERSION = "1.0"
BONJOUR_SERVICE_TYPE = "_kestrel-harness._tcp"

SYSTEM_PROMPT = (
    "You control an iPhone through Kestrel. Return ONLY one strict JSON object with no markdown fences:\n"
    '{"op":"launch|home|tap|type|swipe|inspect|finish|stop","target":"label or bundle_id",'
    '"x":null,"y":null,"text":null,"direction":"up|down|left|right","clear":false,"submit":false,'
    '"consequential":false,"recipient":null,"content":null,"rationale":"short reason"}\n'
    "Rules:\n"
    "- Mark consequential=true for any send, purchase, pay, delete, transfer, submit, or irreversible action.\n"
    "- Never invent hidden passwords; secure fields are redacted.\n"
    "- Use op='finish' with rationale when the goal is complete."
)


def build_pairing_uri(
    *,
    name: str,
    url: str,
    kind: str = "kestrel_bridge",
    token: str | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
) -> str:
    params: list[tuple[str, str]] = [
        ("name", name),
        ("kind", kind),
        ("url", url.rstrip("/")),
    ]
    if model:
        params.append(("model", model))
    if reasoning_effort:
        params.append(("reasoning", reasoning_effort))
    if token:
        params.append(("token", token))
    return "kestrel://link?" + urllib.parse.urlencode(params)


def detect_lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            ip = sock.getsockname()[0]
            if ip:
                return ip
    except OSError:
        pass
    return "127.0.0.1"


def _extract_first_json_object(text: str) -> dict[str, Any]:
    raw = text.strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        raw = raw[start : end + 1]
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("Planner output must be a JSON object")
    return parsed


@dataclass
class HarnessBridgeConfig:
    name: str = "Kestrel Harness Bridge"
    bind_host: str = "0.0.0.0"
    port: int = 8787
    token: str = field(default_factory=lambda: "kht_" + secrets.token_urlsafe(24))
    upstream_kind: str = "openai_compatible"  # openai_compatible | anthropic_compatible | command
    upstream_url: str = ""
    upstream_api_key: str = ""
    planner_command: list[str] = field(default_factory=list)
    executor_command: list[str] = field(default_factory=list)
    models: list[dict[str, Any]] = field(default_factory=list)
    default_model: str = ""
    default_reasoning_effort: str = ""
    advertise_bonjour: bool = True


class HarnessBridgeRuntime:
    """Core logic for model discovery, planning dispatch, Mac phone execution, auth, and cancellation."""

    def __init__(self, config: HarnessBridgeConfig):
        self.config = config
        self._cancel_event = threading.Event()
        self._active_proc_lock = threading.Lock()
        self._active_proc: subprocess.Popen[str] | None = None
        self._active_worker: Any | None = None
        self._jobs: dict[str, dict[str, Any]] = {}

    def authorize(self, auth_header: str | None) -> bool:
        expected = self.config.token.strip()
        if not expected:
            return True
        if not auth_header:
            return False
        raw = auth_header.strip()
        if raw.lower().startswith("bearer "):
            raw = raw[7:].strip()
        return hmac.compare_digest(raw, expected)

    def stop(self) -> dict[str, Any]:
        self._cancel_event.set()
        with self._active_proc_lock:
            proc = self._active_proc
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
            worker = self._active_worker
            self._active_worker = None
        if worker is not None:
            try:
                worker.shutdown()
            except Exception:
                pass
        return {"stopped": True}

    def list_models(self) -> list[dict[str, Any]]:
        if self.config.models:
            return list(self.config.models)
        if self.config.upstream_kind in ("openai_compatible", "anthropic_compatible") and self.config.upstream_url:
            try:
                return self._fetch_upstream_models()
            except Exception:
                pass
        if self.config.default_model:
            return [{"id": self.config.default_model, "display_name": self.config.default_model}]
        return []

    def info_payload(self) -> dict[str, Any]:
        models = self.list_models()
        return {
            "harness_name": self.config.name,
            "protocol_version": HARNESS_BRIDGE_VERSION,
            "upstream_kind": self.config.upstream_kind,
            "default_model": self.config.default_model or (models[0]["id"] if models else ""),
            "default_reasoning_effort": self.config.default_reasoning_effort,
            "models": models,
            "requires_auth": bool(self.config.token),
        }

    def plan(self, request_body: dict[str, Any]) -> dict[str, Any]:
        self._cancel_event.clear()
        goal = str(request_body.get("goal") or "").strip()
        if not goal:
            raise ValueError("Missing 'goal'")
        model = str(request_body.get("model") or self.config.default_model or "").strip()
        reasoning = str(request_body.get("reasoning_effort") or self.config.default_reasoning_effort or "").strip()
        if not model:
            models = self.list_models()
            if models:
                model = str(models[0]["id"])
        if not model and self.config.upstream_kind != "command":
            raise ValueError("Missing 'model'")

        if self.config.upstream_kind == "command":
            step = self._plan_via_command(request_body, model=model, reasoning_effort=reasoning)
        elif self.config.upstream_kind == "anthropic_compatible":
            step = self._plan_via_anthropic(request_body, model=model, reasoning_effort=reasoning)
        else:
            step = self._plan_via_openai(request_body, model=model, reasoning_effort=reasoning)

        if self._cancel_event.is_set():
            return {"step": {"op": "stop", "rationale": "Cancelled by stop request"}}
        out: dict[str, Any] = {"step": step, "model": model}
        if reasoning:
            out["reasoning_effort"] = reasoning
        return out

    def start_job(self, request_body: dict[str, Any]) -> dict[str, Any]:
        """Start a non-blocking Mac-driven phone job and return its initial job record."""
        goal = str(request_body.get("goal") or "").strip()
        if not goal:
            raise ValueError("Missing 'goal'")
        job_id = "job_" + secrets.token_hex(6)
        record: dict[str, Any] = {
            "job_id": job_id,
            "status": "running",
            "ok": None,
            "goal": goal,
            "current_step": "Starting on Mac...",
            "summary": "",
            "steps_completed": 0,
        }
        with self._active_proc_lock:
            self._jobs[job_id] = record
            if len(self._jobs) > 32:
                oldest = next(iter(self._jobs))
                self._jobs.pop(oldest, None)

        def _update(step_text: str, steps: int) -> None:
            with self._active_proc_lock:
                if job_id in self._jobs:
                    self._jobs[job_id]["current_step"] = step_text
                    self._jobs[job_id]["steps_completed"] = steps

        def _worker() -> None:
            try:
                res = self.run_goal(request_body, on_step=_update)
                with self._active_proc_lock:
                    if job_id in self._jobs:
                        ok = bool(res.get("ok"))
                        self._jobs[job_id].update(
                            {
                                "status": "completed" if ok else ("stopped" if self._cancel_event.is_set() else "failed"),
                                "ok": ok,
                                "summary": str(res.get("summary") or res.get("error") or ""),
                                "current_step": str(res.get("summary") or ("Done" if ok else "Failed")),
                                "steps_completed": int(res.get("steps_completed") or 0),
                            }
                        )
            except Exception as exc:
                with self._active_proc_lock:
                    if job_id in self._jobs:
                        self._jobs[job_id].update(
                            {
                                "status": "failed",
                                "ok": False,
                                "summary": str(exc),
                                "current_step": str(exc),
                            }
                        )

        threading.Thread(target=_worker, daemon=True).start()
        return dict(record)

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._active_proc_lock:
            rec = self._jobs.get(job_id)
            return dict(rec) if rec is not None else None

    def run_goal(self, request_body: dict[str, Any], *, on_step: Any | None = None) -> dict[str, Any]:
        """Execute a full phone goal through either a custom executor command or Kestrel's Mac engine."""
        self._cancel_event.clear()
        goal = str(request_body.get("goal") or "").strip()
        if not goal:
            raise ValueError("Missing 'goal'")
        model = str(request_body.get("model") or self.config.default_model or "").strip()
        reasoning = str(request_body.get("reasoning_effort") or self.config.default_reasoning_effort or "").strip()
        max_steps = max(1, min(int(request_body.get("max_steps") or 8), 16))

        if self.config.executor_command:
            return self._run_via_executor_command(
                {"goal": goal, "model": model, "reasoning_effort": reasoning, "max_steps": max_steps},
                model=model,
                reasoning_effort=reasoning,
            )

        from .worker import Worker

        worker = Worker()
        with self._active_proc_lock:
            self._active_worker = worker
        history: list[str] = []
        steps_completed = 0
        try:
            for _ in range(max_steps):
                if self._cancel_event.is_set():
                    return {"ok": False, "summary": "Stopped by owner.", "steps_completed": steps_completed}

                if on_step:
                    on_step("Reading iPhone screen...", steps_completed)
                obs = worker.request({"op": "observe", "view": "elements"})
                if obs.get("error"):
                    obs = worker.request({"op": "observe"})
                if obs.get("error"):
                    return {
                        "ok": False,
                        "summary": f"Mac Kestrel could not observe iPhone: {obs.get('error')}",
                        "steps_completed": steps_completed,
                    }

                frame_id = str(obs.get("frame") or "")
                summary = self._format_kestrel_observation(obs)
                if on_step:
                    on_step(f"Planning with {model or self.config.name}...", steps_completed)
                planned = self.plan(
                    {
                        "goal": goal,
                        "model": model,
                        "reasoning_effort": reasoning,
                        "observation_id": frame_id,
                        "screen_summary": summary,
                        "history": history,
                    }
                )
                step = planned.get("step") or {}
                op = str(step.get("op") or step.get("action") or "").lower().strip()
                rationale = str(step.get("rationale") or step.get("summary") or op)

                if self._cancel_event.is_set() or op == "stop":
                    return {"ok": False, "summary": rationale or "Stopped.", "steps_completed": steps_completed}
                if op in ("finish", "done"):
                    return {"ok": True, "summary": rationale or "Completed.", "steps_completed": steps_completed}
                if step.get("consequential"):
                    return {
                        "ok": False,
                        "requires_approval": True,
                        "summary": f"Paused before consequential action: {rationale}",
                        "steps_completed": steps_completed,
                    }

                action_req = self._translate_step_to_worker_request(step, frame_id=frame_id)
                if action_req is None:
                    history.append(f"inspect ({rationale})")
                    continue

                step_label = f"{op} {step.get('target') or step.get('text') or step.get('direction') or ''}".strip()
                if on_step:
                    on_step(step_label, steps_completed)
                res = worker.request(action_req)
                if res.get("error"):
                    history.append(f"{op} failed: {res.get('error')}")
                    continue
                steps_completed += 1
                history.append(step_label)

            return {
                "ok": True,
                "summary": f"Completed {steps_completed} step(s) via {self.config.name}.",
                "steps_completed": steps_completed,
            }
        finally:
            with self._active_proc_lock:
                if self._active_worker is worker:
                    self._active_worker = None
            try:
                worker.shutdown()
            except Exception:
                pass

    def _run_via_executor_command(
        self,
        req_obj: dict[str, Any],
        *,
        model: str,
        reasoning_effort: str,
    ) -> dict[str, Any]:
        env = dict(os.environ)
        if model:
            env["KESTREL_HARNESS_MODEL"] = model
        if reasoning_effort:
            env["KESTREL_HARNESS_REASONING_EFFORT"] = reasoning_effort
        proc = subprocess.Popen(
            self.config.executor_command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        with self._active_proc_lock:
            self._active_proc = proc
        try:
            stdout, stderr = proc.communicate(json.dumps(req_obj), timeout=150.0)
        finally:
            with self._active_proc_lock:
                if self._active_proc is proc:
                    self._active_proc = None
        if proc.returncode != 0:
            raise RuntimeError(f"Executor command exited {proc.returncode}: {stderr.strip()[:240]}")
        return _extract_first_json_object(stdout)

    def _format_kestrel_observation(self, obs: dict[str, Any]) -> str:
        size = obs.get("size") or [440, 956]
        header = f"frame={obs.get('frame', '')} size={size[0]}x{size[1]}"
        out_lines = [header]
        elements = obs.get("elements")
        if isinstance(elements, list) and elements:
            for idx, el in enumerate(elements[:50], 1):
                if isinstance(el, dict):
                    role = el.get("role", "element")
                    lbl = el.get("label") or el.get("title") or ""
                    center = el.get("center") or el.get("point")
                    if not center and isinstance(el.get("frame"), dict):
                        f = el["frame"]
                        center = [int(f.get("x", 0) + f.get("width", 0) / 2), int(f.get("y", 0) + f.get("height", 0) / 2)]
                    pos = f" ({int(center[0])},{int(center[1])})" if isinstance(center, (list, tuple)) and len(center) >= 2 else ""
                    out_lines.append(f'{idx}. {role} "{lbl}"{pos}')
        else:
            for idx, item in enumerate((obs.get("lines") or [])[:50], 1):
                if isinstance(item, (list, tuple)) and len(item) >= 3:
                    out_lines.append(f'{idx}. text "{item[0]}" ({int(item[1])},{int(item[2])})')
        return "\n".join(out_lines)

    def _translate_step_to_worker_request(self, step: dict[str, Any], *, frame_id: str) -> dict[str, Any] | None:
        op = str(step.get("op") or step.get("action") or "").lower().strip()
        target = str(step.get("target") or step.get("label") or step.get("bundle_id") or "").strip()
        if op in ("launch", "open") and target:
            if "." in target and " " not in target:
                return {"op": "launch", "bundle": target}
            return {"op": "launch", "app": target}
        if op == "home":
            return {"op": "control", "action": "home"}
        if op == "tap":
            x, y = step.get("x"), step.get("y")
            if x is not None and y is not None and frame_id:
                return {"op": "tap", "x": int(float(x)), "y": int(float(y)), "frame": frame_id}
            if target:
                return {"op": "tap", "label": target}
        if op == "type":
            text = str(step.get("text") or "")
            req: dict[str, Any] = {"op": "type", "text": text}
            if target:
                req["label"] = target
            return req
        if op in ("swipe", "scroll"):
            direction = str(step.get("direction") or "up").lower()
            if direction not in ("up", "down", "left", "right"):
                direction = "up"
            return {"op": "swipe", "direction": direction}
        return None

    def _fetch_upstream_models(self) -> list[dict[str, Any]]:
        base = self.config.upstream_url.rstrip("/")
        url = f"{base}/models" if base.endswith("/v1") else f"{base}/v1/models"
        headers: dict[str, str] = {}
        if self.config.upstream_kind == "anthropic_compatible":
            if self.config.upstream_api_key:
                headers["x-api-key"] = self.config.upstream_api_key
            headers["anthropic-version"] = "2023-06-01"
        elif self.config.upstream_api_key:
            headers["Authorization"] = f"Bearer {self.config.upstream_api_key}"

        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        rows = payload.get("data") or payload.get("models") or []
        out: list[dict[str, Any]] = []
        for item in rows:
            if isinstance(item, str) and item:
                out.append({"id": item, "display_name": item})
            elif isinstance(item, dict) and item.get("id"):
                out.append(
                    {
                        "id": str(item["id"]),
                        "display_name": str(item.get("display_name") or item.get("name") or item["id"]),
                        "provider": item.get("owned_by") or item.get("provider"),
                    }
                )
        return out

    def _format_user_prompt(self, req: dict[str, Any]) -> str:
        goal = str(req.get("goal") or "")
        history = req.get("history") or []
        hist_str = " -> ".join(str(x) for x in history[-8:]) if history else "none"
        summary = str(req.get("screen_summary") or "")
        return f"Goal: {goal}\nCompleted steps: {hist_str}\nCurrent screen:\n{summary}"

    def _plan_via_openai(self, req_obj: dict[str, Any], *, model: str, reasoning_effort: str = "") -> dict[str, Any]:
        if not self.config.upstream_url:
            raise RuntimeError("upstream_url is not configured for openai_compatible bridge")
        base = self.config.upstream_url.rstrip("/")
        url = f"{base}/chat/completions" if base.endswith("/v1") else f"{base}/v1/chat/completions"
        headers = {"Content-Type": "application/json"}
        if self.config.upstream_api_key:
            headers["Authorization"] = f"Bearer {self.config.upstream_api_key}"
        payload: dict[str, Any] = {
            "model": model,
            "temperature": 0.1,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": self._format_user_prompt(req_obj)},
            ],
        }
        if reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=30.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = data["choices"][0]["message"]["content"]
        return _extract_first_json_object(content)

    def _plan_via_anthropic(self, req_obj: dict[str, Any], *, model: str, reasoning_effort: str = "") -> dict[str, Any]:
        if not self.config.upstream_url:
            raise RuntimeError("upstream_url is not configured for anthropic_compatible bridge")
        base = self.config.upstream_url.rstrip("/")
        url = f"{base}/messages" if base.endswith("/v1") else f"{base}/v1/messages"
        headers = {"Content-Type": "application/json", "anthropic-version": "2023-06-01"}
        if self.config.upstream_api_key:
            headers["x-api-key"] = self.config.upstream_api_key
        payload: dict[str, Any] = {
            "model": model,
            "max_tokens": 512,
            "system": SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": self._format_user_prompt(req_obj)}],
        }
        if reasoning_effort:
            payload["output_config"] = {"effort": reasoning_effort}
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=30.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        blocks = data.get("content") or []
        text = next((b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"), "")
        return _extract_first_json_object(text)

    def _plan_via_command(self, req_obj: dict[str, Any], *, model: str, reasoning_effort: str = "") -> dict[str, Any]:
        if not self.config.planner_command:
            raise RuntimeError("planner_command is required when upstream_kind='command'")
        env = dict(os.environ)
        if model:
            env["KESTREL_HARNESS_MODEL"] = model
        if reasoning_effort:
            env["KESTREL_HARNESS_REASONING_EFFORT"] = reasoning_effort
        proc = subprocess.Popen(
            self.config.planner_command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        with self._active_proc_lock:
            self._active_proc = proc
        try:
            stdout, stderr = proc.communicate(json.dumps(req_obj), timeout=45.0)
        finally:
            with self._active_proc_lock:
                if self._active_proc is proc:
                    self._active_proc = None
        if proc.returncode != 0:
            raise RuntimeError(f"Planner command exited {proc.returncode}: {stderr.strip()[:240]}")
        parsed = _extract_first_json_object(stdout)
        return parsed.get("step", parsed) if isinstance(parsed.get("step"), dict) else parsed


class HarnessBridgeServer:
    """Threading HTTP server + optional macOS Bonjour advertiser for Kestrel Harness Bridge."""

    def __init__(self, config: HarnessBridgeConfig):
        self.config = config
        self.runtime = HarnessBridgeRuntime(config)
        self._httpd: ThreadingHTTPServer | None = None
        self._bonjour_proc: subprocess.Popen[bytes] | None = None

    @property
    def port(self) -> int:
        if self._httpd is not None:
            return int(self._httpd.server_address[1])
        return self.config.port

    def pairing_uri(self, *, advertise_host: str | None = None) -> str:
        host = advertise_host or (
            detect_lan_ip() if self.config.bind_host in ("0.0.0.0", "") else self.config.bind_host
        )
        return build_pairing_uri(
            name=self.config.name,
            url=f"http://{host}:{self.port}",
            kind="kestrel_bridge",
            token=self.config.token,
            model=self.config.default_model or None,
            reasoning_effort=self.config.default_reasoning_effort or None,
        )

    def start_background(self) -> None:
        runtime = self.runtime

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return

            def do_GET(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]
                if path == "/health":
                    self._send_json(200, {"status": "ok", "protocol_version": HARNESS_BRIDGE_VERSION})
                    return
                if not runtime.authorize(self.headers.get("Authorization")):
                    self._send_json(401, {"error": "unauthorized"})
                    return
                if path == "/v1/harness/info":
                    self._send_json(200, runtime.info_payload())
                    return
                if path.startswith("/v1/harness/jobs/"):
                    job_id = path.split("/v1/harness/jobs/", 1)[1].strip("/")
                    job = runtime.get_job(job_id)
                    if job is None:
                        self._send_json(404, {"error": "job_not_found"})
                    else:
                        self._send_json(200, job)
                    return
                self._send_json(404, {"error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]
                if not runtime.authorize(self.headers.get("Authorization")):
                    self._send_json(401, {"error": "unauthorized"})
                    return
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(min(length, 2 * 1024 * 1024)) if length > 0 else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8")) if raw else {}
                except ValueError:
                    self._send_json(400, {"error": "invalid_json"})
                    return
                if path == "/v1/harness/stop":
                    self._send_json(200, runtime.stop())
                    return
                if path == "/v1/harness/run":
                    try:
                        if body.get("async"):
                            rec = runtime.start_job(body)
                            self._send_json(202, rec)
                        else:
                            res = runtime.run_goal(body)
                            self._send_json(200, res)
                    except Exception as exc:
                        self._send_json(500, {"ok": False, "error": str(exc)})
                    return
                if path == "/v1/harness/plan":
                    try:
                        res = runtime.plan(body)
                        self._send_json(200, res)
                    except Exception as exc:
                        self._send_json(500, {"error": str(exc)})
                    return
                self._send_json(404, {"error": "not_found"})

        self._httpd = ThreadingHTTPServer((self.config.bind_host, self.config.port), Handler)
        thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        thread.start()

        if self.config.advertise_bonjour and shutil.which("dns-sd"):
            try:
                self._bonjour_proc = subprocess.Popen(
                    ["dns-sd", "-R", self.config.name, BONJOUR_SERVICE_TYPE, "local", str(self.port)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except OSError:
                self._bonjour_proc = None

    def stop(self) -> None:
        self.runtime.stop()
        if self._bonjour_proc is not None:
            try:
                self._bonjour_proc.terminate()
            except OSError:
                pass
            self._bonjour_proc = None
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
