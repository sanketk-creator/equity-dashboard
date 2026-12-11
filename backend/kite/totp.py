"""
RFC 6238 time-based one-time passwords, in the standard library.

Zerodha's TOTP is the ordinary kind: 6 digits, 30-second step, SHA-1, secret in
Base32. Implementing it here rather than importing pyotp keeps the dependency
list short and, more to the point, keeps every line that touches the secret in
one place that can be read in a minute.

The secret is never logged, never returned, never written anywhere.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import struct
import time


def _decode_secret(secret: str) -> bytes:
    s = secret.strip().replace(" ", "").upper()
    # Base32 requires padding to a multiple of 8; Zerodha shows it unpadded.
    s += "=" * (-len(s) % 8)
    return base64.b32decode(s, casefold=True)


def totp_now(secret: str, at: float | None = None, step: int = 30,
             digits: int = 6) -> str:
    """The current code for `secret`."""
    key = _decode_secret(secret)
    counter = int((at if at is not None else time.time()) // step)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(code % (10 ** digits)).zfill(digits)


def seconds_remaining(step: int = 30, at: float | None = None) -> int:
    """Seconds until the current code rolls over. Used to avoid submitting a
    code with one second of life left."""
    now = at if at is not None else time.time()
    return step - int(now % step)


def secret_looks_valid(secret: str) -> bool:
    try:
        return len(_decode_secret(secret)) >= 10
    except Exception:  # noqa: BLE001
        return False
