"""The far side of the wire: answer one command by calling a real adapter.

Whatever runs a connector for a caller somewhere else (an edge agent, a hosted
service, a test's fake) answers commands the same way, so the answering is
written once, here. :class:`CommandAnswerer` takes an authenticated adapter and
a command and returns a :class:`~erp_connector_sdk.wire.CommandResult`. It
knows nothing of transports, credentials or queues: the caller finds the
adapter and carries the answer back.

Two things it keeps between commands:

* the position of each paged ``read_records`` read, under a token handed to the
  caller, dropped once unused for ``page_ttl`` seconds or once the read ends;
* nothing else. In particular it never calls ``commit_sync_position`` on its
  own: only the ``commit_sync_position`` command does.

Serving :class:`~erp_connector_sdk.remote.HttpsCommander`
-----------------------------------------------------------
The commander posts to ``<base URL>/v1/commands``. A far side's handler for that
address, in whatever web framework it uses:

1. refuses a bearer token it did not issue with status 401 (the commander raises
   ``AgentCommandFailed`` with the code ``unauthorised``), and a protocol it
   cannot speak (the header :data:`~erp_connector_sdk.agent_protocol.PROTOCOL_HEADER`,
   judged by :func:`~erp_connector_sdk.agent_protocol.is_compatible`);
2. reads the body with ``wire.CommandRequest.model_validate``;
3. finds the authenticated adapter the payload names, by
   :data:`~erp_connector_sdk.agent_protocol.CONNECTOR_FIELD` and
   :data:`~erp_connector_sdk.agent_protocol.CONNECTION_FIELD`, with credentials it
   keeps itself: none cross the wire;
4. answers status 200 with ``wire.dump(answerer.answer(adapter, request.command_type,
   request.payload, caller=...))``, whatever the command's own outcome: a failure
   travels inside the result;
5. takes its own secrets out of a failed result's message before it leaves. A
   failure carries the exception's text, and an ERP's error can echo the credential
   it refused. The answerer holds no credentials, so it cannot know them: the host
   that keeps them removes them, in every form the ERP may write them (as they are,
   URL-encoded, in base64).

``describe_connector`` with an empty connector asks what the far side runs. One
connector: :meth:`CommandAnswerer.answer` describes it. Several: the handler
answers ``wire.CommandResult.succeeded(wire.dump(wire.DescribeResponse(connectors=[
describe_adapter(code, adapter_class), ...])))``. The README's *A connector that
runs somewhere else* runs both halves in one process.
"""

from __future__ import annotations

import itertools
import logging
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from erp_connector_sdk.adapter import BaseERPAdapter, PollSkipped, check_totals_request, read_without_warning
from erp_connector_sdk.agent_protocol import (
    CALLER_PROTOCOL_FIELD,
    ERROR_ATTACHMENT_TOO_LARGE,
    ERROR_BILL_WRITE,
    ERROR_DUPLICATE_BILL,
    ERROR_NO_BILL_WRITER,
    ERROR_UNKNOWN_PAGE_TOKEN,
    ERROR_UNRESOLVED_VOUCHER,
    ERROR_UNSUPPORTED_RECORD_KIND,
    CommandType,
)
from erp_connector_sdk.attachments import AttachmentTooLarge, allowed_bytes
from erp_connector_sdk.bills import BaseBillWriter, BillWriteError, DuplicateBillError, UnresolvedVoucher
from erp_connector_sdk.records import ControlFacts, NotTypeable, RecordStream, RecordTombstone, UnsupportedRecordKind
from erp_connector_sdk.types import ErrorPayload, StatusPayload
from erp_connector_sdk.wire import (
    MAX_PAGE_SIZE,
    VOUCHER_OPERATIONS,
    BillWriterDescription,
    BillWriterRequest,
    BillWriterResponse,
    ChangeEntry,
    CommandResult,
    CommitSyncPositionResponse,
    ConnectorDescription,
    DescribeResponse,
    DetectVersionResponse,
    ExtensionFieldsRequest,
    ExtensionFieldsResponse,
    InvoiceStateRequest,
    InvoiceStateResponse,
    ListAttachmentsRequest,
    ListAttachmentsResponse,
    ReadAttachmentRequest,
    ReadAttachmentResponse,
    ReadRecordChangesPage,
    ReadRecordChangesRequest,
    ReadRecordsPage,
    ReadRecordsRequest,
    ReadTotalsRequest,
    ReadTotalsResponse,
    TypedOutcome,
    TypeRecordsRequest,
    TypeRecordsResponse,
    VendorEnvelope,
    VersionDescription,
    WriteRecordRequest,
    WriteRecordStatusRequest,
    WriteRecordStatusResponse,
    answering,
    dump,
)

logger = logging.getLogger(__name__)

#: The commands protocol 1.3 brought: whoever sends one speaks 1.3 at least.
_SINCE_1_3 = frozenset({CommandType.READ_RECORD_CHANGES, CommandType.WRITE_RECORD_STATUS, CommandType.READ_TOTALS})
#: The commands protocol 1.4 brought (0.13.0).
_SINCE_1_4 = frozenset({CommandType.LIST_ATTACHMENTS, CommandType.READ_ATTACHMENT})

#: Seconds an unused ``read_records`` position is kept.
DEFAULT_PAGE_TTL = 300.0


class BadRequest(ValueError):
    """The command's payload is not the shape its command takes."""


class _UnknownPageToken(BadRequest):
    def __init__(self, token: str) -> None:
        super().__init__(f"unknown page token {token[:6]}...: the read expired or was never opened; start it again")


class _NoBillWriter(LookupError):
    pass


def describe_adapter(code: str, adapter: Any, *, name: str = "", bill_writer: Any = None) -> ConnectorDescription:
    """What the connector behind *adapter* (an instance or a class) declares, as the wire carries it.

    *bill_writer* is the connector's bill writer class or instance, when it has one. The
    control facts are read from the class attribute, never by calling a method, so nothing
    is sent anywhere from here. A ``RemoteAdapter`` instance that has already described its
    far side (a relay) carries that far side's facts on, unread; one that has not states none.
    """
    versions = [
        VersionDescription(
            id=v.id, label=v.label, kind=v.kind, status=v.status, is_floor=v.is_floor, wire_schema=v.wire_schema
        )
        for v in getattr(adapter, "supported_versions", ())
    ]
    return ConnectorDescription(
        code=code,
        name=name,
        capabilities=list(getattr(adapter, "capabilities", ())),
        books_read_kinds=sorted(getattr(adapter, "books_read_kinds", ())),
        books_write_kinds=sorted(getattr(adapter, "books_write_kinds", ())),
        supported_versions=versions,
        requires_credentials=bool(getattr(adapter, "requires_credentials", True)),
        bill_writer=describe_bill_writer(bill_writer) if bill_writer is not None else None,
        control_facts=_described_facts(adapter),
        record_status_kinds=sorted(getattr(adapter, "record_status_kinds", ())),
        books_totals_kinds=sorted(getattr(adapter, "books_totals_kinds", ())),
        attachment_kinds=sorted(getattr(adapter, "attachment_kinds", ())),
    )


def _described_facts(adapter: Any) -> Any:
    facts = getattr(adapter, "books_control_facts", None)
    if isinstance(facts, ControlFacts):
        return facts.model_dump(mode="json")
    # A RemoteAdapter that has asked its far side (a relay) passes the far side's facts on as they came,
    # read or not, as it passes on the capabilities and read kinds describe() put on the instance.
    described = getattr(adapter, "__dict__", {}).get("_description")
    return described.control_facts if isinstance(described, ConnectorDescription) else None


def describe_bill_writer(writer: Any) -> BillWriterDescription:
    return BillWriterDescription(
        connector_type=str(getattr(writer, "connector_type", "")),
        tax_code_table=str(getattr(writer, "tax_code_table", "")),
        is_async=bool(getattr(writer, "is_async", False)),
        supports_inbound_credit_note=bool(getattr(writer, "supports_inbound_credit_note", False)),
        writes_po_placeholder=bool(getattr(writer, "writes_po_placeholder", False)),
        supports_source_attachment=bool(getattr(writer, "supports_source_attachment", False)),
        reads_bill_state=bool(getattr(writer, "reads_bill_state", False)),
    )


@dataclass
class _OpenRead:
    caller: str
    kind: str
    records: Iterator[Any]
    expires: float
    #: The cursor read's stream, when the read is one (1.3): its next cursor is on the last page.
    stream: RecordStream | None = None


class CommandAnswerer:
    """Answers commands for one far side. Thread-safe; one instance serves every connection.

    Keep one for the whole far side, not one per request: a paged ``read_records``
    continues on the instance that opened it. *page_ttl* is how long an unused page
    position is kept, in seconds. *clock* is ``time.monotonic`` unless a test hands
    its own. The module docstring says how a web handler uses it.
    """

    def __init__(self, *, page_ttl: float = DEFAULT_PAGE_TTL, clock: Callable[[], float] = time.monotonic) -> None:
        self._page_ttl = page_ttl
        self._clock = clock
        self._reads: dict[str, _OpenRead] = {}
        self._lock = threading.Lock()

    # ── the one entry point ──────────────────────────────

    def answer(
        self,
        adapter: BaseERPAdapter,
        command_type: str,
        payload: dict[str, Any],
        *,
        caller: str = "",
        description: Callable[[], ConnectorDescription] | None = None,
        bill_writer: Callable[[], BaseBillWriter] | None = None,
    ) -> CommandResult:
        """Run *command_type* on *adapter* and say how it went. Never raises for the command's own failures.

        *caller* names who asked (a connection, a token): a ``read_records`` position is
        handed back only to the caller that opened it. *description* answers
        ``describe_connector``; *bill_writer* builds the connector's writer, for
        ``bill_writer``.
        """
        try:
            command = CommandType(command_type)
        except ValueError:
            return CommandResult.unsupported(command_type)
        # The caller's protocol, as it states it: an answer leaves out what it cannot read. A
        # caller that states none speaks 1.2 or older, unless it sent a command a later protocol brought.
        stated = payload.get(CALLER_PROTOCOL_FIELD) if isinstance(payload, dict) else None
        if stated:
            peer: str | None = str(stated)
        elif command in _SINCE_1_4:
            peer = None
        else:
            peer = "1.3" if command in _SINCE_1_3 else "1.2"
        try:
            with answering(peer):
                return self._answer(command, adapter, payload, caller, description, bill_writer)
        except Exception as exc:  # pragma: no cover — _answer answers every failure itself
            logger.exception("Command %s failed", command.value)
            return CommandResult.failed(exc.__class__.__name__, str(exc))

    def _answer(
        self,
        command: CommandType,
        adapter: BaseERPAdapter,
        payload: dict[str, Any],
        caller: str,
        description: Callable[[], ConnectorDescription] | None,
        bill_writer: Callable[[], BaseBillWriter] | None,
    ) -> CommandResult:
        try:
            handler = getattr(self, f"_{command.value}")
            if command is CommandType.DESCRIBE_CONNECTOR:
                result = handler(adapter, payload, description)
            elif command is CommandType.BILL_WRITER:
                result = handler(adapter, payload, bill_writer)
            elif command in (CommandType.READ_RECORDS, CommandType.READ_RECORD_CHANGES):
                result = handler(adapter, payload, caller)
            else:
                result = handler(adapter, payload)
            return CommandResult.succeeded(result)
        except PollSkipped as exc:
            return CommandResult.skipped(exc.reason)
        except AttachmentTooLarge as exc:
            return CommandResult.failed(ERROR_ATTACHMENT_TOO_LARGE, str(exc))
        except UnsupportedRecordKind as exc:
            return CommandResult.failed(ERROR_UNSUPPORTED_RECORD_KIND, str(exc))
        except _UnknownPageToken as exc:
            return CommandResult.failed(ERROR_UNKNOWN_PAGE_TOKEN, str(exc))
        except _NoBillWriter as exc:
            return CommandResult.failed(ERROR_NO_BILL_WRITER, str(exc))
        except (BadRequest, ValidationError, KeyError) as exc:
            return CommandResult.failed("bad_request", f"{command.value}: {exc}")
        except DuplicateBillError as exc:
            return CommandResult.failed(ERROR_DUPLICATE_BILL, str(exc))
        except UnresolvedVoucher as exc:
            return CommandResult.failed(ERROR_UNRESOLVED_VOUCHER, str(exc))
        except BillWriteError as exc:
            return CommandResult.failed(ERROR_BILL_WRITE, str(exc))
        except Exception as exc:
            logger.exception("Command %s failed", command.value)
            return CommandResult.failed(exc.__class__.__name__, str(exc))

    # ── 1.0 ──────────────────────────────────────────────

    @staticmethod
    def _health_check(adapter: BaseERPAdapter, payload: dict) -> dict:
        return dump(adapter.health_check())

    @staticmethod
    def _fetch_invoice(adapter: BaseERPAdapter, payload: dict) -> dict:
        if "raw" in payload:
            return dump(adapter.normalise(payload["raw"]))
        return dump(adapter.fetch_invoice(str(payload["document_id"])))

    @staticmethod
    def _fetch_invoices_since(adapter: BaseERPAdapter, payload: dict) -> dict:
        since = datetime.fromisoformat(payload["since"])
        return {"invoices": [dump(inv) for inv in adapter.fetch_invoices_since(since)]}

    @staticmethod
    def _fetch_invoices_bulk(adapter: BaseERPAdapter, payload: dict) -> dict:
        ids = [str(i) for i in payload.get("document_ids", [])]
        return {"invoices": [dump(inv) for inv in adapter.fetch_invoices_bulk(ids)]}

    @staticmethod
    def _write_status(adapter: BaseERPAdapter, payload: dict) -> dict:
        ack = adapter.write_status(str(payload["document_id"]), StatusPayload(**payload["status"]))
        return {"acknowledged": bool(ack)}

    @staticmethod
    def _write_error(adapter: BaseERPAdapter, payload: dict) -> dict:
        ack = adapter.write_error(str(payload["document_id"]), ErrorPayload(**payload["error"]))
        return {"acknowledged": bool(ack)}

    @staticmethod
    def _discover_entities(adapter: BaseERPAdapter, payload: dict) -> dict:
        # 1.0 asked for extension fields as discover_entities with an entity; still answered.
        if "entity" in payload:
            return {"extension_fields": [dump(f) for f in adapter.discover_extension_fields(payload["entity"])]}
        return {"entities": [dump(e) for e in adapter.discover_entities()]}

    @staticmethod
    def _sample_invoices(adapter: BaseERPAdapter, payload: dict) -> dict:
        return {"invoices": [dump(inv) for inv in adapter.sample_invoices(int(payload.get("count", 20)))]}

    # ── 1.1 ──────────────────────────────────────────────

    @staticmethod
    def _discover_extension_fields(adapter: BaseERPAdapter, payload: dict) -> dict:
        request = ExtensionFieldsRequest.model_validate(payload)
        return dump(ExtensionFieldsResponse(extension_fields=adapter.discover_extension_fields(request.entity)))

    @staticmethod
    def _detect_version(adapter: BaseERPAdapter, payload: dict) -> dict:
        return dump(DetectVersionResponse(version=adapter.detect_version()))

    @staticmethod
    def _commit_sync_position(adapter: BaseERPAdapter, payload: dict) -> dict:
        adapter.commit_sync_position()
        return dump(CommitSyncPositionResponse(committed=True))

    @staticmethod
    def _write_record(adapter: BaseERPAdapter, payload: dict) -> dict:
        request = WriteRecordRequest.model_validate(payload)
        return dump(adapter.write_record(request.record, request.key))

    @staticmethod
    def _invoice_state(adapter: BaseERPAdapter, payload: dict) -> dict:
        invoice = InvoiceStateRequest.model_validate(payload).invoice
        return dump(
            InvoiceStateResponse(
                dispatchable=bool(adapter.is_dispatchable(invoice)), cancelled=bool(adapter.is_cancelled(invoice))
            )
        )

    @staticmethod
    def _describe_connector(
        adapter: BaseERPAdapter, payload: dict, description: Callable[[], ConnectorDescription] | None
    ) -> dict:
        found = description() if description is not None else describe_adapter(adapter.connector_type, adapter)
        return dump(DescribeResponse(connectors=[found]))

    def _read_records(self, adapter: BaseERPAdapter, payload: dict, caller: str) -> dict:
        request = ReadRecordsRequest.model_validate(payload)
        size = min(request.page_size, MAX_PAGE_SIZE)
        open_read = self._continued(request.page_token, caller, request.kind, cursor_read=False)
        if open_read is None:
            # Asked before any record is read: a connector that cannot read the kind refuses here.
            # A 1.1 caller's ``since`` is relayed without a warning here: the caller was warned.
            open_read = _OpenRead(
                caller, request.kind, iter(read_without_warning(adapter, request.kind, request.since)), 0
            )
        page, next_token = self._page(open_read, size)
        return dump(ReadRecordsPage(kind=request.kind, records=page, next_page_token=next_token))

    def _read_record_changes(self, adapter: BaseERPAdapter, payload: dict, caller: str) -> dict:
        request = ReadRecordChangesRequest.model_validate(payload)
        size = min(request.page_size, MAX_PAGE_SIZE)
        open_read = self._continued(request.page_token, caller, request.kind, cursor_read=True)
        if open_read is None:
            stream = adapter.read_records(request.kind, cursor=request.cursor)
            if not isinstance(stream, RecordStream):
                raise BadRequest(f"{adapter.connector_type}'s cursor read did not answer a RecordStream")
            open_read = _OpenRead(caller, request.kind, stream, 0, stream=stream)
        page, next_token = self._page(open_read, size)
        assert open_read.stream is not None  # noqa: S101 — set above, for a cursor read only
        next_cursor = open_read.stream.next_cursor if next_token is None else None
        complete = open_read.stream.complete if next_token is None else None
        return dump(
            ReadRecordChangesPage(
                kind=request.kind,
                entries=[ChangeEntry.of(change) for change in page],
                next_page_token=next_token,
                next_cursor=next_cursor,
                complete=complete,
            )
        )

    def _continued(self, token: str | None, caller: str, kind: str, *, cursor_read: bool) -> _OpenRead | None:
        """The read *token* continues, dropping every expired one; ``None`` when no token is given."""
        now = self._clock()
        with self._lock:
            for held in [t for t, r in self._reads.items() if r.expires <= now]:
                self._reads.pop(held, None)
            if not token:
                return None
            open_read = self._reads.pop(token, None)
        if (
            open_read is None
            or open_read.caller != caller
            or open_read.kind != kind
            or (open_read.stream is not None) != cursor_read
        ):
            raise _UnknownPageToken(token)
        return open_read

    def _page(self, open_read: _OpenRead, size: int) -> tuple[list[Any], str | None]:
        """Up to *size* entries of *open_read*, and the token of the next page when there may be more."""
        page = list(itertools.islice(open_read.records, size))
        next_token: str | None = None
        if len(page) == size:
            # There may be more. Peek one so the last page says it is the last.
            peeked = list(itertools.islice(open_read.records, 1))
            if peeked:
                open_read.records = itertools.chain(peeked, open_read.records)
                next_token = secrets.token_urlsafe(18)
                open_read.expires = self._clock() + self._page_ttl
                with self._lock:
                    self._reads[next_token] = open_read
        return page, next_token

    def open_reads(self) -> int:
        """How many paged reads are held. For a test, and a heartbeat's counts."""
        with self._lock:
            return len(self._reads)

    @staticmethod
    def _bill_writer(adapter: BaseERPAdapter, payload: dict, build: Callable[[], BaseBillWriter] | None) -> dict:
        request = BillWriterRequest.model_validate(payload)
        if build is None:
            raise _NoBillWriter(f"{adapter.connector_type or type(adapter).__name__} has no bill writer")
        writer = build()
        op = request.operation
        if op in VOUCHER_OPERATIONS and request.voucher is None:
            raise BadRequest(f"{op} takes a voucher")
        answer = BillWriterResponse(operation=op)
        if op == "describe":
            answer.writer = describe_bill_writer(writer)
        elif op == "list_vendors":
            answer.vendors = [VendorEnvelope.of(v) for v in writer.list_vendors()]
        elif op == "create_vendor":
            answer.vendor_ref = writer.create_vendor(
                name=request.name, tax_id=request.tax_id, postal_code=request.postal_code, address=request.address
            )
        elif op == "backfill_vendor_address":
            answer.written = bool(
                writer.backfill_vendor_address(vendor_ref=request.vendor_ref, address=request.address)
            )
        elif op == "write_bill":
            answer.erp_id = writer.write_bill(voucher=request.voucher)  # type: ignore[arg-type]
        elif op == "write_credit_note":
            answer.erp_id = writer.write_credit_note(voucher=request.voucher)  # type: ignore[arg-type]
        elif op == "write_po_placeholder":
            answer.erp_id = writer.write_po_placeholder(voucher=request.voucher)  # type: ignore[arg-type]
        elif op == "reserve_request_id":
            answer.request_id = writer.reserve_request_id()
        elif op == "enqueue_bill":
            answer.request_id = writer.enqueue_bill(
                voucher=request.voucher,  # type: ignore[arg-type]
                inbound_record_id=request.inbound_record_id,
                request_id=request.request_id,
            )
        elif op == "enqueue_po_placeholder":
            queued = writer.enqueue_po_placeholder(
                voucher=request.voucher,  # type: ignore[arg-type]
                inbound_record_id=request.inbound_record_id,
                request_id=request.request_id,
            )
            answer.request_id, answer.existing_po_id = queued.request_id, queued.existing_po_id
        elif op == "attach_source_document":
            writer.attach_source_document(
                request.erp_bill_id, source_document=request.source_document, source_ref=request.source_ref
            )
        elif op == "read_bill_state":
            answer.state = writer.read_bill_state(request.erp_bill_id)
        return dump(answer)

    # ── 1.2 ──────────────────────────────────────────────

    @staticmethod
    def _type_records(adapter: BaseERPAdapter, payload: dict) -> dict:
        # A record with no typed form is data in the answer; a kind the connector does not type
        # fails the command (unsupported_record_kind). Nothing is logged per record.
        request = TypeRecordsRequest.model_validate(payload)
        results = []
        for raw, out in zip(request.records, adapter.typed_records(request.records), strict=True):
            if isinstance(out, RecordTombstone):  # never asked for: only raw records are sent to be typed
                raise BadRequest("type_records takes raw records, not tombstones")
            if isinstance(out, NotTypeable):
                results.append(TypedOutcome(kind=raw.kind, erp_id=raw.erp_id, not_typeable=out.reason, label=out.label))
            else:
                results.append(TypedOutcome(kind=raw.kind, erp_id=raw.erp_id, record=out))
        return dump(TypeRecordsResponse(results=results))

    # ── 1.3 ──────────────────────────────────────────────

    @staticmethod
    def _write_record_status(adapter: BaseERPAdapter, payload: dict) -> dict:
        request = WriteRecordStatusRequest.model_validate(payload)
        result = adapter.write_record_status(
            request.kind, request.source_ref, request.status, expected_revision=request.expected_revision
        )
        return dump(WriteRecordStatusResponse(result=result))

    @staticmethod
    def _read_totals(adapter: BaseERPAdapter, payload: dict) -> dict:
        request = ReadTotalsRequest.model_validate(payload)
        # The request is checked here, as the connector would: an undeclared kind answers
        # unsupported_record_kind, an unknown grouping bad_request. What the connector raises
        # after that is its own failure, logged and answered by its class, never the caller's.
        try:
            check_totals_request(adapter, request.kind, request.group_by)
        except ValueError as exc:
            if isinstance(exc, UnsupportedRecordKind):
                raise
            raise BadRequest(str(exc)) from exc
        totals = adapter.read_totals(request.kind, request.period, request.group_by)
        return dump(ReadTotalsResponse(totals=totals))

    # ── 1.4 ──────────────────────────────────────────────

    @staticmethod
    def _attachment_request(adapter: BaseERPAdapter, kind: str) -> None:
        # Checked here, as for totals: an undeclared kind is unsupported_record_kind, never a call.
        if not adapter.lists_attachments(kind):
            raise UnsupportedRecordKind(adapter.connector_type or type(adapter).__name__, kind, "list attachments of")

    @classmethod
    def _list_attachments(cls, adapter: BaseERPAdapter, payload: dict) -> dict:
        request = ListAttachmentsRequest.model_validate(payload)
        cls._attachment_request(adapter, request.kind)
        found = adapter.list_attachments(request.kind, request.source_ref)
        return dump(ListAttachmentsResponse(attachments=found))

    @classmethod
    def _read_attachment(cls, adapter: BaseERPAdapter, payload: dict) -> dict:
        request = ReadAttachmentRequest.model_validate(payload)
        cls._attachment_request(adapter, request.kind)
        limit = allowed_bytes(request.max_bytes)
        content = adapter.read_attachment(request.kind, request.source_ref, request.attachment_id, max_bytes=limit)
        if len(content.content) > limit:
            # A connector that read past the limit is refused here too: the caller never gets more than it allowed.
            raise AttachmentTooLarge(request.attachment_id, len(content.content), limit)
        return dump(ReadAttachmentResponse(content=content))


__all__ = [
    "DEFAULT_PAGE_TTL",
    "BadRequest",
    "CommandAnswerer",
    "describe_adapter",
    "describe_bill_writer",
]
