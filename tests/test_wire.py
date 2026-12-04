"""Every envelope of the wire protocol turns into JSON and back unchanged, amounts at their own precision."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from erp_connector_sdk.agent_protocol import (
    ERROR_UNKNOWN_PAGE_TOKEN,
    ERROR_UNSUPPORTED_RECORD_KIND,
    PROTOCOL_VERSION,
    CommandStatus,
    CommandType,
)
from erp_connector_sdk.bills import PurchaseLine, PurchaseVoucher
from erp_connector_sdk.records import (
    REFUSED_MISSING_DEPENDENCY,
    AccountMatch,
    Address,
    ControlFacts,
    CustomerRecord,
    LedgerNature,
    LedgerRecord,
    OpeningBalance,
    PartyControl,
    RawRecord,
    ReceiptPayment,
    RecordRef,
    SalesReceiptRecord,
    Side,
    VoucherRecord,
    WriteKey,
    WriteResult,
)
from erp_connector_sdk.serve import CommandAnswerer, describe_adapter
from erp_connector_sdk.wire import (
    MAX_TYPE_RECORDS,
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
    TypedOutcome,
    TypeRecordsRequest,
    TypeRecordsResponse,
    VendorEnvelope,
    WriteRecordRequest,
    dump,
)
from tests.remote_fakes import LedgerlyAdapter, invoice


def _round_trip(model):
    """Through real JSON text, as the wire carries it."""
    return type(model).model_validate(json.loads(json.dumps(dump(model))))


def _raw(erp_id: str, **data) -> RawRecord:
    return RawRecord(
        kind="customer",
        source_connector="ledgerly",
        erp_id=erp_id,
        data=data,
        fetched_at=datetime(2026, 6, 1, tzinfo=UTC),
    )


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
    # 1.2: typing, and the control facts in a description.
    TypeRecordsRequest(records=[_raw("c-1", name="Northwind Traders"), _raw("archived", name="X")]),
    TypedOutcome(kind="customer", erp_id="c-1", record=CustomerRecord(source_ref="c-1", name="Northwind Traders")),
    TypedOutcome(kind="voucher", erp_id="v-1", record=_voucher()),
    TypedOutcome(kind="customer", erp_id="archived", not_typeable="it is archived"),
    # 0.9.0: a kind beside the books is typed over the wire too.
    TypedOutcome(
        kind="sales_receipt",
        erp_id="o-7",
        record=SalesReceiptRecord(
            source_ref="o-7",
            date=date(2026, 11, 20),
            payments=[ReceiptPayment(method="Cash", amount=Decimal("-0.005"))],
            total=Decimal("4.805"),
            session="m-3",
        ),
    ),
    TypeRecordsResponse(
        results=[
            TypedOutcome(
                kind="ledger", erp_id="l-1", record=LedgerRecord(source_ref="l-1", name="Sales", nature="income")
            ),
            TypedOutcome(kind="customer", erp_id="archived", not_typeable="it is archived"),
        ]
    ),
    DescribeResponse(connectors=[describe_adapter("ledgerly", LedgerlyAdapter, name="Ledgerly")]),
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
    assert answer.error.code == "unsupported_command" and PROTOCOL_VERSION in answer.error.message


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


# ── type_records (1.2) ────────────────────────────────────


def test_a_typed_outcome_is_one_answer_for_the_record_it_names():
    customer = CustomerRecord(source_ref="c-1", name="Northwind Traders")
    with pytest.raises(ValueError, match="exactly one"):
        TypedOutcome(kind="customer", erp_id="c-1", record=customer, not_typeable="it is archived")
    with pytest.raises(ValueError, match="exactly one"):
        TypedOutcome(kind="customer", erp_id="c-1")
    with pytest.raises(ValueError, match="a supplier record was typed as a customer"):
        TypedOutcome(kind="supplier", erp_id="c-1", record=customer)
    # The record travels with its kind, so it comes back as the right shape.
    back = _round_trip(TypedOutcome(kind="voucher", erp_id="v-1", record=_voucher()))
    assert isinstance(back.record, VoucherRecord) and back.record.postings[0].amount == Decimal("10.125")


def test_a_type_records_request_carries_one_page_at_most():
    TypeRecordsRequest(records=[_raw(f"c-{i}", name="X") for i in range(MAX_TYPE_RECORDS)])
    with pytest.raises(ValueError):
        TypeRecordsRequest(records=[_raw(f"c-{i}", name="X") for i in range(MAX_TYPE_RECORDS + 1)])
    with pytest.raises(ValueError):
        TypeRecordsRequest(records=[])


def test_a_description_from_before_1_2_has_no_control_facts():
    older = {"code": "ledgerly", "name": "Ledgerly", "capabilities": ["FETCH", "BOOKS_READ"]}
    assert ConnectorDescription.model_validate(older).control_facts is None
    # A newer far side's facts this SDK cannot read are kept as they came: a description never fails on them.
    newer = {**older, "control_facts": {"parties": [{"party": "employee"}], "budget_lines": []}}
    assert ConnectorDescription.model_validate(newer).control_facts == newer["control_facts"]
    # Not even a JSON object: still kept, never a failed description.
    for shape in ([{"party": "customer"}], "debtors", 7):
        assert ConnectorDescription.model_validate({**older, "control_facts": shape}).control_facts == shape


def test_type_records_answers_each_record_in_order():
    adapter = LedgerlyAdapter()
    raws = [_raw("c-1", name="Northwind Traders"), _raw("archived", name="X"), _raw("c-3", name="X")]
    answer = CommandAnswerer().answer(adapter, CommandType.TYPE_RECORDS, dump(TypeRecordsRequest(records=raws)))
    assert answer.status == CommandStatus.SUCCEEDED, answer
    results = TypeRecordsResponse.model_validate(answer.result).results
    assert [(o.kind, o.erp_id) for o in results] == [(r.kind, r.erp_id) for r in raws]
    assert results[0].record == CustomerRecord(source_ref="c-1", name="Northwind Traders")
    assert results[1].record is None and results[1].not_typeable == "it is archived"
    assert results[1].label == "ledgerly", "the connector's own label, so the message reads as in process"
    assert results[2].record == adapter.typed_record(raws[2])


def test_type_records_refuses_a_kind_it_does_not_type_and_an_oversized_batch():
    adapter = LedgerlyAdapter()
    ledger = RawRecord(
        kind="ledger", source_connector="ledgerly", erp_id="l-1", fetched_at=datetime(2026, 6, 1, tzinfo=UTC)
    )
    payload = dump(TypeRecordsRequest(records=[_raw("c-1", name="X"), ledger]))
    answer = CommandAnswerer().answer(adapter, CommandType.TYPE_RECORDS, payload)
    assert answer.status == CommandStatus.FAILED and answer.error.code == ERROR_UNSUPPORTED_RECORD_KIND
    assert "does not type 'ledger' records" in answer.error.message

    too_many = {"records": [dump(_raw(f"c-{i}", name="X")) for i in range(MAX_TYPE_RECORDS + 1)]}
    answer = CommandAnswerer().answer(adapter, CommandType.TYPE_RECORDS, too_many)
    assert answer.status == CommandStatus.FAILED and answer.error.code == "bad_request"
    assert CommandAnswerer().answer(adapter, CommandType.TYPE_RECORDS, {}).error.code == "bad_request"


def test_a_description_carries_the_control_facts():
    for adapter in (LedgerlyAdapter, LedgerlyAdapter()):
        described = describe_adapter("ledgerly", adapter)
        assert described.control_facts == LedgerlyAdapter.books_control_facts.model_dump(mode="json")
        assert ControlFacts.model_validate(described.control_facts) == LedgerlyAdapter.books_control_facts
    facts = ControlFacts(parties=[PartyControl(party="supplier", account=AccountMatch(name="Payables"))])
    assert _round_trip(ConnectorDescription(code="x", control_facts=dump(facts))).control_facts == dump(facts)

    class _NoBooks(LedgerlyAdapter):
        books_control_facts = None

    assert describe_adapter("plain", _NoBooks).control_facts is None
    assert describe_adapter("plain", object()).control_facts is None


def test_a_write_carries_a_record_of_the_books_and_never_a_receipt():
    """0.9.0: a sales receipt is typed over the wire, never written: it posts nothing."""
    receipt = SalesReceiptRecord(source_ref="o-7", date=date(2026, 11, 20))
    with pytest.raises(ValidationError):
        WriteRecordRequest.model_validate(
            {
                "record": json.loads(receipt.model_dump_json()),
                "key": {"source_connector": "till", "kind": "sales_receipt", "source_ref": "o-7"},
            }
        )
