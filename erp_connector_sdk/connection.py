"""The stored connection a host hands a connector (#3975).

A connector that refreshes an OAuth token has to put the new token somewhere
that outlives the process, and the host is where connections are stored. So the
host hands the connector an object for the connection it is working on, and the
connector reads its credentials from it and saves them back.

On the platform this was written against, that object is a row of the host's
own database model, and connector modules named that model in their
annotations, which is the one thing a connector must not know. This protocol is
what those functions actually use, named here so that the dependency is on a
shape the SDK defines and any host can supply.

It is deliberately small, and it is not the end state: the fields are the ones
connectors touch today, and a narrower state interface is to replace
``save`` and ``refresh_from_db`` (see ``erp_connector_sdk.host`` for the ports
that already carry sync cursors, a refresh lock and refreshed credentials
without a connection object at all).
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class StoredConnection(Protocol):
    """One connection as its host stores it: an identity, credentials, and a way to persist them."""

    #: The host's identifier for this connection. Opaque to the connector.
    pk: Any
    id: Any

    #: The connection's credentials, as the host stores them: a JSON string or a
    #: mapping. Read it with ``erp_connector_sdk.toolkit.credentials.parse_credentials``.
    auth_credentials: Any

    #: The ERP's own identifier for the company, organisation or realm this connection is to.
    erp_tenant_id: Any

    #: When the credentials last changed. A connector sets it when it rotates a token.
    credential_rotated_at: Any

    def save(self, *args: Any, **kwargs: Any) -> Any:
        """Persist to the host's store. ``update_fields=[...]`` names the fields to write."""
        ...

    def refresh_from_db(self, *args: Any, **kwargs: Any) -> Any:
        """Re-read from the host's store, so a value another worker wrote is seen. ``fields=[...]`` narrows it."""
        ...


__all__ = ["StoredConnection"]
