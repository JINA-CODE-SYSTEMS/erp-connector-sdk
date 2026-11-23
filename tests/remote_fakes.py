"""A made-up connector served over a fake HTTP runner, for the wire and remote-adapter tests.

``LedgerlyAdapter`` is an in-process connector for a made-up ERP: a few invoices,
whole books, a bill writer. ``FakeRunner`` stands where an HTTP server would: it
takes the commander's ``post``, checks the bearer token and the protocol header,
and answers through the SDK's own :class:`~erp_connector_sdk.serve.CommandAnswerer`,
as a far side would. Nothing listens on a socket.
"""

from __future__ import annotations

import datetime as _dt
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from erp_connector_sdk.adapter import BaseERPAdapter, PollSkipped
from erp_connector_sdk.agent_protocol import PROTOCOL_HEADER, is_compatible
from erp_connector_sdk.auth import AuthSession
from erp_connector_sdk.bills import BaseBillWriter, DuplicateBillError, ExistingVendor, PurchaseVoucher
from erp_connector_sdk.capabilities import BOOKS_READ, BOOKS_WRITE, FETCH, NORMALISE, POLL, STATUS_WB
from erp_connector_sdk.invoice import NormalisedInvoice
from erp_connector_sdk.records import (
    CUSTOMER,
    LEDGER,
    AccountMatch,
    BookRecord,
    ControlFacts,
    CustomerRecord,
    LedgerNature,
    LedgerRecord,
    NotTypeable,
    PartyControl,
    RawRecord,
    RecordRef,
    WriteKey,
    WriteResult,
)
from erp_connector_sdk.serve import CommandAnswerer, describe_adapter
from erp_connector_sdk.types import EntityMetadata, FieldMetadata, HealthStatus, HealthStatusEnum, StatusPayload
from erp_connector_sdk.versions import SourceVersion
from erp_connector_sdk.wire import CommandRequest, CommandResult, dump

TOKEN = "made-up-caller-token"  # noqa: S105 — a test's own made-up value


def invoice(number: int, *, status: str = "final", total: str = "121.005") -> NormalisedInvoice:
    return NormalisedInvoice(
        source_connector="ledgerly",
        erp_document_id=f"inv-{number}",
        erp_document_type="invoice",
        fetched_at=datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
        header={"number": f"LG-{number}", "status": status, "total": total},
        customer={"name": "Northwind Traders"},
    )


class LedgerlyAdapter(BaseERPAdapter):
    connector_type = "ledgerly"
    capabilities = (FETCH, NORMALISE, POLL, STATUS_WB, BOOKS_READ, BOOKS_WRITE)
    books_read_kinds = frozenset({CUSTOMER})
    books_write_kinds = frozenset({CUSTOMER, LEDGER})
    supported_versions = (SourceVersion("api_v2", "Ledgerly API v2", kind="api_version"),)
    books_control_facts = ControlFacts(
        parties=[PartyControl(party="customer", account=AccountMatch(source_ref="debtors"))],
        built_in=[LedgerRecord(source_ref="debtors", name="Debtors", nature=LedgerNature.ASSET, is_group=True)],
    )

    #: Every call the far side received, in order: what the pairing tests compare.
    calls: list[tuple[str, tuple, dict]]

    def __init__(self) -> None:
        self.calls = []
        self.connection_id: str | None = None
        self.skip_next_poll = False
        self.customers = 7
        self.committed = 0
        self.written: dict[str, str] = {}

    def _called(self, name: str, *args: Any, **kwargs: Any) -> None:
        self.calls.append((name, args, kwargs))

    def authenticate(self, credentials: dict, connection_id: str | None = None) -> AuthSession:
        self.connection_id = connection_id
        return AuthSession(access_token="made-up")  # noqa: S106

    def health_check(self) -> HealthStatus:
        self._called("health_check")
        return HealthStatus(status=HealthStatusEnum.HEALTHY, latency_ms=3, checked_at=datetime.now(UTC))

    def detect_version(self) -> str | None:
        self._called("detect_version")
        return None

    def fetch_invoice(self, document_id: str) -> NormalisedInvoice:
        self._called("fetch_invoice", document_id)
        return invoice(int(document_id.removeprefix("inv-")))

    def fetch_invoices_since(self, since: datetime) -> list[NormalisedInvoice]:
        self._called("fetch_invoices_since", since)
        if self.skip_next_poll:
            self.skip_next_poll = False
            raise PollSkipped("another poller holds the lock")
        return [invoice(1001), invoice(1002, status="draft"), invoice(1003, status="cancelled")]

    def fetch_invoices_bulk(self, document_ids: list[str]) -> list[NormalisedInvoice]:
        self._called("fetch_invoices_bulk", list(document_ids))
        return [self.fetch_invoice(d) for d in document_ids]

    def commit_sync_position(self) -> None:
        self._called("commit_sync_position")
        self.committed += 1

    def discover_entities(self) -> list[EntityMetadata]:
        self._called("discover_entities")
        return [EntityMetadata(entity_name="invoice")]

    def discover_extension_fields(self, entity: str) -> list[FieldMetadata]:
        self._called("discover_extension_fields", entity)
        return [FieldMetadata(field_name="cf_route", data_type="string", is_extension=True)]

    def sample_invoices(self, count: int = 20) -> list[NormalisedInvoice]:
        self._called("sample_invoices", count)
        return [invoice(1001)][:count]

    def normalise(self, raw_data: dict) -> NormalisedInvoice:
        self._called("normalise", raw_data)
        return invoice(int(raw_data["id"]))

    def is_dispatchable(self, normalised: NormalisedInvoice) -> bool:
        self._called("is_dispatchable", normalised.erp_document_id)
        return normalised.header.get("status") == "final"

    def is_cancelled(self, normalised: NormalisedInvoice) -> bool:
        self._called("is_cancelled", normalised.erp_document_id)
        return normalised.header.get("status") == "cancelled"

    def write_status(self, document_id: str, status: StatusPayload) -> bool:
        self._called("write_status", document_id, status.status_code)
        return True

    def read_records(self, kind: str, *, since: _dt.datetime | None = None):
        self._called("read_records", kind, since=since)
        if not self.reads_records(kind):
            return super().read_records(kind, since=since)
        return (
            RawRecord(
                kind=kind,
                source_connector="ledgerly",
                erp_id=f"c-{i}",
                data={"name": f"Customer {i}", "balance": "10.125"},
                fetched_at=datetime(2026, 6, 1, tzinfo=UTC),
            )
            for i in range(self.customers)
        )

    def typed_record(self, record: RawRecord) -> BookRecord:
        self._called("typed_record", record.kind, record.erp_id)
        if not self.reads_records(record.kind):
            return super().typed_record(record)
        if record.source_connector != "ledgerly":
            raise NotTypeable(record, f"it was read by {record.source_connector!r}, not by this connector")
        if record.erp_id == "archived":
            raise NotTypeable(record, "it is archived")
        named = record.data.get("name")
        if not isinstance(named, str):
            raise NotTypeable(record, "it is not a record this connector read")
        return CustomerRecord(source_ref=record.erp_id, name=named)

    def write_record(self, record, key: WriteKey) -> WriteResult:
        self._called("write_record", record.kind, key.as_reference())
        if not self.writes_records(record.kind):
            return super().write_record(record, key)
        if record.kind == LEDGER and record.parent and record.parent not in self.written:
            return WriteResult.missing_dependency(RecordRef(kind=LEDGER, source_ref=record.parent))
        reference = key.as_reference()
        if reference in self.written:
            return WriteResult.written(self.written[reference], created=False)
        self.written[reference] = f"erp-{len(self.written) + 1}"
        self.written[record.source_ref] = self.written[reference]
        return WriteResult.written(self.written[reference])


class LedgerlyBillWriter(BaseBillWriter):
    connector_type = "ledgerly"
    tax_code_table = "ledgerly_tax_codes"
    supports_inbound_credit_note = True

    def __init__(self) -> None:
        self.bills: dict[str, PurchaseVoucher] = {}

    def list_vendors(self) -> list[ExistingVendor]:
        return [ExistingVendor(vendor_ref="v-1", name="Example Supplies BV", tax_id="NL1")]

    def create_vendor(self, *, name: str, tax_id: str = "", postal_code: str = "", address: Any = None) -> str:
        return "v-2"

    def write_bill(self, *, voucher: PurchaseVoucher) -> str:
        if voucher.number in {v.number for v in self.bills.values()}:
            raise DuplicateBillError(f"bill {voucher.number} is already booked")
        bill_id = f"bill-{len(self.bills) + 1}"
        self.bills[bill_id] = voucher
        return bill_id

    def read_bill_state(self, erp_bill_id: str):
        return "confirmed" if erp_bill_id in self.bills else None


class _Response:
    def __init__(self, status_code: int, body: Any) -> None:
        self.status_code = status_code
        self._body = body

    def json(self) -> Any:
        return self._body


class FakeRunner:
    """Where an HTTP server would be: one far side, any number of base URLs, no socket."""

    def __init__(self, adapter: LedgerlyAdapter | None = None, *, writer: LedgerlyBillWriter | None = None) -> None:
        self.adapter = adapter or LedgerlyAdapter()
        self.adapter.authenticate({}, connection_id="far-connection-1")
        self.writer = writer or LedgerlyBillWriter()
        self.answerer = CommandAnswerer()
        self.requests: list[dict[str, Any]] = []
        self.online = True

    def post(self, url: str, *, json: dict, headers: dict, timeout: float, verify: Any, cert: Any) -> _Response:
        import requests

        if not self.online:
            raise requests.ConnectionError("nothing is listening")
        self.requests.append({"url": url, "json": json, "headers": headers})
        if headers.get("Authorization") != f"Bearer {TOKEN}":
            return _Response(401, {"detail": "unauthorised"})
        if not is_compatible(headers.get(PROTOCOL_HEADER)):
            return _Response(426, {"detail": "upgrade"})
        request = CommandRequest.model_validate(json)
        answer: CommandResult = self.answerer.answer(
            self.adapter,
            request.command_type,
            request.payload,
            caller=headers["Authorization"],
            description=lambda: describe_adapter("ledgerly", self.adapter, name="Ledgerly", bill_writer=self.writer),
            bill_writer=lambda: self.writer,
        )
        return _Response(200, dump(answer))


__all__ = ["TOKEN", "FakeRunner", "LedgerlyAdapter", "LedgerlyBillWriter", "invoice"]

# Amounts with more than two places travel exactly; the tests compare against this.
THREE_PLACES = Decimal("10.125")
