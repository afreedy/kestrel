"""Printable US keyboard input. Never synthesize Enter, shortcuts or submission."""

import asyncio
import re
import string


def sensitive_field(label):
    return bool(re.search(
        r"(?i)\b(?:password|passcode|otp|pin|cvv|cvc|one[ -]?time code|verification code|"
        r"security code|credit card|card number|recovery phrase|private key|api key)\b",
        label or "",
    ))


MAX_LINE_CHARS = 256
MAX_MULTILINE_CHARS = 1000


def prefer_paste(text):
    """Only prefer clipboard paste when HID keys cannot type the text (non-ASCII, multiline, >256 chars)."""
    return not hid_typeable(text)


def pasteable(text):
    """Paste carries line breaks as text and never presses Return. Keep the validator's limits."""
    if not isinstance(text, str) or not text:
        return False
    if "\n" in text:
        return len(text) <= MAX_MULTILINE_CHARS and all(c.isprintable() or c == "\n" for c in text)
    return len(text) <= MAX_LINE_CHARS and text.isprintable()


def hid_typeable(text):
    """HID keys cover printable US ASCII on one line. Newlines would mean pressing Return."""
    return isinstance(text, str) and 0 < len(text) <= MAX_LINE_CHARS and all(ch in _KEYS for ch in text)


# USB HID keyboard usages for US ANSI keys.
_LOWER = string.ascii_lowercase + "1234567890" + " -=[]\\;'`,./"
_UPPER = string.ascii_uppercase + "!@#$%^&*()" + ' _+{}|:"~<>?'
_CODES = (*range(4, 40), 44, 45, 46, 47, 48, 49, 51, 52, 53, 54, 55, 56)
_KEYS = {c: (code,) for c, code in zip(_LOWER, _CODES, strict=True)}
_KEYS.update(
    {c: (225, code) for c, code in zip(_UPPER, _CODES, strict=True) if c != " "}
)


def encode_text(text):
    if not hid_typeable(text):
        raise ValueError("Expected 1 to 256 printable US keyboard characters")
    return tuple(_KEYS[ch] for ch in text)


async def type_reports(hid, service, keys, *, interval=0):
    for index, key in enumerate(keys):
        if index and interval:
            await asyncio.sleep(interval)
        try:
            if len(key) == 2:
                await hid.send_keyboard(service, key[:1])
            await hid.send_keyboard(service, key)
            if len(key) == 2:
                await hid.send_keyboard(service, key[:1])
        finally:
            await hid.send_keyboard(service, ())
