"""Where a connection's cursor reads stand: kept through the host's cursor-store port.

A cursor read (``read_records(kind, cursor=...)``, 0.10.0) answers a
:class:`~erp_connector_sdk.records.RecordStream`. Its ``next_cursor`` is where the
next read of that kind starts, and it is the host's to keep, once it has dealt with
every record the read yielded. This module keeps it, in the connection's bag in
:func:`erp_connector_sdk.host.cursor_store`, beside whatever else the connection
keeps there, one key per kind::

    stream = adapter.read_records("voucher", cursor=books_cursor.stored(connection_id, "voucher"))
    for change in stream:
        ...  # deal with each record and tombstone
    books_cursor.commit(connection_id, stream)

A commit runs as one merge under the store's lock on the connection, and only moves
the cursor on from the position the read started at. Two reads of one connection
can overlap (a read can outlive its lock): the slower one, which started from the
same position, then finds the cursor already moved and commits nothing, so its
lower position never overwrites the faster read's higher one. A cursor is opaque
to everyone but the connector that made it, so "moved on from" is the only order
there is to check.

The bag is keyed ``books_cursor.<connector>.<kind>``: two connectors kept for one
connection id do not share a position.
"""

from __future__ import annotations

from typing import Any

from erp_connector_sdk.host import cursor_store
from erp_connector_sdk.records import FROM_THE_START, RecordStream

PREFIX = "books_cursor"


def key(kind: str, connector: str = "") -> str:
    """The key a *kind*'s cursor is kept under in a connection's bag."""
    return ".".join(part for part in (PREFIX, connector, kind) if part)


def stored(connection_id: str, kind: str, *, connector: str = "") -> str:
    """Where the next read of *kind* starts for *connection_id*: ``FROM_THE_START`` when none is kept."""
    held = cursor_store().read(str(connection_id)).get(key(kind, connector))
    return held if isinstance(held, str) else FROM_THE_START


def commit(connection_id: str, stream: RecordStream, *, connector: str = "") -> bool:
    """Keep *stream*'s ``next_cursor`` for *connection_id*, if no other read moved the cursor first.

    Call it after every record of *stream* has been dealt with; *stream* must be read to its
    end (``next_cursor`` raises otherwise). Answers ``True`` when the cursor now stands where
    the stream ended (also when it already did), ``False`` when another read had moved it on
    from where this one started, when the read stopped short of its end
    (``RecordStream.complete`` is false: nothing is stored), or the host does not know the
    connection.
    """
    target = stream.next_cursor
    if not stream.complete:
        return False  # the read stopped short: the next one starts where this one did
    name = key(stream.kind, connector)
    outcome: dict[str, bool] = {"kept": False}

    def merge(bag: dict[str, Any]) -> dict[str, Any] | None:
        held = bag.get(name)
        held = held if isinstance(held, str) else FROM_THE_START
        if held == target:
            outcome["kept"] = True
            return None
        if held != stream.cursor:
            return None
        outcome["kept"] = True
        return {**bag, name: target}

    answered = cursor_store().update(str(connection_id), merge)
    return answered is not None and outcome["kept"]


__all__ = ["PREFIX", "commit", "key", "stored"]
