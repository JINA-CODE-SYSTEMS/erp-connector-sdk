"""One ``parse_credentials``: a stored credential blob, read back as a dict.

A connection's stored credentials are usually a JSON string (often in an
encrypted field). Reading it back needs three lines, and left to themselves
connectors write those lines many times over with different behaviour. What
differs is the part that matters: what a corrupt blob means.

Total by contract
-----------------
This never raises on a malformed value. Background polls, health checks and
interactive OAuth flows all call it on every run, so a raw ``JSONDecodeError``
would abort the caller (a whole health sweep, an OAuth callback) instead of the
one connector degrading cleanly.

An unparseable blob is "no usable credentials" (``{}``), which surfaces
downstream as an ordinary auth failure with a real reason rather than an
unhandled traceback.

Decryption failures are deliberately NOT swallowed. A wrong encryption key
surfaces when the host's storage reads the field, before this function sees
anything, and it is an environment fault the caller must see — not something to
read as "no credentials".

Returns a copy
--------------
A caller that mutates what it gets back — adding a refreshed token, say — would
otherwise be writing through to the host's stored object. Copying is the
behaviour that cannot surprise anyone.

No audit here
-------------
A host that must log every read of a credential for an audit does that at its
own call site, then calls this. An ``audit=True`` flag here would make the SDK
depend on the host's audit log.
"""

from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger(__name__)

__all__ = ["parse_credentials"]


def parse_credentials(connection: Any) -> dict:
    """Decode ``auth_credentials`` into a dict. Never raises on bad content.

    Args:
        connection: anything exposing ``auth_credentials`` (see
            :class:`erp_connector_sdk.connection.StoredConnection`). A host may
            pass any other stored object that keeps credentials the same way.

    Returns:
        A fresh dict. ``{}`` when the field is empty, unparseable, or holds
        valid JSON that is not an object.
    """
    raw = getattr(connection, "auth_credentials", None)

    if isinstance(raw, dict):
        parsed: dict = dict(raw)
    elif isinstance(raw, str) and raw.strip():
        try:
            decoded = json.loads(raw)
        except (ValueError, TypeError) as exc:
            # Warn rather than raise: the caller is usually a sweep over many
            # connectors, and one bad blob must not end the sweep.
            # The rule below fires on the word "credentials" in a logger call,
            # not on anything actually logged here: the arguments are the pk and
            # the decode error. `str(JSONDecodeError)` is "Expecting value: line
            # 1 column 1 (char 0)" — a position, never the document. The blob is
            # deliberately not logged and must not be added to this call.
            # nosemgrep: python.lang.security.audit.logging.logger-credential-leak.python-logger-credential-disclosure
            logger.warning(
                # The owner may be any stored object that keeps credentials this way,
                # so name its type rather than assume it.
                "Unparseable auth_credentials for %s %s: %s",
                type(connection).__name__,
                getattr(connection, "pk", "?"),
                exc,
            )
            return {}
        parsed = dict(decoded) if isinstance(decoded, dict) else {}
    else:
        # Covers None, "", whitespace, and anything that is neither dict nor
        # str. Returning None here would hand None to callers expecting a mapping.
        parsed = {}

    return parsed
