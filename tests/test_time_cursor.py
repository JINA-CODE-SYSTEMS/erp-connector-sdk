"""toolkit.time_cursor: a cursor read for an ERP that filters by time of change only."""

from __future__ import annotations

import datetime as dt

import pytest

from erp_connector_sdk.toolkit.time_cursor import MARGIN, NotThisCursor, changes_by_time, cursor_at, cursor_time

NOW = dt.datetime(2026, 12, 9, 12, 0, tzinfo=dt.UTC)
ROWS = [
    {"id": "a", "changed": dt.datetime(2026, 12, 1, 9, 0, tzinfo=dt.UTC)},
    {"id": "b", "changed": dt.datetime(2026, 12, 5, 9, 0, tzinfo=dt.UTC)},
    {"id": "t", "changed": None},  # a row that carries no time of change
]


def _read(rows):
    asked = []

    def read(since):
        asked.append(since)
        return [r for r in rows if since is None or r["changed"] is None or r["changed"] >= since]

    return read, asked


def _run(read, cursor, now=NOW):
    stream = changes_by_time(read, cursor, lambda r: r["changed"], now=lambda: now)
    seen = []
    while True:
        try:
            seen.append(next(stream)["id"])
        except StopIteration as stop:
            return seen, stop.value


def test_the_first_read_is_whole_and_ends_on_the_latest_change():
    read, asked = _read(ROWS)
    seen, after = _run(read, "")
    assert seen == ["a", "b", "t"] and asked == [None]
    assert after == "modified:2026-12-05T09:00:00Z" and cursor_time(after) == ROWS[1]["changed"]


def test_a_record_changed_between_two_reads_is_read_again_by_the_second():
    read, _ = _read(ROWS)
    _, after = _run(read, "")
    changed = [*ROWS, {"id": "a2", "changed": dt.datetime(2026, 12, 8, 10, 0, tzinfo=dt.UTC)}]
    read, asked = _read(changed)
    seen, later = _run(read, after)
    assert asked == [ROWS[1]["changed"]]
    assert seen == ["b", "t", "a2"], "the last one again (at or after), the new change, and the untimed row"
    assert later == "modified:2026-12-08T10:00:00Z"


def test_the_cursor_is_held_back_to_the_read_s_start_less_the_margin():
    late = [{"id": "x", "changed": NOW + dt.timedelta(minutes=1)}]  # the ERP's clock runs ahead, or a page was late
    read, _ = _read(late)
    _, after = _run(read, "")
    assert cursor_time(after) == NOW - MARGIN


def test_nothing_changed_keeps_the_cursor_and_a_foreign_cursor_is_refused():
    read, _ = _read([])
    assert _run(read, "modified:2026-12-05T09:00:00Z") == ([], "modified:2026-12-05T09:00:00Z")
    assert _run(read, "") == ([], "")
    for wrong in ("alterid:12", "modified:yesterday"):
        with pytest.raises(NotThisCursor):
            cursor_time(wrong)
    assert cursor_at(dt.datetime(2026, 1, 2, 3, 4, 5)) == "modified:2026-01-02T03:04:05Z", "naive is UTC"
