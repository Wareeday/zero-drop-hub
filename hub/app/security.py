"""HMAC verification (with replay protection) and idempotency-key derivation."""
from __future__ import annotations

import hashlib
import hmac
import time


def compute_signature(secret: str, timestamp: str | None, body: bytes) -> str:
    """hex(HMAC_SHA256(secret, '<timestamp>.<raw body>')); without a timestamp, signs the body only."""
    msg = (timestamp.encode() + b"." + body) if timestamp else body
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def verify_signature(
    secret: str,
    body: bytes,
    signature_header: str | None,
    timestamp_header: str | None,
    tolerance: int = 300,
    require_timestamp: bool = True,
    now: float | None = None,
) -> tuple[bool, str]:
    if not signature_header:
        return False, "missing_signature"
    sig = signature_header.strip()
    if sig.lower().startswith("sha256="):
        sig = sig[7:]
    if require_timestamp and not timestamp_header:
        return False, "missing_timestamp"
    if timestamp_header:
        try:
            ts = float(timestamp_header)
        except ValueError:
            return False, "bad_timestamp"
        if ts > 1e12:  # milliseconds
            ts /= 1000.0
        if abs((now if now is not None else time.time()) - ts) > tolerance:
            return False, "stale_timestamp"
    expected = compute_signature(secret, timestamp_header, body)
    if not hmac.compare_digest(expected.encode(), sig.lower().encode()):
        return False, "bad_signature"
    return True, "ok"


ID_HEADERS = (
    "idempotency-key", "x-idempotency-key", "x-event-id",
    "webhook-id", "x-shopify-webhook-id", "x-github-delivery",
)


def derive_idempotency_key(headers, payload, raw_body: bytes) -> str:
    """Explicit header wins, then payload idempotency_key/event_id, else a hash of the exact body."""
    for h in ID_HEADERS:
        v = headers.get(h)
        if v:
            return f"hdr:{v.strip()[:200]}"
    if isinstance(payload, dict):
        for k in ("idempotency_key", "event_id"):
            if payload.get(k) not in (None, ""):
                return f"{k}:{str(payload[k])[:200]}"
    return "sha256:" + hashlib.sha256(raw_body).hexdigest()
