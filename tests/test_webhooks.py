"""The webhook receiver's types and secret helpers (#3975)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from erp_connector_sdk import host
from erp_connector_sdk.connection import StoredConnection
from erp_connector_sdk.webhooks import (
    Delivery,
    Handshake,
    InboundWebhook,
    WebhookReceiver,
    secrets_match,
    store_secret,
    stored_secret,
)


@pytest.fixture(autouse=True)
def _no_host():
    setter = host._credential_setter
    host.reset_credential_setter()
    try:
        yield
    finally:
        host.install_credential_setter(setter)


def _connection(**credentials) -> SimpleNamespace:
    return SimpleNamespace(
        pk="conn-1",
        id="conn-1",
        auth_credentials=json.dumps(credentials),
        erp_tenant_id="acct-1",
        credential_rotated_at=None,
        save=lambda *a, **k: None,
        refresh_from_db=lambda *a, **k: None,
    )


def test_an_empty_secret_never_matches():
    assert secrets_match("s3cret", "s3cret") is True
    assert secrets_match("s3cret", "s3cret ") is False
    assert secrets_match("sécret", "sécret") is True  # compared as bytes: not ASCII-only
    # A connection with no secret refuses every delivery, including one that sends none.
    for provided, expected in (("", ""), ("s3cret", ""), ("", "s3cret")):
        assert secrets_match(provided, expected) is False

    connection = _connection(webhook_secret="  s3cret  ", other=None)
    assert stored_secret(connection, "webhook_secret") == "s3cret"
    assert stored_secret(connection, "other") == "" and stored_secret(connection, "missing") == ""
    assert secrets_match("s3cret", stored_secret(connection, "webhook_secret")) is True
    assert secrets_match("", stored_secret(connection, "missing")) is False


def test_storing_a_secret_goes_through_the_host():
    # No host: nothing to store it in, so it is kept on the object, beside what was there.
    connection = _connection(access_token="old")
    assert isinstance(connection, StoredConnection)
    store_secret(connection, "webhook_secret", "minted")
    assert json.loads(connection.auth_credentials) == {"access_token": "old", "webhook_secret": "minted"}
    assert stored_secret(connection, "webhook_secret") == "minted"

    # A host: it is handed one name and one value, never the caller's whole (possibly stale) set,
    # and the object then carries the set as the host holds it.
    asked: list[tuple[str, str, str]] = []

    def setter(connection_id, name, value):
        asked.append((connection_id, name, value))
        return {"access_token": "refreshed meanwhile", name: value}

    host.install_credential_setter(setter)
    host.install_credential_setter(setter)  # installing twice changes nothing
    stale = _connection(access_token="old")
    store_secret(stale, "webhook_secret", "minted")
    assert asked == [("conn-1", "webhook_secret", "minted")]
    assert json.loads(stale.auth_credentials) == {"access_token": "refreshed meanwhile", "webhook_secret": "minted"}

    # A host that does not know the connection stored nothing; the object still has the value.
    host.install_credential_setter(lambda *_: None)
    unknown = _connection()
    store_secret(unknown, "webhook_secret", "minted")
    assert stored_secret(unknown, "webhook_secret") == "minted"

    host.reset_credential_setter()
    assert host.keep_credential("conn-1", "webhook_secret", "x") is None


def test_a_receiver_is_three_answers_and_the_handshake_is_optional():
    delivery = InboundWebhook(body=b"{}", data={}, headers={"X-Sig": "abc"}, query={"token": "s3cret"})
    receiver = WebhookReceiver(
        verify=lambda connection, d: secrets_match(d.query["token"], stored_secret(connection, "webhook_secret")),
        parse=lambda d: Delivery(document_ids=("INV-1",)),
    )
    assert receiver.handshake is None
    assert receiver.verify(_connection(webhook_secret="s3cret"), delivery) is True
    assert receiver.verify(_connection(), delivery) is False
    assert receiver.parse(delivery) == Delivery(document_ids=("INV-1",), poll=False, ignored="")
    assert Delivery() == Delivery(document_ids=(), poll=False, ignored="")
    assert Handshake(completed=True, detail="confirmed").completed is True
    with pytest.raises(AttributeError):
        delivery.body = b"changed"
