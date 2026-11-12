"""#3975 — the stored connection a host hands a connector is a shape the SDK defines.

Connector modules annotated the connection object they are handed with the
platform's own model. They annotate with ``StoredConnection`` now, so a host that
is not that platform can hand over any object with the same few members.
"""

from __future__ import annotations

import json

from erp_connector_sdk.connection import StoredConnection
from erp_connector_sdk.toolkit.credentials import parse_credentials


class _Connection:
    """A host's connection that is not a database row: a plain object with the protocol's members."""

    def __init__(self) -> None:
        self.pk = self.id = "conn-1"
        self.auth_credentials = json.dumps({"access_token": "old", "refresh_token": "r1"})
        self.erp_tenant_id = "company-9"
        self.credential_rotated_at = None
        self.saved: list[list[str] | None] = []
        self.refreshed: list[list[str] | None] = []

    def save(self, *args: object, **kwargs: object) -> None:
        self.saved.append(kwargs.get("update_fields"))  # type: ignore[arg-type]

    def refresh_from_db(self, *args: object, **kwargs: object) -> None:
        self.refreshed.append(kwargs.get("fields"))  # type: ignore[arg-type]


def test_a_plain_object_with_the_protocols_members_is_a_stored_connection():
    connection = _Connection()
    assert isinstance(connection, StoredConnection)
    assert not isinstance(object(), StoredConnection), "an object with none of the members is not one"

    # What a connector does with it: read the credentials, rotate them, save the named fields.
    credentials = parse_credentials(connection)
    assert credentials["access_token"] == "old"
    connection.auth_credentials = json.dumps({**credentials, "access_token": "new"})
    connection.credential_rotated_at = "2026-11-12T00:00:00+00:00"
    connection.save(update_fields=["auth_credentials", "credential_rotated_at"])
    connection.refresh_from_db(fields=["auth_credentials"])
    assert connection.saved == [["auth_credentials", "credential_rotated_at"]]
    assert connection.refreshed == [["auth_credentials"]]


def test_the_protocol_names_only_what_connectors_use():
    """It stays small: a member added here is a new thing every host must supply."""
    members = {name for name in vars(StoredConnection) if not name.startswith("_")} | set(
        getattr(StoredConnection, "__annotations__", {})
    )
    assert members == {
        "pk",
        "id",
        "auth_credentials",
        "erp_tenant_id",
        "credential_rotated_at",
        "save",
        "refresh_from_db",
    }
