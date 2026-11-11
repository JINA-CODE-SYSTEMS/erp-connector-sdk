"""One ``parse_credentials`` — #2670 phase 0 bullet 5; in the connector SDK's toolkit since #3967.

#3967 — the function is standard library only and decides nothing about
encryption: it turns a stored blob into a dict. So it moved here whole, and
``infra.credentials`` re-exports it. The history below is why there is exactly
one of it; "``infra``" in it now reads "the SDK's toolkit".

A connection's stored credentials are an encrypted text field holding a JSON
string. Reading it back needs three lines, and the repo had **fifteen**
implementations of them across eight distinct behaviours. Seven were byte
identical (the ERP ``auth.py`` modules); the rest disagreed about what a corrupt
blob means, which is the part that matters.

Total by contract
-----------------
This never raises on a malformed value. The argument is not new — it is
``core/api/connector_poll.py``'s, made at length under #2028 and simply not
applied anywhere else:

    Background polling / health-check tasks and the interactive OAuth flows all
    call this on every run, so a raw ``JSONDecodeError`` would abort the caller
    (a whole health sweep, an OAuth callback) instead of the one connector
    degrading cleanly.

An unparseable blob is "no usable credentials" (``{}``), which surfaces
downstream as an ordinary auth failure with a real reason rather than an
unhandled traceback. Six call sites raised before this; they no longer do, and
that is the behaviour change this consolidation makes.

Decryption failures are deliberately NOT swallowed. A ``FIELD_ENCRYPTION_KEY``
mismatch surfaces when the descriptor reads the field, before this function sees
anything, and it is an environment fault the caller must see — not something to
read as "no credentials".

Returns a copy
--------------
The ERP implementations returned ``dict(raw)`` and the others returned ``raw``
itself. A caller that mutates what it gets back — adding a refreshed token, say
— would otherwise be writing through to a model attribute. Copying is the
behaviour that cannot surprise anyone.

Why ``infra`` and not ``connectors/base``
----------------------------------------
The ticket proposed ``connectors/base/credentials.py``. The import contracts
refused it, correctly: ``core.onboarding.discovery``, ``core.onboarding.profiler``
and ``core.api.connector_poll`` all need this, so putting it under ``connectors``
would have created fresh ``core -> connectors`` edges — the largest debt in the
estate and the one contract that must not grow. Decoding an encrypted model
field is infrastructure, not ERP-specific, so it belongs beside the other
helpers lifted in bullet 4.

The audit log stays at its call site
------------------------------------
``handoff/tasks.py`` was the only one of the fifteen that logged the read for
ISO 27001. An ``audit=True`` flag here was the obvious way to keep it and the
wrong one: it would make ``infra`` import ``handoff``, so infrastructure would
depend on an application to satisfy a compliance control. The control stays
where it is owned — ``handoff`` logs, then calls this.
"""

from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger(__name__)

__all__ = ["parse_credentials"]


def parse_credentials(tenant_connector: Any) -> dict:
    """Decode ``auth_credentials`` into a dict. Never raises on bad content.

    Args:
        tenant_connector: anything exposing ``auth_credentials`` — a
            connection row or an access-point config row; both store the same
            encrypted JSON blob and both decode through here.

    Returns:
        A fresh dict. ``{}`` when the field is empty, unparseable, or holds
        valid JSON that is not an object.
    """
    raw = getattr(tenant_connector, "auth_credentials", None)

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
                # The owner is a connection row or an access-point config row — both carry the
                # same encrypted JSON field — so name the type rather than assume it.
                "Unparseable auth_credentials for %s %s: %s",
                type(tenant_connector).__name__,
                getattr(tenant_connector, "pk", "?"),
                exc,
            )
            return {}
        parsed = dict(decoded) if isinstance(decoded, dict) else {}
    else:
        # Covers None, "", whitespace, and anything that is neither dict nor
        # str. `core/onboarding/discovery.py` used to return None here, which
        # handed None to callers expecting a mapping.
        parsed = {}

    return parsed
