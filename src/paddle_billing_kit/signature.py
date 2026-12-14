"""Paddle-Signature verification over the raw request body.

HMAC comparison is delegated to the official SDK (``PaddleSignature``). The
timestamp check is done here instead of via ``Verifier`` because the SDK lets a
``TEST_MODE`` env var silently disable replay protection.
"""

import hmac
import logging
import time
from hashlib import sha256

from paddle_billing.Notifications import PaddleSignature, Secret

logger = logging.getLogger(__name__)

HEADER = "Paddle-Signature"


def verify_signature(
    raw_body: bytes,
    signature_header: str | None,
    secret: str,
    tolerance_seconds: int = 5,
    now: float | None = None,
) -> bool:
    """Return True only if the header is well-formed, fresh and matches the body."""
    if not signature_header:
        return False
    try:
        timestamp, hashes = PaddleSignature.parse(signature_header)
        if not hashes.get("h1"):
            return False
        current = time.time() if now is None else now
        if abs(current - timestamp) > tolerance_seconds:
            logger.warning("Paddle webhook rejected: timestamp outside tolerance")
            return False
        return PaddleSignature().verify(signature_header, raw_body.decode("utf-8"), Secret(secret))
    except (ValueError, UnicodeDecodeError):
        # Malformed header (unknown key, missing '=', non-numeric ts) or non-UTF-8 body.
        return False


def build_signature_header(raw_body: bytes, secret: str, timestamp: int | None = None) -> str:
    """Produce a valid Paddle-Signature header; useful for tests in host apps."""
    ts = int(time.time()) if timestamp is None else timestamp
    digest = hmac.new(secret.encode("utf-8"), f"{ts}:".encode() + raw_body, sha256).hexdigest()
    return f"ts={ts};h1={digest}"
