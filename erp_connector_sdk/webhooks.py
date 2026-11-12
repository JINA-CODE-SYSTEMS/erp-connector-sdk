"""What a connector supplies to receive its ERP's webhooks (#2689, #3975).

A host receives every ERP webhook at one address and asks the connector three
things: is this delivery really from the ERP, what does it name, and does the
ERP insist on a handshake first. A connector answers with a
:class:`WebhookReceiver` and names it in its manifest's ``webhook_receiver``.
How the address is served, and how a delivery becomes work, are the host's.

What a receiver may and may not do
----------------------------------
* ``verify`` decides whether the delivery really came from the ERP, from the
  connection's own stored secret. It compares in constant time
  (:func:`secrets_match`) and answers ``False`` when the connection has no
  secret: a connection id in an address is not a credential.
* ``parse`` reads the body **as a hint only**. It may name document ids to
  fetch again; it never hands a field of the body onward. When it cannot trust
  an id it asks for an early poll instead.
* ``handshake`` is optional, for an ERP that confirms a callback address before
  it delivers to it. It answers ``None`` for a request that is not a handshake.
"""

from __future__ import annotations

import hmac
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from erp_connector_sdk import host
from erp_connector_sdk.connection import StoredConnection
from erp_connector_sdk.toolkit.credentials import parse_credentials


@dataclass(frozen=True)
class InboundWebhook:
    """The parts of an HTTP delivery a receiver may look at."""

    body: bytes
    data: Mapping[str, Any]
    headers: Mapping[str, str]
    query: Mapping[str, str]


@dataclass(frozen=True)
class Delivery:
    """What a verified delivery asks for.

    ``document_ids`` are fetched again by id, the normal way. ``poll`` asks for
    an early poll of the whole connection, for an ERP whose delivery names
    nothing that can be trusted. ``ignored`` is a plain sentence saying why
    nothing was done, for a delivery that is acknowledged and dropped.
    """

    document_ids: tuple[str, ...] = ()
    poll: bool = False
    ignored: str = ""


@dataclass(frozen=True)
class Handshake:
    """The outcome of an ERP's callback-confirmation request."""

    completed: bool
    detail: str


@dataclass(frozen=True)
class WebhookReceiver:
    verify: Callable[[StoredConnection, InboundWebhook], bool]
    parse: Callable[[InboundWebhook], Delivery]
    handshake: Callable[[StoredConnection, InboundWebhook], Handshake | None] | None = field(default=None)


# ── helpers a receiver can share ─────────────────────────


def stored_secret(connection: StoredConnection, key: str) -> str:
    """The secret *key* from the connection's stored credentials, or ``""``."""
    return str(parse_credentials(connection).get(key) or "").strip()


def store_secret(connection: StoredConnection, key: str, value: str) -> None:
    """Keep the secret *key* in the connection's stored credentials.

    The host sets the one value and keeps the rest
    (:func:`erp_connector_sdk.host.keep_credential`): the same set holds the
    ERP's tokens, which may have been refreshed since *connection* was read, so
    writing this object's own copy back would undo that. *connection* then
    carries the set as the host holds it. With no host the value is kept on the
    object alone.
    """
    kept = host.keep_credential(str(connection.pk), key, value)
    if kept is None:
        kept = parse_credentials(connection)
        kept[key] = value
    connection.auth_credentials = json.dumps(kept)


def secrets_match(provided: str, expected: str) -> bool:
    """Constant-time comparison that is ``False`` whenever either side is empty."""
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


__all__ = [
    "Delivery",
    "Handshake",
    "InboundWebhook",
    "WebhookReceiver",
    "secrets_match",
    "store_secret",
    "stored_secret",
]
