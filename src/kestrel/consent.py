"""One outstanding approval per serial MCP connection."""

import json
import secrets
import subprocess
import threading
import time
import unicodedata

TIMEOUT = 45


def quoted(value):
    # Keep untrusted labels and drafts from inserting fake rows or reversing text.
    text = json.dumps(str(value), ensure_ascii=False)
    return "".join(ascii(c)[1:-1] if unicodedata.category(c) in {"Cf", "Zl", "Zp"} else c for c in text)


def card(record):
    title = {
        "verified_field_commit": "Confirm a tap beside a text field",
        "consequential_control": "Confirm a tap",
        "strict_tap_review": "Confirm a restricted tap",
        "consequential_control_search": "Submit this search?",
        "consequential_control_lock": "Lock your iPhone?",
        "consequential_control_paste": "Paste from your iPhone clipboard?",
        "read_clipboard": "Share your iPhone clipboard with this client?",
        "type_clipboard": "Use your iPhone clipboard for typing?",
    }.get(record.reason, "Confirm iPhone action")
    rows = [title]
    if record.reason == "verified_field_commit":
        rows.append("Check the field and the adjacent button before tapping.")
    elif record.reason != "strict_tap_review":
        rows.append("Request: " + quoted(record.summary))
    if record.target and record.target != record.summary:
        rows.append("Target: " + quoted(record.target))
    if record.content is not None:
        rows.append("Content: " + quoted(record.content))
    rows.append("Check the actual app and destination on your iPhone. Only approve this request once.")
    return "\n\n".join(rows)


def confirm_on_mac(record):
    script = """
    ObjC.import('Foundation')
    const app = Application.currentApplication()
    app.includeStandardAdditions = true
    const input = $.NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile
    const message = ObjC.unwrap($.NSString.alloc.initWithDataEncoding(input, $.NSUTF8StringEncoding))
    const reply = app.displayDialog(message, {withTitle: 'Kestrel • iPhone approval',
        buttons: ['Deny', 'Approve once'], defaultButton: 'Deny', givingUpAfter: 45})
    reply.gaveUp ? 'Deny' : reply.buttonReturned
    """
    try:
        result = subprocess.run(
            ["/usr/bin/osascript", "-l", "JavaScript", "-e", script],
            input=card(record), capture_output=True, text=True, timeout=TIMEOUT + 5,
        )
        return result.returncode == 0 and result.stdout.strip() == "Approve once"
    except (OSError, subprocess.TimeoutExpired):
        return False


class ClientApproval:
    def __init__(self, send):
        self.send = send
        self.lock = threading.Lock()
        self.ready = threading.Event()
        self.pending = None
        self.allowed = False
        self.form = False
        self.explicit_mode = False

    def negotiate(self, params):
        caps = params.get("capabilities")
        modes = caps.get("elicitation") if isinstance(caps, dict) else None
        self.form = isinstance(modes, dict) and (not modes or isinstance(modes.get("form"), dict))
        version = params.get("protocolVersion")
        self.explicit_mode = isinstance(version, str) and version >= "2025-11-25"

    def cancel(self, reason):
        with self.lock:
            if self.pending:
                self.cancelled = True
                self.allowed = False
                self.ready.set()

    def receive(self, msg):
        with self.lock:
            if not self.pending or self.ready.is_set() or msg.get("id") != self.pending:
                return
            result = msg.get("result")
            self.allowed = (msg.get("jsonrpc") == "2.0" and "error" not in msg
                            and isinstance(result, dict) and result.get("action") == "accept"
                            and isinstance(result.get("content"), dict)
                            and result["content"].get("approve") is True)
            self.ready.set()

    def __call__(self, record):
        if not self.form:
            return confirm_on_mac(record)
        ident = "consent-" + secrets.token_hex(16)
        params = {
            "message": card(record),
            "requestedSchema": {
                "type": "object",
                "properties": {"approve": {"type": "boolean", "title": "Approve once", "default": False}},
                "required": ["approve"],
            },
        }
        if self.explicit_mode:
            params["mode"] = "form"
        with self.lock:
            self.cancelled = False
            self.pending = ident
            self.ready.clear()
            self.allowed = False
        deadline = time.monotonic() + TIMEOUT
        try:
            self.send(dict(jsonrpc="2.0", id=ident, method="elicitation/create", params=params))
            received = self.ready.wait(TIMEOUT)
            with self.lock:
                expired = not received or time.monotonic() >= deadline
                cancelled = self.cancelled or expired
                approved = self.allowed and not cancelled
            if cancelled:
                self.send(dict(jsonrpc="2.0", method="notifications/cancelled",
                               params={"requestId": ident, "reason": "Approval expired or interrupted"}))
            return approved
        finally:
            with self.lock:
                self.pending = None
