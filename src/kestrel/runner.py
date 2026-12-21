"""Optional signed on-device Kestrel runner client, security policy, and guided setup.

Kestrel requires no iPhone app or runner for ordinary Mac control over USB or Wi-Fi.
This module provides an opt-in interface for pairing and driving an optional signed
on-device XCUITest runner with strict security defaults:
  - Loopback (127.0.0.1 / ::1) or USB port forward only by default; no LAN listener.
  - Authenticated pairing tokens with per-token method allowlists and revocation.
  - Bounded page_source, find_element, and screenshot reads before any input.
  - Never replays uncertain HID input through the runner (SingleInputDriverGuard).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import hmac
import ipaddress
import json
import secrets
import shutil
import subprocess
import time
from typing import Any, Literal
import urllib.error
import urllib.request

from .execution import SingleInputDriverGuard

RUNNER_PROTOCOL_VERSION = "1.0"
READ_ONLY_RUNNER_METHODS = frozenset({"device_info", "page_source", "find_element", "screenshot", "schema", "stop"})
FULL_RUNNER_METHODS = READ_ONLY_RUNNER_METHODS | frozenset({"tap", "tap_points", "type", "swipe", "home", "launch"})

SETUP_LIMITATIONS = (
    "iOS displays an automation status indicator while an XCUITest runner is active.",
    "Screen dimming or auto-lock interrupts UI automation until the phone is unlocked.",
    "Personal-team Apple Developer signing profiles expire every 7 days and require re-signing.",
    "Rebooting the iPhone stops the runner; the runner must be relaunched before Mac-independent operation.",
    "Mac independence (running the loop on the phone without a Mac tether) is distinct from offline inference "
    "(which requires an on-device model) and from reboot persistence (which iOS does not grant to XCUITest runners).",
)


class RunnerError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def is_loopback_host(host: str) -> bool:
    if host.lower() in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass
class RunnerToken:
    token_id: str
    client_name: str
    secret_hash: str
    allowed_methods: frozenset[str]
    remote_allowed: bool
    created_at: float
    revoked: bool = False
    revoked_reason: str | None = None


class RunnerSecurityPolicy:
    """Enforces loopback/USB default, method scoping, authenticated pairing, and revocation."""

    def __init__(self, *, allow_lan_listener: bool = False):
        self.allow_lan_listener = allow_lan_listener
        self._tokens: dict[str, RunnerToken] = {}

    def validate_endpoint(self, host: str, port: int, *, remote_authorized: bool = False) -> None:
        if not (1 <= int(port) <= 65535):
            raise RunnerError("invalid_port", f"Invalid runner port: {port}")
        if is_loopback_host(host):
            return
        if not self.allow_lan_listener or not remote_authorized:
            raise RunnerError(
                "lan_listener_disabled",
                f"Refusing non-loopback runner host {host!r}; Kestrel defaults to phone-local/USB loopback only.",
            )

    def issue_pairing_token(
        self,
        client_name: str,
        *,
        scope: Literal["read_only", "full"] = "read_only",
        remote_allowed: bool = False,
    ) -> tuple[str, str]:
        """Return `(token_id, raw_secret)`. Only the SHA-256 hash is retained."""
        raw_secret = secrets.token_hex(32)
        token_id = "rtok_" + secrets.token_hex(6)
        methods = READ_ONLY_RUNNER_METHODS if scope == "read_only" else FULL_RUNNER_METHODS
        self._tokens[token_id] = RunnerToken(
            token_id=token_id,
            client_name=client_name,
            secret_hash=hashlib.sha256(raw_secret.encode("utf-8")).hexdigest(),
            allowed_methods=methods,
            remote_allowed=remote_allowed,
            created_at=time.time(),
        )
        return token_id, raw_secret

    def revoke_token(self, token_id: str, reason: str = "owner_revoked") -> bool:
        tok = self._tokens.get(token_id)
        if tok is None:
            return False
        tok.revoked = True
        tok.revoked_reason = reason
        return True

    def authorize_request(
        self,
        *,
        token_id: str,
        raw_secret: str,
        method: str,
        is_remote: bool = False,
    ) -> None:
        tok = self._tokens.get(token_id)
        if tok is None:
            raise RunnerError("unauthorized", "Unknown runner pairing token")
        if tok.revoked:
            raise RunnerError("token_revoked", f"Runner token revoked ({tok.revoked_reason or 'revoked'})")
        digest = hashlib.sha256(raw_secret.encode("utf-8")).hexdigest()
        if not hmac.compare_digest(digest, tok.secret_hash):
            raise RunnerError("unauthorized", "Invalid runner pairing secret")
        if is_remote and not tok.remote_allowed:
            raise RunnerError("remote_forbidden", "Token is scoped to loopback/USB only")
        if method not in tok.allowed_methods:
            raise RunnerError("method_not_permitted", f"Method {method!r} is outside token scope")


@dataclass(frozen=True)
class RunnerCapabilityReport:
    reachable: bool
    host: str
    port: int
    protocol_version: str
    supports_tap_points: bool = False
    device_info: dict[str, Any] = field(default_factory=dict)
    latency_ms: float = 0.0
    error: str | None = None


class KestrelRunnerClient:
    """Bounded, security-gated client for an optional Kestrel on-device runner."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8200,
        policy: RunnerSecurityPolicy | None = None,
        input_guard: SingleInputDriverGuard | None = None,
        token_id: str | None = None,
        raw_secret: str | None = None,
        remote_authorized: bool = False,
        max_depth: int = 24,
        max_nodes: int = 512,
    ):
        self.policy = policy or RunnerSecurityPolicy(allow_lan_listener=False)
        self.policy.validate_endpoint(host, port, remote_authorized=remote_authorized)
        self.host = host
        self.port = port
        self.is_remote = not is_loopback_host(host)
        self.input_guard = input_guard
        self.token_id = token_id
        self._raw_secret = raw_secret
        self.max_depth = max_depth
        self.max_nodes = max_nodes
        self._req_id = 0

    def _check_auth(self, method: str) -> None:
        if self.token_id is not None and self._raw_secret is not None:
            self.policy.authorize_request(
                token_id=self.token_id,
                raw_secret=self._raw_secret,
                method=method,
                is_remote=self.is_remote,
            )

    def _rpc_post(self, method: str, params: dict[str, Any], *, timeout: float = 10.0) -> dict[str, Any]:
        self._check_auth(method)
        is_input = method in ("tap", "tap_points", "type", "swipe")
        if is_input and self.input_guard is not None:
            # Never replay an uncertain HID touch through a second input driver.
            self.input_guard.begin_touch("kestrel_runner")
        self._req_id += 1
        body = json.dumps(
            {"jsonrpc": "2.0", "method": method, "params": params, "id": self._req_id},
            separators=(",", ":"),
        ).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.token_id and self._raw_secret:
            ts = str(int(time.time()))
            sig = hmac.new(self._raw_secret.encode("utf-8"), body + ts.encode("utf-8"), hashlib.sha256).hexdigest()
            headers["X-Kestrel-Token-Id"] = self.token_id
            headers["X-Kestrel-Timestamp"] = ts
            headers["X-Kestrel-Signature"] = sig
        req = urllib.request.Request(f"http://{self.host}:{self.port}/rpc", data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                parsed = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw_err = exc.read().decode("utf-8", errors="replace")
            try:
                err_obj = json.loads(raw_err).get("error", {})
                raise RunnerError(str(err_obj.get("code", f"http_{exc.code}")), str(err_obj.get("message", raw_err))) from exc
            except ValueError:
                raise RunnerError(f"http_{exc.code}", raw_err or f"HTTP {exc.code}") from exc
        except urllib.error.URLError as exc:
            if is_input and self.input_guard is not None and isinstance(exc.reason, TimeoutError):
                self.input_guard.mark_touch_uncertain()
            raise RunnerError("unreachable", f"Kestrel runner unreachable at {self.host}:{self.port}: {exc.reason}") from exc
        except TimeoutError as exc:
            if is_input and self.input_guard is not None:
                self.input_guard.mark_touch_uncertain()
            raise RunnerError("timeout", f"Runner RPC {method} timed out; do not replay uncertain input") from exc
        if isinstance(parsed, dict) and parsed.get("error"):
            err = parsed["error"]
            raise RunnerError(str(err.get("code", "rpc_error")), str(err.get("message", "Runner RPC failed")))
        return parsed.get("result", {}) if isinstance(parsed, dict) else {}

    def probe(self, *, timeout: float = 2.0) -> RunnerCapabilityReport:
        t0 = time.monotonic()
        try:
            info = self._rpc_post("device_info", {}, timeout=timeout)
            schema = {}
            try:
                schema = self._rpc_post("schema", {}, timeout=timeout)
            except RunnerError:
                schema = {}
            methods = schema.get("methods", []) if isinstance(schema, dict) else []
            return RunnerCapabilityReport(
                reachable=True,
                host=self.host,
                port=self.port,
                protocol_version=RUNNER_PROTOCOL_VERSION,
                supports_tap_points="tap_points" in str(methods),
                device_info=info,
                latency_ms=round((time.monotonic() - t0) * 1000.0, 1),
            )
        except RunnerError as exc:
            return RunnerCapabilityReport(
                reachable=False,
                host=self.host,
                port=self.port,
                protocol_version=RUNNER_PROTOCOL_VERSION,
                latency_ms=round((time.monotonic() - t0) * 1000.0, 1),
                error=f"{exc.code}: {exc}",
            )

    def page_source(self, *, max_depth: int | None = None, timeout: float = 8.0) -> dict[str, Any]:
        """Bounded page_source read with node truncation protection."""
        depth = min(max_depth or self.max_depth, self.max_depth)
        raw = self._rpc_post("page_source", {"max_depth": depth}, timeout=timeout)
        nodes = raw.get("elements") if isinstance(raw, dict) else None
        truncated = False
        if isinstance(nodes, list) and len(nodes) > self.max_nodes:
            raw = dict(raw, elements=nodes[: self.max_nodes])
            truncated = True
        return {"source": "kestrel_runner", "truncated": truncated, "data": raw}

    def find_element(self, *, label: str | None = None, identifier: str | None = None, timeout: float = 5.0) -> dict[str, Any]:
        params = {k: v for k, v in (("label", label), ("identifier", identifier)) if v}
        if not params:
            raise ValueError("find_element requires label or identifier")
        return self._rpc_post("find_element", params, timeout=timeout)

    def screenshot(self, *, timeout: float = 5.0) -> dict[str, Any]:
        return self._rpc_post("screenshot", {}, timeout=timeout)

    def tap(
        self,
        *,
        x: float | None = None,
        y: float | None = None,
        label: str | None = None,
        identifier: str | None = None,
        timeout: float = 6.0,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if x is not None and y is not None:
            params["x"] = float(x)
            params["y"] = float(y)
        if label:
            params["label"] = label
        if identifier:
            params["identifier"] = identifier
        if not params:
            raise ValueError("tap requires (x, y) or label/identifier")
        return self._rpc_post("tap", params, timeout=timeout)

    def tap_points(self, points: list[dict[str, Any]], *, timeout: float = 10.0) -> dict[str, Any]:
        if not points:
            raise ValueError("tap_points requires a non-empty points list")
        if len(points) > 32:
            raise ValueError("tap_points is bounded to at most 32 points per batch")
        return self._rpc_post("tap_points", {"points": points}, timeout=timeout)

    def type_text(
        self,
        text: str,
        *,
        clear: bool = False,
        submit: bool = False,
        timeout: float = 6.0,
    ) -> dict[str, Any]:
        return self._rpc_post("type", {"text": text, "clear": bool(clear), "submit": bool(submit)}, timeout=timeout)

    def swipe(
        self,
        x: float,
        y: float,
        to_x: float,
        to_y: float,
        *,
        duration_ms: int = 250,
        timeout: float = 6.0,
    ) -> dict[str, Any]:
        return self._rpc_post(
            "swipe",
            {
                "x": float(x),
                "y": float(y),
                "to_x": float(to_x),
                "to_y": float(to_y),
                "duration_ms": max(50, min(int(duration_ms), 3000)),
            },
            timeout=timeout,
        )

    def home(self, *, timeout: float = 4.0) -> dict[str, Any]:
        return self._rpc_post("home", {}, timeout=timeout)

    def launch(self, bundle_id: str, *, timeout: float = 8.0) -> dict[str, Any]:
        if not bundle_id:
            raise ValueError("launch requires non-empty bundle_id")
        return self._rpc_post("launch", {"bundle_id": bundle_id}, timeout=timeout)

    def stop(self, *, timeout: float = 2.0) -> dict[str, Any]:
        return self._rpc_post("stop", {}, timeout=timeout)


def diagnose_runner_setup(*, host: str = "127.0.0.1", port: int = 8200) -> dict[str, Any]:
    """Optional guided setup diagnostic report; never leaks personal emails or cert hashes."""
    xcodebuild = shutil.which("xcodebuild")
    signing_identities = 0
    if shutil.which("security"):
        try:
            proc = subprocess.run(
                ["security", "find-identity", "-v", "-p", "codesigning"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            for line in proc.stdout.splitlines():
                if "valid identities found" in line:
                    tok = line.strip().split()[0]
                    if tok.isdigit():
                        signing_identities = int(tok)
        except Exception:
            signing_identities = 0

    probe = KestrelRunnerClient(host=host, port=port).probe(timeout=1.0)
    status = "running" if probe.reachable else "not_installed_or_stopped"
    return {
        "optional": True,
        "required_for_mac_control": False,
        "status": status,
        "runner_protocol_version": RUNNER_PROTOCOL_VERSION,
        "host_prerequisites": {
            "xcodebuild_available": xcodebuild is not None,
            "valid_codesigning_identities": signing_identities,
        },
        "runner_probe": {
            "reachable": probe.reachable,
            "endpoint": f"{host}:{port}",
            "supports_tap_points": probe.supports_tap_points,
            "error": probe.error,
        },
        "limitations_before_setup": list(SETUP_LIMITATIONS),
        "guided_steps": [
            "1. Optional: Confirm you want on-phone Mac-independent execution; Mac control works without this runner.",
            "2. Connect iPhone via USB with Developer Mode enabled and Developer Disk Image mounted.",
            "3. Build and sign the optional Kestrel runner with your Apple Development team under a unique bundle prefix.",
            "4. Pair over loopback/USB (127.0.0.1:8200) with a scoped Kestrel pairing token; leave LAN listener disabled.",
            "5. After 7-day profile expiry, re-sign via Xcode; after iPhone reboot, relaunch the runner before disconnecting Mac.",
        ],
        "removal_instructions": [
            "Delete the signed runner app from the iPhone Home Screen.",
            "Revoke any issued Kestrel runner pairing tokens.",
            "Ordinary Kestrel Mac control over USB/Wi-Fi continues working without the runner.",
        ],
    }
