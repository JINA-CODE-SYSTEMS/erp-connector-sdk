"""The purchase side (0.10.0): cursor reads and tombstones, bank accounts, record statuses and totals.

Each capability in process, through the conformance gate, and across the wire to a
far side that speaks 1.3 and to one that speaks only 1.2.
"""

from __future__ import annotations

import datetime as dt
import logging
import warnings
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from erp_connector_sdk import books_cursor
from erp_connector_sdk.adapter import BaseERPAdapter, check_totals_request
from erp_connector_sdk.agent_protocol import ADDED_IN
from erp_connector_sdk.capabilities import (
    BOOKS_CURSOR,
    BOOKS_READ,
    BOOKS_TOMBSTONES,
    BOOKS_TOTALS,
    FETCH,
    NORMALISE,
    RECORD_STATUS_WB,
)
from erp_connector_sdk.conformance.examples import EXAMPLES, example, example_data
from erp_connector_sdk.conformance.gate import ALL_CHECK_IDS, BASELINE, CHECK_DESCRIPTIONS, GateHost, check_connector
from erp_connector_sdk.host import reset_cursor_store
from erp_connector_sdk.records import (
    FROM_THE_START,
    REFUSED_BY_ERP,
    REFUSED_CHANGED,
    REFUSED_UNSUPPORTED_KIND,
    SUPPLIER,
    VOUCHER,
    BankAccount,
    NotTypeable,
    Period,
    RawRecord,
    RecordStatus,
    RecordStream,
    RecordTombstone,
    RecordTotal,
    SupplierRecord,
    UnsupportedRecordKind,
    VoucherRecord,
    WriteKey,
    WriteResult,
    last_four,
    parse_record,
)
from erp_connector_sdk.remote import RemoteAdapter, remote_adapter_class, result_or_raise
from erp_connector_sdk.serve import CommandAnswerer, describe_adapter
from erp_connector_sdk.types import StatusPayload
from erp_connector_sdk.wire import CommandResult, ReadTotalsResponse, dump
from tests.test_conformance import _registry, _Stub

AT = datetime(2026, 12, 1, 6, 30, tzinfo=UTC)
NOVEMBER = Period(start=dt.date(2026, 11, 1), end=dt.date(2026, 11, 30))
IBAN = "XX12EXMP00000000001234"


def _raw(erp_id: str, *, state: str = "open", kind: str = VOUCHER) -> RawRecord:
    return RawRecord(kind=kind, source_connector="buyly", erp_id=erp_id, data={"state": state}, fetched_at=AT)


class BuylyAdapter(_Stub):
    """A made-up ERP whose vouchers carry a change counter, as a cursor read needs."""

    connector_type = "buyly"
    capabilities = (FETCH, NORMALISE, BOOKS_READ, BOOKS_CURSOR, BOOKS_TOMBSTONES, RECORD_STATUS_WB, BOOKS_TOTALS)
    books_read_kinds = frozenset({VOUCHER, SUPPLIER})
    record_status_kinds = frozenset({VOUCHER, SUPPLIER})
    books_totals_kinds = frozenset({"purchase"})
    from erp_connector_sdk.records import ControlFacts

    books_control_facts = ControlFacts()
    del ControlFacts

    def __init__(self) -> None:
        # (change counter, erp id, state); a deletion keeps only its id.
        self.changes: list[tuple[int, str, str]] = [
            (3, "bill-1", "open"),
            (5, "bill-2", "cancelled"),
            (8, "bill-3", "open"),
            (9, "bill-0", "deleted"),
        ]
        self.statuses: list[tuple[str, str, RecordStatus]] = []

    def read_records(self, kind, *, since=None, cursor=None):
        if cursor is None:
            return (_raw(erp_id, state=state) for _, erp_id, state in self.changes if state != "deleted")
        return self._changes(kind, int(cursor or 0))

    def _changes(self, kind, after):
        high = after
        for counter, erp_id, state in self.changes:
            if counter <= after:
                continue
            high = max(high, counter)
            if state == "deleted":
                yield RecordTombstone(kind=kind, source_ref=erp_id, reason="deleted", seen_at=AT, revision=str(counter))
            else:
                yield _raw(erp_id, state=state, kind=kind)
        return str(high)

    def tombstone_for(self, record):
        if record.data.get("state") == "cancelled":
            return RecordTombstone(kind=record.kind, source_ref=record.erp_id, reason="cancelled", seen_at=AT)
        return None

    def typed_record(self, record):
        raise NotTypeable(record, "not typed in this test")

    def write_record_status(self, kind, source_ref, status, *, expected_revision=None):
        counters = {erp_id: counter for counter, erp_id, _ in self.changes}
        counters.setdefault("supp-7", 1)
        if source_ref not in counters:
            return WriteResult.refused(REFUSED_BY_ERP, "no such record")
        if expected_revision is not None and expected_revision != str(counters[source_ref]):
            return WriteResult.changed(str(counters[source_ref]), expected_revision)
        self.statuses.append((kind, source_ref, status))
        return WriteResult.written(source_ref, created=False, revision=str(counters[source_ref]))

    def read_totals(self, kind, period, group_by="party"):
        check_totals_request(self, kind, group_by)
        return list(example("totals_reply").totals)


# ── bank accounts: whole in the record, the last four elsewhere ──


def test_a_bank_account_is_whole_in_the_record_and_masked_everywhere_else(caplog):
    account = BankAccount(holder="Northwind Traders", institution="Example Bank", iban="XX12 EXMP 0000 0000 0012 34")
    assert account.iban == IBAN, "spaces removed, nothing else changed"
    assert account.model_dump()["iban"] == IBAN, "the typed record carries the whole number"
    for shown in (repr(account), str(account), account.masked()):
        assert IBAN not in shown and "****1234" in shown
    supplier = SupplierRecord(source_ref="supp-7", name="Northwind Traders", bank_accounts=[account])
    assert IBAN not in repr(supplier) and IBAN not in str(supplier)
    with caplog.at_level(logging.INFO):
        logging.getLogger("test").info("paying %s", supplier)
    assert IBAN not in caplog.text
    assert (last_four(""), last_four("1234"), last_four(" 12 345 ")) == ("", "****", "****2345")


def test_an_error_about_a_bank_account_never_holds_its_number():
    with pytest.raises(ValidationError) as bad_account:
        BankAccount(iban=IBAN, holder=["not", "a", "name"])  # type: ignore[arg-type]
    with pytest.raises(ValidationError) as bad_supplier:
        SupplierRecord(source_ref="s", name="", bank_accounts=[{"iban": IBAN}])
    with pytest.raises(ValidationError) as bad_voucher:
        VoucherRecord(
            source_ref="v",
            voucher_type="payment",
            date=dt.date(2026, 11, 1),
            postings=[],
            payee_account={"iban": IBAN, "country": 7},
        )
    for refused in (bad_account, bad_supplier, bad_voucher):
        assert IBAN not in str(refused.value)
    with pytest.raises(ValidationError, match="iban or an account_number"):
        BankAccount(holder="Northwind Traders")


def test_header_totals_are_optional_and_never_worked_out():
    bill = example("purchase_bill")
    assert (bill.net_amount, bill.tax_amount, bill.gross_amount) == (
        Decimal("365.00"),
        Decimal("73.00"),
        Decimal("438.00"),
    )
    assert sum(line.amount for line in bill.lines) == bill.net_amount, "a line's amount is net of tax"
    stated_nothing = bill.model_copy(update={"net_amount": None, "tax_amount": None, "gross_amount": None})
    assert parse_record(dump(stated_nothing)).gross_amount is None


# ── the conformance examples ──────────────────────────────


@pytest.mark.parametrize("name", EXAMPLES)
def test_each_example_is_the_sdks_own_shape_and_survives_the_wire(name):
    built = example(name)
    assert dump(built) == type(built).model_validate(dump(built)).model_dump(mode="json")
    data = example_data(name)
    if name == "supplier_with_two_bank_accounts":
        assert [a.source_ref for a in built.bank_accounts] == ["bank-7-1", "bank-7-2"]
        assert built.bank_accounts[0].iban and built.bank_accounts[1].account_number
    if name == "payment_with_payee_account":
        assert built.voucher_type == "payment" and built.payee_account.iban == data["payee_account"]["iban"]
    if name == "tombstone":
        assert (built.kind, built.reason) == ("voucher", "cancelled")
    if name == "totals_reply":
        assert isinstance(built, ReadTotalsResponse) and len(built.totals) == 2
    with pytest.raises(LookupError):
        example_data("no_such_example")


def test_shapes_refuse_what_they_cannot_be():
    with pytest.raises(ValidationError):
        RecordTombstone(kind="voucher", source_ref="b", reason="archived", seen_at=AT)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        RecordTombstone(kind="invoice", source_ref="b", reason="deleted", seen_at=AT)
    with pytest.raises(ValidationError, match="ends on or after"):
        Period(start=dt.date(2026, 11, 2), end=dt.date(2026, 11, 1))
    with pytest.raises(ValidationError, match="net or its gross"):
        RecordTotal(kind="purchase", party="s", period=NOVEMBER, count=1)
    with pytest.raises(ValidationError, match="voucher type"):
        RecordTotal(kind="supplier", party="s", period=NOVEMBER, gross=Decimal(1))
    assert StatusPayload(status_code="x", timestamp=AT).link == "", "an older host's payload needs no link"


# ── cursor reads and tombstones, in process ───────────────


def test_a_cursor_read_yields_changes_and_tombstones_then_the_next_cursor():
    adapter = BuylyAdapter()
    stream = adapter.read_records(VOUCHER, cursor=FROM_THE_START)
    assert isinstance(stream, RecordStream) and stream.cursor == FROM_THE_START
    with pytest.raises(RuntimeError, match="to its end"):
        _ = stream.next_cursor
    changes = list(stream)
    assert [(type(c).__name__, getattr(c, "erp_id", None) or c.source_ref) for c in changes] == [
        ("RawRecord", "bill-1"),
        ("RecordTombstone", "bill-2"),
        ("RawRecord", "bill-3"),
        ("RecordTombstone", "bill-0"),
    ]
    assert [c.reason for c in changes if isinstance(c, RecordTombstone)] == ["cancelled", "deleted"]
    assert stream.next_cursor == "9"
    assert [_ref(c) for c in adapter.read_records(VOUCHER, cursor="5")] == ["bill-3", "bill-0"]

    # Without a cursor, records only, as before 0.10.0: a cancelled one is typed and refused as ever.
    plain = list(adapter.read_records(VOUCHER))
    assert all(isinstance(r, RawRecord) for r in plain) and len(plain) == 3
    assert [type(o).__name__ for o in adapter.typed_records(changes)] == [
        "NotTypeable",
        "RecordTombstone",
        "NotTypeable",
        "RecordTombstone",
    ]


def _ref(change: RawRecord | RecordTombstone) -> str:
    return change.erp_id if isinstance(change, RawRecord) else change.source_ref


def test_a_stream_that_names_no_next_cursor_stays_where_it_was():
    stream = RecordStream(VOUCHER, "41", [_raw("bill-1")])
    assert [r.erp_id for r in stream] == ["bill-1"] and stream.next_cursor == "41"
    assert list(stream) == [], "read once"


def test_since_warns_and_a_cursor_read_takes_no_since():
    adapter = BuylyAdapter()
    with pytest.warns(DeprecationWarning, match=r"removed in 0\.12\.0") as warned:
        list(adapter.read_records(VOUCHER, since=AT))
    assert warned[0].filename == __file__, "the warning points at the caller's line"
    with pytest.raises(TypeError, match="not both"):
        adapter.read_records(VOUCHER, since=AT, cursor="")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        list(adapter.read_records(VOUCHER))
        list(adapter.read_records(VOUCHER, cursor=""))


class _OldBooks(_Stub):
    """A whole-books connector written for 0.9: no cursor, and it reads ``since``."""

    connector_type = "oldbooks"

    def read_records(self, kind, *, since=None):
        self.since = since
        yield _raw("bill-1")


class _OwnKeyword(_Stub):
    """A connector whose read takes a keyword of its own, as one that resumes a paused read does."""

    connector_type = "ownkeyword"

    def read_records(self, kind, *, since=None, cursor=None, resume=None):
        self.resume = resume
        return iter([_raw("bill-1")]) if cursor is None else self._from(cursor)

    def _from(self, cursor):
        yield _raw("bill-2")
        return cursor + "!"


def test_a_connector_s_own_keyword_still_reaches_it():
    adapter = _OwnKeyword()
    assert [r.erp_id for r in adapter.read_records(VOUCHER, resume={"step": "x"})] == ["bill-1"]
    assert adapter.resume == {"step": "x"}
    stream = adapter.read_records(VOUCHER, cursor="7", resume={"step": "y"})
    assert [r.erp_id for r in stream] == ["bill-2"] and stream.next_cursor == "7!" and adapter.resume == {"step": "y"}


def test_a_connector_without_a_cursor_is_asked_as_before_and_refuses_a_cursor():
    adapter = _OldBooks()
    with pytest.warns(DeprecationWarning):
        assert [r.erp_id for r in adapter.read_records(VOUCHER, since=AT)] == ["bill-1"]
    assert adapter.since == AT, "since still reaches it for one more minor release"
    with pytest.raises(UnsupportedRecordKind, match="read from a cursor"):
        adapter.read_records(VOUCHER, cursor="")


# ── the cursor kept through the host's port ──────────────


@pytest.fixture
def fresh_cursors():
    reset_cursor_store()
    yield
    reset_cursor_store()


def _read_to_the_end(stream: RecordStream) -> RecordStream:
    list(stream)
    return stream


def test_the_cursor_is_kept_per_connection_and_never_moved_back(fresh_cursors):
    adapter = BuylyAdapter()
    assert books_cursor.stored("conn-1", VOUCHER) == FROM_THE_START
    first = _read_to_the_end(adapter.read_records(VOUCHER, cursor=books_cursor.stored("conn-1", VOUCHER)))
    # A second read starts from the same place while the first is still being dealt with.
    overlapping = _read_to_the_end(adapter.read_records(VOUCHER, cursor=books_cursor.stored("conn-1", VOUCHER)))
    adapter.changes.append((12, "bill-4", "open"))
    assert books_cursor.commit("conn-1", first) is True
    assert books_cursor.stored("conn-1", VOUCHER) == "9"
    assert books_cursor.commit("conn-1", first) is True, "committing again changes nothing and says so"

    after = _read_to_the_end(adapter.read_records(VOUCHER, cursor="9"))
    assert books_cursor.commit("conn-1", after) is True and books_cursor.stored("conn-1", VOUCHER) == "12"
    stale = RecordStream(VOUCHER, FROM_THE_START, iter(()))
    _read_to_the_end(stale)
    assert books_cursor.commit("conn-1", stale) is False, "a read from an old position commits nothing"
    assert books_cursor.commit("conn-1", overlapping) is False
    assert books_cursor.stored("conn-1", VOUCHER) == "12"
    assert books_cursor.stored("conn-2", VOUCHER) == FROM_THE_START, "another connection has its own"
    with pytest.raises(RuntimeError):
        books_cursor.commit("conn-1", adapter.read_records(VOUCHER, cursor="12"))
    assert books_cursor.key(VOUCHER, "buyly") == "books_cursor.buyly.voucher"


# ── statuses and totals, in process ───────────────────────


def test_a_status_and_totals_are_answered_by_the_connector():
    adapter = BuylyAdapter()
    status = RecordStatus(
        code="checked", label="Checked: matches the bank", link="https://host.example.test/r/1", at=AT
    )
    assert adapter.writes_record_status(SUPPLIER) and not adapter.writes_record_status("item")
    written = adapter.write_record_status(SUPPLIER, "supp-7", status)
    assert written.ok and written.erp_id == "supp-7" and not written.created and written.revision == "1"
    assert adapter.statuses == [(SUPPLIER, "supp-7", status)]
    assert status.severity == "info", "a status says how much it matters; info unless the host says"
    # A host that saw revision 3 of bill-1 writes over revision 3 only.
    assert adapter.write_record_status(VOUCHER, "bill-1", status, expected_revision="3").ok
    stale = adapter.write_record_status(VOUCHER, "bill-1", status, expected_revision="2")
    assert not stale.ok and stale.reason == REFUSED_CHANGED and "'3'" in stale.detail
    missing = adapter.write_record_status(VOUCHER, "bill-404", status)
    assert not missing.ok and missing.reason == REFUSED_BY_ERP
    assert adapter.totals_kinds() == frozenset({"purchase"})
    totals = adapter.read_totals("purchase", NOVEMBER)
    assert [(t.party, t.count, t.gross) for t in totals] == [
        ("supp-7", 3, Decimal("1314.00")),
        ("supp-12", 1, Decimal("80.00")),
    ]
    with pytest.raises(UnsupportedRecordKind):
        adapter.read_totals("sales", NOVEMBER)
    with pytest.raises(ValueError, match="grouped by"):
        adapter.read_totals("purchase", NOVEMBER, group_by="month")

    base = _Stub()
    refused = base.write_record_status(SUPPLIER, "s", status)
    assert not refused.ok and refused.reason == REFUSED_UNSUPPORTED_KIND
    with pytest.raises(UnsupportedRecordKind):
        base.read_totals("purchase", NOVEMBER)
    assert base.tombstone_for(_raw("x")) is None and base.totals_kinds() == frozenset()


# ── the gate: each flag with its method, both ways ────────


def _gate(adapter: type) -> dict[str, tuple[bool, str]]:
    report = check_connector(GateHost(_registry(adapter)), adapter.connector_type)
    return {r.id: (r.passed, r.detail) for r in report.results if r.level == BASELINE or r.id == "books_tombstones"}


_NEW_CHECKS = ("books_cursor", "books_tombstones", "record_status_writeback", "books_totals")


def test_each_purchase_side_flag_travels_with_its_method():
    assert set(_NEW_CHECKS) <= set(ALL_CHECK_IDS) <= set(CHECK_DESCRIPTIONS)
    passed = _gate(BuylyAdapter)
    assert all(passed[c][0] for c in _NEW_CHECKS), passed
    assert all(_gate(_Stub)[c][0] for c in _NEW_CHECKS), "a connector with none of it passes"

    def without(flag: str, **attrs: Any) -> type:
        caps = tuple(c for c in BuylyAdapter.capabilities if c != flag)
        return type("Without" + flag.title().replace("_", ""), (BuylyAdapter,), {"capabilities": caps, **attrs})

    def method_only(name: str, method: Any) -> type:
        return type("Only" + name.title().replace("_", ""), (_Stub,), {name: method})

    # A declared flag with no method behind it.
    cases = {
        "books_cursor": type("NoCursor", (_OldBooks,), {"capabilities": (FETCH, NORMALISE, BOOKS_READ, BOOKS_CURSOR)}),
        "books_tombstones": type("NoTombstones", (_Stub,), {"capabilities": (FETCH, NORMALISE, BOOKS_TOMBSTONES)}),
        "record_status_writeback": type("NoStatus", (_Stub,), {"capabilities": (FETCH, NORMALISE, RECORD_STATUS_WB)}),
        "books_totals": type("NoTotals", (_Stub,), {"capabilities": (FETCH, NORMALISE, BOOKS_TOTALS)}),
    }
    for check, adapter in cases.items():
        assert not _gate(adapter)[check][0], check
    # A method with no flag in front of it.
    reverse = {
        "books_cursor": without(BOOKS_CURSOR, capabilities=(FETCH, NORMALISE, BOOKS_READ)),
        "books_tombstones": method_only("tombstone_for", lambda self, record: None),
        "record_status_writeback": without(RECORD_STATUS_WB),
        "books_totals": without(BOOKS_TOTALS),
    }
    for check, adapter in reverse.items():
        ok, detail = _gate(adapter)[check]
        assert not ok and "declared=False" in detail, (check, detail)
    # Tombstones answer for a read (0.9.0), with a cursor or without; a cursor only on a read.
    assert _gate(without(BOOKS_CURSOR))["books_tombstones"][0]
    no_read = type("CursorNoRead", (BuylyAdapter,), {"capabilities": (FETCH, NORMALISE, BOOKS_CURSOR)})
    assert "without BOOKS_READ" in _gate(no_read)["books_cursor"][1]
    # Status kinds are kinds of the books; totals kinds are voucher types.
    wrong = type("WrongKinds", (BuylyAdapter,), {"record_status_kinds": frozenset({"invoice"})})
    assert "unknown kinds" in _gate(wrong)["record_status_writeback"][1]
    wrong = type("WrongTotals", (BuylyAdapter,), {"books_totals_kinds": frozenset({SUPPLIER})})
    assert "unknown kinds" in _gate(wrong)["books_totals"][1]


# ── across the wire: 1.3, and a far side that speaks only 1.2 ──


def _commander(far: BaseERPAdapter, *, speaks: str = "1.3", sent: list[str] | None = None):
    """The far side's own CommandAnswerer over *far*; one that *speaks* 1.2 knows none of 1.3's commands."""
    answerer = CommandAnswerer()
    newer = {str(c) for c in ADDED_IN["1.3"]}

    def commander(agent_id, command, payload, timeout):
        if sent is not None:
            sent.append(str(command))
        if speaks == "1.2" and str(command) in newer:
            answer = CommandResult.unsupported(str(command))  # what a 1.2 CommandAnswerer answers
        else:
            answer = answerer.answer(
                far, command, payload, caller="loopback", description=lambda: describe_adapter("buyly", far)
            )
        return result_or_raise(command, answer)

    return commander


def _remote(commander) -> RemoteAdapter:
    adapter = remote_adapter_class("buyly", commander=commander)()
    adapter.authenticate({}, connection_id="host-connection-1")
    return adapter


def test_a_cursor_read_crosses_the_wire_in_pages_in_order():
    far = BuylyAdapter()
    far.changes += [(10 + i, f"bill-x{i}", "cancelled" if i % 3 == 0 else "open") for i in range(7)]
    sent: list[str] = []
    adapter = _remote(_commander(far, sent=sent))
    adapter.page_size = 3
    remote = adapter.read_records(VOUCHER, cursor="")
    local = far.read_records(VOUCHER, cursor="")
    assert list(remote) == list(local), "records and tombstones, in the order the far side read them"
    assert remote.next_cursor == local.next_cursor == "16"
    assert sent.count("read_record_changes") == 4 and "read_records" not in sent
    assert adapter.reads_changes(VOUCHER) and not adapter.reads_changes("item")
    assert [type(o).__name__ for o in adapter.typed_records(list(adapter.read_records(VOUCHER, cursor="12")))] == [
        "RecordTombstone",
        "NotTypeable",
        "NotTypeable",
        "RecordTombstone",
    ], "typed by the far side, the tombstones never sent"


def test_a_status_and_totals_cross_the_wire():
    far = BuylyAdapter()
    adapter = _remote(_commander(far))
    status = RecordStatus(
        code="checked", label="Checked", detail="3 of 3 lines", link="https://h.example.test", at=AT, severity="warning"
    )
    written = adapter.write_record_status(VOUCHER, "bill-1", status, expected_revision="3")
    assert written.ok and written.revision == "3"
    assert far.statuses == [(VOUCHER, "bill-1", status)], "the severity crosses too"
    stale = adapter.write_record_status(VOUCHER, "bill-1", status, expected_revision="1")
    assert stale.reason == REFUSED_CHANGED and len(far.statuses) == 1
    assert adapter.writes_record_status(SUPPLIER) and adapter.totals_kinds() == frozenset({"purchase"})
    assert adapter.read_totals("purchase", NOVEMBER) == far.read_totals("purchase", NOVEMBER)
    with pytest.raises(UnsupportedRecordKind) as refused:
        adapter.read_totals("sales", NOVEMBER)
    assert refused.value.direction == "total"


def test_a_far_side_that_speaks_1_2_answers_unsupported_never_a_wrong_success(caplog):
    far = BuylyAdapter()
    sent: list[str] = []
    adapter = _remote(_commander(far, speaks="1.2", sent=sent))
    with pytest.raises(UnsupportedRecordKind, match=r"older than protocol 1\.3"):
        adapter.read_records(VOUCHER, cursor="")
    assert "read_records" not in sent, "never a whole read passed off as the changes"
    status = RecordStatus(code="checked", at=AT)
    with caplog.at_level(logging.WARNING):
        refused = adapter.write_record_status(VOUCHER, "bill-1", status)
        assert not refused.ok and refused.reason == REFUSED_UNSUPPORTED_KIND
    assert far.statuses == [] and "older than protocol 1.3" in caplog.text
    with pytest.raises(UnsupportedRecordKind, match=r"older than protocol 1\.3"):
        adapter.read_totals("purchase", NOVEMBER)
    # What it did know still works.
    assert len(list(adapter.read_records(VOUCHER))) == 3


def test_a_page_token_of_one_kind_of_read_does_not_continue_the_other():
    far = BuylyAdapter()
    answerer = CommandAnswerer()
    first = answerer.answer(far, "read_record_changes", {"kind": VOUCHER, "cursor": "", "page_size": 1}, caller="c")
    token = first.result["next_page_token"]
    assert token and first.result["next_cursor"] is None
    wrong = answerer.answer(far, "read_records", {"kind": VOUCHER, "page_token": token}, caller="c")
    assert wrong.error is not None and wrong.error.code == "unknown_page_token"


def test_a_remote_adapter_passes_the_purchase_side_checks_its_far_side_answers():
    remote = remote_adapter_class("buyly")
    remote.capabilities = (*RemoteAdapter.capabilities,)  # the 1.0 set: the far side says the rest
    checks = _gate(remote)
    assert all(checks[c][0] for c in _NEW_CHECKS), checks


def test_the_description_carries_the_new_kinds():
    described = describe_adapter("buyly", BuylyAdapter)
    assert described.record_status_kinds == ["supplier", "voucher"]
    assert described.books_totals_kinds == ["purchase"]
    assert {"BOOKS_CURSOR", "BOOKS_TOMBSTONES", "RECORD_STATUS_WB", "BOOKS_TOTALS"} <= set(described.capabilities)


# ── a revision on every record, and whether a read is complete ──


def test_a_record_and_a_tombstone_carry_the_erps_revision():
    supplier = SupplierRecord(source_ref="supp-7", name="Northwind Traders", revision="41")
    assert supplier.revision == "41" and parse_record(supplier.model_dump()).revision == "41"
    assert SupplierRecord(source_ref="supp-8", name="Northwind Traders").revision == "", "empty when the ERP keeps none"
    gone = list(BuylyAdapter().read_records(VOUCHER, cursor="8"))
    assert gone == [RecordTombstone(kind=VOUCHER, source_ref="bill-0", reason="deleted", seen_at=AT, revision="9")]


def test_a_read_that_stops_without_a_cursor_is_not_complete_and_keeps_its_place():
    def stops_short():
        yield _raw("bill-1")

    def reaches_the_end():
        yield _raw("bill-1")
        return "4"

    short = RecordStream(VOUCHER, "3", stops_short())
    with pytest.raises(RuntimeError):
        _ = short.complete
    list(short)
    assert not short.complete and short.next_cursor == "3"
    whole = RecordStream(VOUCHER, "3", reaches_the_end())
    list(whole)
    assert whole.complete and whole.next_cursor == "4"


def test_complete_crosses_the_wire():
    far = BuylyAdapter()
    adapter = _remote(_commander(far))
    adapter.page_size = 2
    stream = adapter.read_records(VOUCHER, cursor="")
    list(stream)
    assert stream.complete and stream.next_cursor == "9"

    def stops_short(kind, after):
        yield _raw("bill-1", kind=kind)

    far._changes = stops_short  # type: ignore[method-assign]
    short = adapter.read_records(VOUCHER, cursor="5")
    assert [c.erp_id for c in short] == ["bill-1"]
    assert not short.complete and short.next_cursor == "5", "the far side stopped short: the cursor stays"


# ── a peer of 0.9.0 or older: protocol 1.2 against 1.3 ──

_LATER = {"revision", "bank_accounts", "net_amount", "tax_amount", "gross_amount", "payee_account"}


def _keys(value) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {k for v in value.values() for k in _keys(v)}
    if isinstance(value, list):
        return {k for v in value for k in _keys(v)}
    return set()


def test_a_later_field_at_its_default_never_goes_over_the_wire():
    plain = SupplierRecord(source_ref="supp-7", name="Northwind Traders")
    assert not _keys(dump(plain)) & _LATER, "what a 0.9.0 peer refuses is not sent when it says nothing"
    assert not _keys(dump(WriteResult.written("supp-7"))) & _LATER
    full = example("supplier_with_two_bank_accounts")
    assert {"revision", "bank_accounts"} <= set(dump(full)), "a 1.3 peer gets everything"
    assert not _keys(dump(full, peer="1.2")) & _LATER, "a 1.2 peer gets nothing it would refuse"
    assert parse_record(dump(full, peer="1.2")).bank_accounts == []


def test_a_caller_that_states_no_protocol_is_answered_in_1_2_shapes():
    class Typing(BuylyAdapter):
        def typed_record(self, record):
            return example("supplier_with_two_bank_accounts").model_copy(update={"source_ref": record.erp_id})

    answerer = CommandAnswerer()
    payload = {"records": [dump(_raw("supp-7", kind=SUPPLIER))]}
    # A 0.9.0 host states no protocol: the answer holds no field it would refuse.
    old = answerer.answer(Typing(), "type_records", payload, caller="c")
    new = answerer.answer(Typing(), "type_records", {**payload, "caller_protocol": "1.3"}, caller="c")
    assert old.result is not None and new.result is not None
    assert not _keys(old.result) & _LATER
    assert {"revision", "bank_accounts"} <= _keys(new.result)


def test_a_record_an_older_far_side_cannot_hold_is_refused_by_name_and_its_revision_is_dropped():
    far = BuylyAdapter()
    sent: list[dict] = []
    inner = _commander(far)

    def older(agent_id, command, payload, timeout):
        sent.append(payload)
        if str(command) == "describe_connector":
            answer = inner(agent_id, command, payload, timeout)
            return {**answer, "protocol": "1.2"}
        return inner(agent_id, command, payload, timeout)

    adapter = _remote(older)
    assert adapter.far_protocol() == "1.2"
    refused = adapter.write_record(
        example("supplier_with_two_bank_accounts"), WriteKey(source_connector="b", kind=SUPPLIER, source_ref="s")
    )
    assert not refused.ok and refused.reason == REFUSED_UNSUPPORTED_KIND and "bank_accounts" in refused.detail
    assert not [p for p in sent if "record" in p], "nothing was sent"
    plain = SupplierRecord(source_ref="supp-7", name="Northwind Traders", revision="41")
    adapter.write_record(plain, WriteKey(source_connector="b", kind=SUPPLIER, source_ref="s"))
    (written,) = [p for p in sent if "record" in p]
    assert "revision" not in written["record"], "the source's revision means nothing to an older target"
    assert written["caller_protocol"] == "1.3"


def test_no_account_number_in_the_text_of_a_bad_request_inside_an_envelope():
    # Small, so pydantic's error would quote the whole of it: a supplier with no name and one account.
    record = {"kind": SUPPLIER, "source_ref": "supp-7", "bank_accounts": [{"account_number": "000111222333"}]}
    numbers = ["000111222333"]
    key = {"source_connector": "buyly", "kind": SUPPLIER, "source_ref": "supp-7"}
    answer = CommandAnswerer().answer(BuylyAdapter(), "write_record", {"record": record, "key": key}, caller="c")
    assert answer.error is not None and answer.error.code == "bad_request"
    assert "name" in answer.error.message
    assert not any(n in answer.error.message for n in numbers), answer.error.message


# ── the review's findings: each as it was seen ──


def test_a_connector_whose_cursor_read_is_its_parents_ends_where_the_parent_ended():
    class Branch(BuylyAdapter):
        def read_records(self, kind, *, since=None, cursor=None):
            if cursor is None:
                return super().read_records(kind, since=since)
            return self._delegated(kind, cursor)

        def _delegated(self, kind, cursor):
            next_cursor = yield from super().read_records(kind, cursor=cursor)
            return next_cursor

    parent, child = BuylyAdapter().read_records(VOUCHER, cursor=""), Branch().read_records(VOUCHER, cursor="")
    assert list(child) == list(parent)
    assert child.next_cursor == parent.next_cursor == "9" and child.complete


def test_a_cursor_that_is_not_text_is_refused_and_an_incomplete_read_is_never_committed():
    def numbered():
        yield _raw("bill-1")
        return 17

    with pytest.raises(TypeError, match="as text"):
        list(RecordStream(VOUCHER, "3", numbered()))

    def short():
        yield _raw("bill-1")

    stream = RecordStream(VOUCHER, "3", short())
    list(stream)
    assert books_cursor.commit("conn-short", stream) is False
    assert books_cursor.stored("conn-short", VOUCHER) == FROM_THE_START


def test_since_comes_second_by_position_and_warns_once_even_through_a_parent(recwarn):
    class Branch(BuylyAdapter):
        def read_records(self, kind, since=None, *, cursor=None):
            return super().read_records(kind, since=since, cursor=cursor)

    since = datetime(2026, 11, 1, tzinfo=UTC)
    assert len(list(BuylyAdapter().read_records(VOUCHER, since))) == 3, "as 0.9.0 ran it"
    recwarn.clear()
    list(Branch().read_records(VOUCHER, since=since))
    assert len([w for w in recwarn if issubclass(w.category, DeprecationWarning)]) == 1


def test_a_remote_status_write_whose_outcome_is_unknown_raises_and_is_never_called_refused():
    from erp_connector_sdk.agent_protocol import AgentDispatchError

    def times_out(agent_id, command, payload, timeout):
        if str(command) == "describe_connector":
            return _commander(BuylyAdapter())(agent_id, command, payload, timeout)
        raise AgentDispatchError("the agent did not answer in time")

    adapter = _remote(times_out)
    with pytest.raises(AgentDispatchError):
        adapter.write_record_status(VOUCHER, "bill-1", RecordStatus(code="checked", at=AT))


def test_read_totals_on_the_far_side_checks_the_request_and_leaves_the_connectors_own_errors_its_own(caplog):
    class Broken(BuylyAdapter):
        def read_totals(self, kind, period, group_by="party"):
            raise ValueError("the connector's own bug")

    answerer = CommandAnswerer()
    payload = {"kind": "purchase", "period": dump(NOVEMBER), "group_by": "party"}
    with caplog.at_level(logging.ERROR):
        broken = answerer.answer(Broken(), "read_totals", payload, caller="c")
    assert broken.error is not None and broken.error.code == "ValueError" and "read_totals" in caplog.text
    undeclared = answerer.answer(BuylyAdapter(), "read_totals", {**payload, "kind": "sales"}, caller="c")
    assert undeclared.error is not None and undeclared.error.code == "unsupported_record_kind"
    grouped = answerer.answer(BuylyAdapter(), "read_totals", {**payload, "group_by": "month"}, caller="c")
    assert grouped.error is not None and grouped.error.code == "bad_request"
