"""A cursor read for an ERP that can only say "changed at or after this moment" (0.13.0).

Many ERPs keep a time of change on each record and filter a list by it, but keep no
change counter across records and do not page in order of change. Their cursor read is
the same everywhere, so it is written once here:

* the cursor is ``modified:<UTC time>`` (the empty cursor is the start);
* the read is the connector's own read narrowed to records changed at or after that time;
* the next cursor is the latest time of change the read saw, **never later than when the
  read began less a margin**. The list is not paged in order of change, so a record on a
  page already read may change while a later page is read, and the ERP's clock may run
  behind the host's; holding the cursor back reads such a record again next time. A record
  read twice is harmless: a host keys records by ``source_ref``. A record missed is not.

A record that carries no time of change is read by every cursor read. A deletion is not
seen by a time filter: a connector that knows deleted records in another way yields their
tombstones itself.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Generator, Iterable
from typing import Any

#: How a cursor names a time of change.
PREFIX = "modified:"
#: How far an ERP's clock may be behind the host's, and how long a read's pages may span.
MARGIN = dt.timedelta(minutes=5)
_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


class NotThisCursor(ValueError):  # noqa: N818 — names what is wrong with the value
    """A cursor this helper did not make: a host passed another connector's, or an old format."""


def cursor_time(cursor: str) -> dt.datetime | None:
    """The time of change *cursor* names, in UTC; ``None`` for the empty cursor (the start)."""
    if not cursor:
        return None
    if not cursor.startswith(PREFIX):
        raise NotThisCursor(f"{cursor!r} is not a time cursor (it is written {PREFIX}<UTC time>)")
    try:
        return dt.datetime.strptime(cursor[len(PREFIX) :], _FORMAT).replace(tzinfo=dt.UTC)
    except ValueError:
        raise NotThisCursor(f"{cursor!r} is not a time cursor (it is written {PREFIX}<UTC time>)") from None


def cursor_at(when: dt.datetime) -> str:
    """The cursor that names *when* (a naive time is read as UTC), to the second."""
    aware = when if when.tzinfo else when.replace(tzinfo=dt.UTC)
    return PREFIX + aware.astimezone(dt.UTC).strftime(_FORMAT)


def changes_by_time(
    read: Callable[[dt.datetime | None], Iterable[Any]],
    cursor: str,
    changed_at: Callable[[Any], dt.datetime | None],
    *,
    now: Callable[[], dt.datetime],
    margin: dt.timedelta = MARGIN,
) -> Generator[Any, None, str]:
    """Yield what ``read(since)`` yields for the time *cursor* names, and answer the next cursor.

    *read* is the connector's own read, narrowed to records changed at or after *since*
    (``None``: the whole kind). *changed_at* answers a yielded item's time of change, or
    ``None`` when it carries none (it is yielded, and moves the cursor nowhere). *now* is the
    host's clock, asked once when the read begins.
    """
    since = cursor_time(cursor)
    began = now()
    began = began if began.tzinfo else began.replace(tzinfo=dt.UTC)
    ceiling = began - margin
    latest = since
    for item in read(since):
        changed = changed_at(item)
        if changed is not None:
            changed = changed if changed.tzinfo else changed.replace(tzinfo=dt.UTC)
            capped = min(changed, ceiling)
            if latest is None or capped > latest:
                latest = capped
        yield item
    if latest is None or (since is not None and latest <= since):
        return cursor
    return cursor_at(latest)


__all__ = ["MARGIN", "PREFIX", "NotThisCursor", "changes_by_time", "cursor_at", "cursor_time"]
