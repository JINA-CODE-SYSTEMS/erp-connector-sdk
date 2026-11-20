"""Every envelope of the wire protocol turns into JSON and back unchanged, amounts at their own precision."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from erp_connector_sdk.agent_protocol import ERROR_UNKNOWN_PAGE_TOKEN, CommandStatus, CommandType
from erp_connector_sdk.bills import PurchaseLine, PurchaseVoucher
from erp_connector_sdk.records import (
    REFUSED_MISSING_DEPENDENCY,
    Address,
    CustomerRecord,
    LedgerNature,
    LedgerRecord,
    OpeningBalance,
    RawRecord,
    RecordRef,
    Side,
    VoucherRecord,
    WriteKey,
    WriteResult,
)
from erp_connector_sdk.serve import CommandAnswerer
from erp_connector_sdk.wire import (
    BillWriterRequest,
    BillWriterResponse,
    CommandRequest,
    CommandResult,
    ConnectorDescription,
    DescribeResponse,
    DetectVersionResponse,
    ExtensionFieldsResponse,
    InvoiceStateRequest,
    ReadRecordsPage,
    ReadRecordsRequest,
    VendorEnvelope,
    WriteRecordRequest,
    dump,
)
from tests.remote_fakes import LedgerlyAdapter, invoice


def _round_trip(model):
    """Through real JSON text, as the wire carries it."""
    return type(model).model_validate(json.loads(json.dumps(dump(model))))


def _voucher() -> VoucherRecord:
    return VoucherRecord(
        source_ref="v-1",
        voucher_type="journal",
        date=date(2026, 6, 1),
        postings=[
            {"ledger": "l-1", "side": "debit", "amount": Decimal("10.125")},
            {"ledger": "l-2", "side": "credit", "amount": Decimal("10.125")},
        ],
    )


ENVELOPES = [
    CommandRequest(command_type="read_records", payload={"kind": "customer"}, agent_id="a-1"),
    CommandResult.succeeded({"invoices": []}),
    CommandResult.skipped("another poller holds the lock"),
    CommandResult.unsupported("teleport"),
    CommandResult.failed("unsupported_record_kind", "ledgerly does not read item"),
    DescribeResponse(connectors=[ConnectorDescription(code="ledgerly", capabilities=["FETCH"])]),
    DetectVersionResponse(version=None),
    DetectVersionResponse(version="2.4"),
    ExtensionFieldsResponse(extension_fields=[{"field_name": "cf_route", "data_type": "string"}]),
    ReadRecordsRequest(kind="customer", since=datetime(2026, 6, 1, tzinfo=UTC), page_size=50),
    ReadRecordsRequest(kind="customer", page_token="tok"),
    ReadRecordsPage(
        kind="customer",
        records=[
            RawRecord(
                kind="customer",
                source_connector="ledgerly",
                erp_id="c-1",
                data={"name": "Northwind Traders"},
                fetched_at=datetime(2026, 6, 1, tzinfo=UTC),
            )
        ],
        next_page_token="tok-2",
    ),
    WriteRecordRequest(
        record=CustomerRecord(
            source_ref="c-1",
            name="Northwind Traders",
            addresses=[Address(lines=["12 Harbour Road"], city="Port", postal_code="00100")],
            opening_balance=OpeningBalance(amount=Decimal("1234.567"), side=Side.DEBIT, currency="OMR"),
        ),
        key=WriteKey(source_connector="ledgerly", kind="customer", source_ref="c-1"),
    ),
    WriteRecordRequest(
        record=LedgerRecord(source_ref="l-1", name="Sales", nature=LedgerNature.INCOME),
        key=WriteKey(source_connector="ledgerly", kind="ledger", source_ref="l-1"),
    ),
    WriteRecordRequest(record=_voucher(), key=WriteKey(source_connector="ledgerly", kind="voucher", source_ref="v-1")),
    WriteResult.written("erp-9", created=False),
    WriteResult.missing_dependency(RecordRef(kind="ledger", source_ref="l-0"), detail="parent first"),
    WriteResult.refused("unsupported_kind", "ledgerly does not write item records"),
    InvoiceStateRequest(invoice=invoice(1001)),
    BillWriterRequest(
        operation="write_bill",
        voucher=PurchaseVoucher(
            party="v-1",
            party_name="Example Supplies BV",
            number="S-77",
            date=date(2026, 6, 1),
            currency="KWD",
            lines=[
                PurchaseLine(
                    quantity=Decimal("3"),
                    unit_price=Decimal("1.125"),
                    amount=Decimal("3.375"),
                    tax_code="",
                )
            ],
            net_amount=Decimal("3.375"),
            gross_amount=Decimal("3.375"),
            payable_amount=Decimal("3.375"),
        ),
    ),
    BillWriterResponse(
        operation="list_vendors", vendors=[VendorEnvelope(vendor_ref="v-1", name="Example Supplies BV")]
    ),
    BillWriterResponse(operation="read_bill_state", state="confirmed"),
]


@pytest.mark.parametrize("envelope", ENVELOPES, ids=lambda e: type(e).__name__)
def test_every_envelope_round_trips(envelope):
    assert _round_trip(envelope) == envelope


def test_amounts_keep_their_places_and_never_pass_through_a_float():
    request = ENVELOPES[12]
    wire = dump(request)
    assert wire["record"]["opening_balance"]["amount"] == "1234.567"  # exact text, not 1234.567 as a float
    back = _round_trip(request)
    assert back.record.opening_balance.amount == Decimal("1234.567")
    assert str(back.record.opening_balance.amount) == "1234.567"
    voucher = _round_trip(ENVELOPES[14]).record
    assert [p.amount for p in voucher.postings] == [Decimal("10.125"), Decimal("10.125")]


def test_a_refusal_crosses_as_a_refusal():
    refusal = _round_trip(ENVELOPES[16])
    assert not refusal.ok and refusal.reason == REFUSED_MISSING_DEPENDENCY
    assert refusal.missing == [RecordRef(kind="ledger", source_ref="l-0")]


def test_an_unknown_command_is_answered_not_raised():
    answer = CommandAnswerer().answer(LedgerlyAdapter(), "teleport", {})
    assert answer.status == CommandStatus.UNSUPPORTED
    assert answer.error.code == "unsupported_command" and "1.1" in answer.error.message


def test_read_records_pages_past_one_page_and_forgets_the_read_at_the_end():
    adapter = LedgerlyAdapter()
    adapter.customers = 7
    answerer = CommandAnswerer()
    pages, token = [], None
    while True:
        payload = {"kind": "customer", "page_size": 3, **({"page_token": token} if token else {})}
        answer = answerer.answer(adapter, CommandType.READ_RECORDS, payload, caller="c")
        assert answer.status == CommandStatus.SUCCEEDED, answer
        page = ReadRecordsPage.model_validate(answer.result)
        pages.append([r.erp_id for r in page.records])
        token = page.next_page_token
        if token is None:
            break
    assert pages == [["c-0", "c-1", "c-2"], ["c-3", "c-4", "c-5"], ["c-6"]]
    assert answerer.open_reads() == 0
    # Exactly one read was opened on the connector, however many pages it took.
    assert [c for c in adapter.calls if c[0] == "read_records"] == [("read_records", ("customer",), {"since": None})]


def test_a_page_token_is_the_callers_own_and_expires():
    adapter = LedgerlyAdapter()
    now = [1000.0]
    answerer = CommandAnswerer(page_ttl=60, clock=lambda: now[0])
    first = answerer.answer(adapter, CommandType.READ_RECORDS, {"kind": "customer", "page_size": 2}, caller="a")
    token = first.result["next_page_token"]
    assert token
    stolen = answerer.answer(
        adapter, CommandType.READ_RECORDS, {"kind": "customer", "page_token": token}, caller="someone else"
    )
    assert stolen.error.code == ERROR_UNKNOWN_PAGE_TOKEN

    again = answerer.answer(adapter, CommandType.READ_RECORDS, {"kind": "customer", "page_size": 2}, caller="a")
    now[0] += 61
    expired = answerer.answer(
        adapter,
        CommandType.READ_RECORDS,
        {"kind": "customer", "page_token": again.result["next_page_token"]},
        caller="a",
    )
    assert expired.error.code == ERROR_UNKNOWN_PAGE_TOKEN
    assert answerer.open_reads() == 0


def test_the_far_side_never_commits_a_sync_position_on_its_own():
    adapter = LedgerlyAdapter()
    answerer = CommandAnswerer()
    answerer.answer(adapter, CommandType.FETCH_INVOICES_SINCE, {"since": "2026-06-01T00:00:00+00:00"})
    assert adapter.committed == 0
    answer = answerer.answer(adapter, CommandType.COMMIT_SYNC_POSITION, {})
    assert answer.status == CommandStatus.SUCCEEDED and adapter.committed == 1


def test_a_skipped_poll_is_its_own_status():
    adapter = LedgerlyAdapter()
    adapter.skip_next_poll = True
    answer = CommandAnswerer().answer(adapter, CommandType.FETCH_INVOICES_SINCE, {"since": "2026-06-01T00:00:00+00:00"})
    assert answer.status == CommandStatus.SKIPPED
    assert answer.error.code == "poll_skipped" and answer.error.message == "another poller holds the lock"
