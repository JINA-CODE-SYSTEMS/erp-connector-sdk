"""The shapes each command of :mod:`erp_connector_sdk.agent_protocol` carries.

One model per request and per answer, so both halves of the wire build and read
the same thing. Every model turns into plain JSON with :func:`dump` and back with
``Model.model_validate``; nothing here opens a connection.

Amounts keep the ERP's precision. A ``Decimal`` travels as its exact text
(``"12.345"``) and is read back as the same ``Decimal``, never through a float
(:mod:`erp_connector_sdk.money`). A test holds every envelope to a round trip.

A request may carry the routing keys a caller adds (the connector and the
connection, ``agent_protocol.CONNECTOR_FIELD`` and ``CONNECTION_FIELD``) beside its own fields, so requests ignore fields they
do not know. Answers are strict about nothing either: an older far side may
answer fewer fields, a newer one more.
"""

from __future__ import annotations

import datetime as _dt
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from erp_connector_sdk.agent_protocol import PROTOCOL_VERSION, CommandStatus
from erp_connector_sdk.attachments import Attachment, AttachmentContent
from erp_connector_sdk.bills import ExistingVendor, PurchaseVoucher
from erp_connector_sdk.invoice import NormalisedInvoice
from erp_connector_sdk.records import (
    PEER_PROTOCOL,
    Address,
    CustomerRecord,
    ItemRecord,
    LedgerRecord,
    Period,
    RawRecord,
    RecordStatus,
    RecordTombstone,
    RecordTotal,
    SalesReceiptRecord,
    SupplierRecord,
    TaxCodeRecord,
    VoucherRecord,
    WriteKey,
    WriteResult,
)
from erp_connector_sdk.types import FieldMetadata

#: How many records one ``read_records`` page carries when the caller does not say.
DEFAULT_PAGE_SIZE = 200
#: The most one page may carry. A far side clamps a larger ask to this.
MAX_PAGE_SIZE = 1000


#: The protocol the reader of what :func:`dump` writes speaks, where it is known (0.10.0).
_PEER: ContextVar[str | None] = ContextVar("erp_connector_sdk_wire_peer", default=None)


@contextmanager
def answering(peer: str | None) -> Iterator[None]:
    """Within it, :func:`dump` writes for a reader that speaks *peer* (``None``: this SDK's own protocol)."""
    token = _PEER.set(peer)
    try:
        yield
    finally:
        _PEER.reset(token)


def dump(model: BaseModel, *, peer: str | None = None) -> dict[str, Any]:
    """*model* as plain JSON values: ``Decimal`` as exact text, dates as ISO 8601.

    A field 0.10.0 added to a shape an older peer knows is left out when it holds its default,
    and always when *peer* (or the peer :func:`answering` names) is older than protocol 1.3,
    which would refuse it (:class:`erp_connector_sdk.records._LaterFields`).
    """
    reader = peer if peer is not None else _PEER.get()
    context = {PEER_PROTOCOL: reader} if reader is not None else None
    return model.model_dump(mode="json", context=context)


class _Envelope(BaseModel):
    # An error never quotes what it read: a record inside may hold a bank account number (0.10.0).
    model_config = ConfigDict(extra="ignore", hide_input_in_errors=True)


# ── the HTTP body around a command and its answer ─────────


class CommandRequest(_Envelope):
    """One command, as a remote caller posts it."""

    command_type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    #: Which agent the command is for, when the far side is a gateway that fronts several. Empty for a
    #: far side that is one agent (local mode) or a hosted connection.
    agent_id: str = ""


class ErrorBody(_Envelope):
    code: str
    message: str = ""


class CommandResult(_Envelope):
    """How a far side answers one command."""

    status: CommandStatus
    result: dict[str, Any] = Field(default_factory=dict)
    error: ErrorBody | None = None
    #: The protocol version the far side speaks.
    protocol: str = PROTOCOL_VERSION

    @classmethod
    def succeeded(cls, result: dict[str, Any]) -> CommandResult:
        return cls(status=CommandStatus.SUCCEEDED, result=result)

    @classmethod
    def failed(cls, code: str, message: str = "") -> CommandResult:
        return cls(status=CommandStatus.FAILED, error=ErrorBody(code=code, message=message))

    @classmethod
    def skipped(cls, reason: str) -> CommandResult:
        from erp_connector_sdk.agent_protocol import ERROR_POLL_SKIPPED

        return cls(status=CommandStatus.SKIPPED, error=ErrorBody(code=ERROR_POLL_SKIPPED, message=reason))

    @classmethod
    def unsupported(cls, command: str) -> CommandResult:
        from erp_connector_sdk.agent_protocol import ERROR_UNSUPPORTED_COMMAND

        return cls(
            status=CommandStatus.UNSUPPORTED,
            error=ErrorBody(
                code=ERROR_UNSUPPORTED_COMMAND,
                message=f"{command!r} is not a command this far side knows (protocol {PROTOCOL_VERSION})",
            ),
        )


# ── describe_connector ────────────────────────────────────


class VersionDescription(_Envelope):
    id: str
    label: str
    kind: str = "erp_release"
    status: str = "supported"
    is_floor: bool = False
    wire_schema: str | None = None


class BillWriterDescription(_Envelope):
    """The class-level facts of a connector's bill writer (:class:`~erp_connector_sdk.bills.BaseBillWriter`)."""

    connector_type: str = ""
    tax_code_table: str = ""
    is_async: bool = False
    supports_inbound_credit_note: bool = False
    writes_po_placeholder: bool = False
    supports_source_attachment: bool = False
    reads_bill_state: bool = False


class ConnectorDescription(_Envelope):
    """What one connector on the far side declares."""

    code: str
    name: str = ""
    capabilities: list[str] = Field(default_factory=list)
    books_read_kinds: list[str] = Field(default_factory=list)
    books_write_kinds: list[str] = Field(default_factory=list)
    supported_versions: list[VersionDescription] = Field(default_factory=list)
    requires_credentials: bool = True
    bill_writer: BillWriterDescription | None = None
    #: The connector's :class:`~erp_connector_sdk.records.ControlFacts` as JSON (1.2); ``None`` when it
    #: states none or the far side is older. Kept as JSON of any shape here and read only when a caller
    #: asks (``RemoteAdapter.control_facts``), so facts this SDK cannot read never break a description.
    control_facts: Any = None
    #: The kinds the connector writes a status onto, and the voucher types it totals (1.3). Empty
    #: from an older far side.
    record_status_kinds: list[str] = Field(default_factory=list)
    books_totals_kinds: list[str] = Field(default_factory=list)
    #: The kinds whose attached files the connector lists and reads (1.4). Empty from an older far side.
    attachment_kinds: list[str] = Field(default_factory=list)


class DescribeRequest(_Envelope):
    """Empty ``remote_connector_type``: describe every connector the far side runs."""

    remote_connector_type: str = ""


class DescribeResponse(_Envelope):
    connectors: list[ConnectorDescription] = Field(default_factory=list)
    protocol: str = PROTOCOL_VERSION


# ── discover_extension_fields, detect_version, commit_sync_position ──


class ExtensionFieldsRequest(_Envelope):
    entity: str


class ExtensionFieldsResponse(_Envelope):
    extension_fields: list[FieldMetadata] = Field(default_factory=list)


class DetectVersionResponse(_Envelope):
    """``version`` is ``None`` when the connector detects nothing: an answer, not an error."""

    version: str | None = None


class CommitSyncPositionResponse(_Envelope):
    committed: bool = True


# ── read_records (paged) ──────────────────────────────────


class ReadRecordsRequest(_Envelope):
    """The first page names ``kind`` (and ``since``); every later page names only the token it was given."""

    kind: str
    since: _dt.datetime | None = None
    page_token: str | None = None
    page_size: int = Field(default=DEFAULT_PAGE_SIZE, ge=1)


class ReadRecordsPage(_Envelope):
    """One page. ``next_page_token`` is ``None`` on the last page."""

    kind: str
    records: list[RawRecord] = Field(default_factory=list)
    next_page_token: str | None = None


# ── read_record_changes (1.3, paged) ──────────────────────


class ReadRecordChangesRequest(_Envelope):
    """The first page names ``kind`` and ``cursor``; every later page names only the token it was given."""

    kind: str
    cursor: str = ""
    page_token: str | None = None
    page_size: int = Field(default=DEFAULT_PAGE_SIZE, ge=1)


class ChangeEntry(_Envelope):
    """One entry of a cursor read: a record that changed, or the tombstone of one that left the books."""

    record: RawRecord | None = None
    tombstone: RecordTombstone | None = None

    @model_validator(mode="after")
    def _one(self) -> ChangeEntry:
        if (self.record is None) == (self.tombstone is None):
            raise ValueError("a change entry is a record or a tombstone, exactly one")
        return self

    @classmethod
    def of(cls, change: RawRecord | RecordTombstone) -> ChangeEntry:
        return cls(tombstone=change) if isinstance(change, RecordTombstone) else cls(record=change)

    def change(self) -> RawRecord | RecordTombstone:
        return self.record if self.record is not None else self.tombstone  # type: ignore[return-value]


class ReadRecordChangesPage(_Envelope):
    """One page, its entries in the order the connector read them. The last page (``next_page_token``
    ``None``) carries ``next_cursor``, where the next read starts; no other page does."""

    kind: str
    entries: list[ChangeEntry] = Field(default_factory=list)
    next_page_token: str | None = None
    next_cursor: str | None = None
    #: On the last page: whether the read reached the end of what changed (``RecordStream.complete``).
    complete: bool | None = None

    @model_validator(mode="after")
    def _cursor_on_the_last_page(self) -> ReadRecordChangesPage:
        if self.next_page_token is None and self.next_cursor is None:
            raise ValueError("the last page of a cursor read says where the next read starts")
        if self.next_page_token is not None and self.next_cursor is not None:
            raise ValueError("only the last page of a cursor read carries the next cursor")
        return self


# ── write_record_status, read_totals (1.3) ────────────────


class WriteRecordStatusRequest(_Envelope):
    kind: str
    source_ref: str = Field(..., min_length=1)
    status: RecordStatus
    expected_revision: str | None = None


class WriteRecordStatusResponse(_Envelope):
    result: WriteResult


class ReadTotalsRequest(_Envelope):
    kind: str
    period: Period
    group_by: str = "party"


class ReadTotalsResponse(_Envelope):
    totals: list[RecordTotal] = Field(default_factory=list)


# ── list_attachments, read_attachment (1.4) ───────────────


class ListAttachmentsRequest(_Envelope):
    kind: str
    source_ref: str = Field(..., min_length=1)


class ListAttachmentsResponse(_Envelope):
    attachments: list[Attachment] = Field(default_factory=list)


class ReadAttachmentRequest(_Envelope):
    kind: str
    source_ref: str = Field(..., min_length=1)
    attachment_id: str = Field(..., min_length=1)
    #: The most bytes the caller takes; never above ``attachments.MAX_ATTACHMENT_BYTES``.
    max_bytes: int | None = Field(default=None, ge=1)


class ReadAttachmentResponse(_Envelope):
    content: AttachmentContent


# ── write_record ──────────────────────────────────────────

#: A typed record of the books, told apart by its ``kind``: what a write carries.
WireBookRecord = Annotated[
    CustomerRecord | SupplierRecord | ItemRecord | LedgerRecord | TaxCodeRecord | VoucherRecord,
    Field(discriminator="kind"),
]

#: Any typed record, of the books or beside them (a sales receipt, 0.9.0): what typing answers.
TypedRecord = Annotated[
    CustomerRecord | SupplierRecord | ItemRecord | LedgerRecord | TaxCodeRecord | VoucherRecord | SalesReceiptRecord,
    Field(discriminator="kind"),
]


class WriteRecordRequest(_Envelope):
    record: WireBookRecord
    key: WriteKey


#: The answer to ``write_record`` is a :class:`~erp_connector_sdk.records.WriteResult`, refusals included.
WriteRecordResponse = WriteResult


# ── type_records (1.2) ────────────────────────────────────

#: The most records one ``type_records`` command carries: one read page types in one command.
MAX_TYPE_RECORDS = DEFAULT_PAGE_SIZE


class TypeRecordsRequest(_Envelope):
    """Raw records the far side's connector read, to be typed by it."""

    records: list[RawRecord] = Field(..., min_length=1, max_length=MAX_TYPE_RECORDS)


class TypedOutcome(_Envelope):
    """One record's answer: its typed form, or the reason it has none. ``kind`` and ``erp_id`` echo
    the request's, so an answer is never assigned to the wrong record."""

    kind: str
    erp_id: str
    record: TypedRecord | None = None
    #: The connector's reason, in words a person reads, when the record has no typed form.
    not_typeable: str | None = None
    #: How the connector names itself in that ``NotTypeable``'s message, so the message reads the same
    #: here as in process. Empty from a far side that does not send it.
    label: str = ""

    @model_validator(mode="after")
    def _one_answer(self) -> TypedOutcome:
        if (self.record is None) == (self.not_typeable is None):
            raise ValueError("a typed outcome is a record or the reason it has none, exactly one")
        if self.record is not None and self.record.kind != self.kind:
            raise ValueError(f"a {self.kind} record was typed as a {self.record.kind}")
        return self


class TypeRecordsResponse(_Envelope):
    """One outcome per record of the request, in its order."""

    results: list[TypedOutcome] = Field(default_factory=list)


# ── invoice_state ─────────────────────────────────────────


class InvoiceStateRequest(_Envelope):
    invoice: NormalisedInvoice


class InvoiceStateResponse(_Envelope):
    dispatchable: bool
    cancelled: bool


# ── invoices (1.0 shapes, named) ──────────────────────────


class InvoicesResponse(_Envelope):
    invoices: list[NormalisedInvoice] = Field(default_factory=list)


# ── bill_writer ───────────────────────────────────────────

BillOperation = Literal[
    "describe",
    "list_vendors",
    "create_vendor",
    "backfill_vendor_address",
    "write_bill",
    "write_credit_note",
    "write_po_placeholder",
    "reserve_request_id",
    "enqueue_bill",
    "enqueue_po_placeholder",
    "attach_source_document",
    "read_bill_state",
]

#: Operations that take a voucher.
VOUCHER_OPERATIONS: frozenset[str] = frozenset(
    {"write_bill", "write_credit_note", "write_po_placeholder", "enqueue_bill", "enqueue_po_placeholder"}
)


class BillWriterRequest(_Envelope):
    """One call of a bill writer. Only the fields its ``operation`` takes are read."""

    operation: BillOperation
    voucher: PurchaseVoucher | None = None
    # create_vendor
    name: str = ""
    tax_id: str = ""
    postal_code: str = ""
    address: Address | None = None
    # backfill_vendor_address
    vendor_ref: str = ""
    # enqueue_*
    inbound_record_id: str = ""
    request_id: str = ""
    # attach_source_document, read_bill_state
    erp_bill_id: str = ""
    source_document: str = ""
    source_ref: str = ""


class VendorEnvelope(_Envelope):
    vendor_ref: str
    name: str
    tax_id: str = ""
    postal_code: str = ""

    @classmethod
    def of(cls, vendor: ExistingVendor) -> VendorEnvelope:
        return cls(vendor_ref=vendor.vendor_ref, name=vendor.name, tax_id=vendor.tax_id, postal_code=vendor.postal_code)

    def as_vendor(self) -> ExistingVendor:
        return ExistingVendor(
            vendor_ref=self.vendor_ref, name=self.name, tax_id=self.tax_id, postal_code=self.postal_code
        )


class BillWriterResponse(_Envelope):
    """The answer to one bill-writer call. Only the field its operation answers is set."""

    operation: BillOperation
    writer: BillWriterDescription | None = None
    vendors: list[VendorEnvelope] | None = None
    vendor_ref: str | None = None
    written: bool | None = None
    erp_id: str | None = None
    request_id: str | None = None
    existing_po_id: str | None = None
    state: Literal["confirmed", "cancelled"] | None = None


__all__ = [
    "answering",
    "DEFAULT_PAGE_SIZE",
    "MAX_PAGE_SIZE",
    "MAX_TYPE_RECORDS",
    "VOUCHER_OPERATIONS",
    "BillOperation",
    "BillWriterDescription",
    "BillWriterRequest",
    "BillWriterResponse",
    "ChangeEntry",
    "CommandRequest",
    "CommandResult",
    "CommitSyncPositionResponse",
    "ConnectorDescription",
    "DescribeRequest",
    "DescribeResponse",
    "DetectVersionResponse",
    "ErrorBody",
    "ExtensionFieldsRequest",
    "ExtensionFieldsResponse",
    "InvoiceStateRequest",
    "InvoiceStateResponse",
    "InvoicesResponse",
    "ReadRecordChangesPage",
    "ReadRecordChangesRequest",
    "ReadRecordsPage",
    "ReadRecordsRequest",
    "ReadTotalsRequest",
    "ReadTotalsResponse",
    "ListAttachmentsRequest",
    "ListAttachmentsResponse",
    "ReadAttachmentRequest",
    "ReadAttachmentResponse",
    "TypeRecordsRequest",
    "TypeRecordsResponse",
    "TypedOutcome",
    "TypedRecord",
    "WireBookRecord",
    "VendorEnvelope",
    "VersionDescription",
    "WriteRecordRequest",
    "WriteRecordResponse",
    "WriteRecordStatusRequest",
    "WriteRecordStatusResponse",
    "dump",
]
