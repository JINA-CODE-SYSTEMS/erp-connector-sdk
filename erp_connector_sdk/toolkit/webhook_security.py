"""
ISO 27001 payload security + HMAC-SHA256 signature verification.

Issue #55 — F-WH-03, A.8.26, A.8.28

#3978 — in the connector SDK's toolkit, because every connector that receives a
webhook needs the same checks: a signature compared in constant time, a
freshness window, and limits on a payload's size, depth and field count. They
were written for the generic webhook connector, and a second connector reached
into that connector's code to borrow them. Pure functions of one request;
standard library only.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)

# ── Defaults (configurable per TC via auth_credentials) ───
DEFAULT_MAX_PAYLOAD_BYTES = 5 * 1024 * 1024  # 5 MB
DEFAULT_MAX_JSON_DEPTH = 10
DEFAULT_MAX_FIELD_COUNT = 500

# ── Replay protection (Issue #696, A.8.26) ───────────────
# A validly-signed inbound POST is a one-time token within this window: the
# signature is cached on first acceptance, so an identical captured request
# replayed inside the window is rejected as a duplicate. The optional signed
# timestamp (bound into the HMAC) refuses stale requests replayed AFTER the
# window, closing the "captured POST valid forever" gap.
DEFAULT_REPLAY_WINDOW_SECONDS = 15 * 60  # 15 min nonce/dedup window
DEFAULT_MAX_TIMESTAMP_SKEW_SECONDS = 5 * 60  # accept ±5 min clock skew


# ── HMAC-SHA256 verification ─────────────────────────────


def verify_hmac_sha256(body: bytes, secret: str, signature: str, *, timestamp: str | None = None) -> bool:
    """
    Compare *signature* against HMAC-SHA256 of the signed message, *secret*.

    Returns ``True`` when the signature matches (constant-time).

    When *timestamp* is provided (opt-in replay hardening, #696) it is bound
    into the signed message as ``"{timestamp}." + body`` so a captured request
    cannot be replayed with a fresh timestamp without re-signing. With
    *timestamp* ``None`` the message is the raw body — the original, unchanged
    contract for senders that do not opt into timestamp binding.
    """
    if not secret or not signature:
        return False
    message = f"{timestamp}.".encode() + body if timestamp else body
    expected = hmac.new(
        secret.encode("utf-8"),
        message,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, signature)


# ── Replay / timestamp helpers (Issue #696) ──────────────


def parse_timestamp(raw: str | None) -> float | None:
    """Parse a webhook timestamp header to epoch seconds, or ``None``.

    Accepts either unix seconds (``"1751894400"``) or ISO-8601
    (``"2026-07-07T16:00:00Z"``). Returns ``None`` for missing/unparseable
    values so callers can treat those as a failed freshness check.
    """
    if not raw:
        return None
    raw = raw.strip()
    try:
        return float(raw)
    except (TypeError, ValueError):
        pass
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def is_timestamp_fresh(
    raw: str | None,
    *,
    now: float | None = None,
    max_skew: int = DEFAULT_MAX_TIMESTAMP_SKEW_SECONDS,
) -> bool:
    """Return ``True`` when *raw* parses and is within ±*max_skew* of *now*."""
    ts = parse_timestamp(raw)
    if ts is None:
        return False
    current = time.time() if now is None else now
    return abs(current - ts) <= max_skew


def replay_cache_key(tc_pk: Any, signature: str) -> str:
    """Cache key uniquely identifying an accepted, validly-signed request."""
    digest = hashlib.sha256(signature.encode("utf-8")).hexdigest()[:32]
    return f"webhook_replay:{tc_pk}:{digest}"


# ── ISO 27001 payload limits ─────────────────────────────


def check_payload_size(body: bytes, max_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES) -> str | None:
    """Return error message if *body* exceeds *max_bytes*, else ``None``."""
    if len(body) > max_bytes:
        return f"Payload size {len(body)} bytes exceeds limit of {max_bytes} bytes."
    return None


def _measure_depth(obj: Any, cap: int | None = None) -> int:
    """Return the maximum nesting depth of a JSON-like structure.

    Bug #749: measured ITERATIVELY with an explicit stack instead of one
    recursive frame per nesting level, so a pathologically deep payload cannot
    exhaust the interpreter recursion limit (which would surface as an
    unhandled ``RecursionError``/500 rather than a 413). When *cap* is given,
    walking stops as soon as the observed depth exceeds *cap* — enough to fail
    an over-limit check without traversing the whole structure.
    """
    max_depth = 0
    stack: list[tuple[Any, int]] = [(obj, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > max_depth:
            max_depth = depth
            if cap is not None and max_depth > cap:
                return max_depth
        if isinstance(node, dict):
            for value in node.values():
                stack.append((value, depth + 1))
        elif isinstance(node, list):
            for value in node:
                stack.append((value, depth + 1))
    return max_depth


def check_json_depth(data: Any, max_depth: int = DEFAULT_MAX_JSON_DEPTH) -> str | None:
    """Return error message if *data* nesting exceeds *max_depth*, else ``None``."""
    depth = _measure_depth(data, cap=max_depth)
    if depth > max_depth:
        return f"JSON depth {depth} exceeds limit of {max_depth}."
    return None


def _count_fields(obj: Any, cap: int | None = None) -> int:
    """Count total keys across all nested dicts.

    Bug #749: counted ITERATIVELY (explicit stack) rather than recursively, so
    a deeply nested payload cannot blow the recursion limit. When *cap* is
    given, counting stops as soon as the running total exceeds *cap*.
    """
    total = 0
    stack: list[Any] = [obj]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            total += len(node)
            if cap is not None and total > cap:
                return total
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return total


def check_field_count(data: Any, max_fields: int = DEFAULT_MAX_FIELD_COUNT) -> str | None:
    """Return error message if total field count exceeds *max_fields*, else ``None``."""
    count = _count_fields(data, cap=max_fields)
    if count > max_fields:
        return f"Field count {count} exceeds limit of {max_fields}."
    return None


def validate_payload_limits(
    body: bytes,
    data: Any,
    *,
    max_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES,
    max_depth: int = DEFAULT_MAX_JSON_DEPTH,
    max_fields: int = DEFAULT_MAX_FIELD_COUNT,
) -> str | None:
    """
    Run all ISO 27001 payload security checks.

    Returns the first error message found, or ``None`` if all pass.
    """
    for check in (
        lambda: check_payload_size(body, max_bytes),
        lambda: check_json_depth(data, max_depth),
        lambda: check_field_count(data, max_fields),
    ):
        err = check()
        if err:
            return err
    return None
