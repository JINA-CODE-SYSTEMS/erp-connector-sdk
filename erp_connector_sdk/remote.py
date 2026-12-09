"""A connector that runs somewhere else, reached over the wire.

An application that uses a connector does not need the connector's code. The
connector can run on an edge agent inside the customer's own network, or on a
hosted service, and the application holds a :class:`RemoteAdapter` instead: a
:class:`~erp_connector_sdk.adapter.BaseERPAdapter` with no ERP code, whose every
call is sent as a command (:mod:`erp_connector_sdk.agent_protocol`) and whose
answers come back as the SDK's own types. A host's code does not change between
the two: it gets the adapter from its registry, authenticates it and calls it.

Three pieces:

* :class:`RemoteAdapter`: the adapter. It sends each command through the host's
  port :func:`erp_connector_sdk.host.agent_command`, or through a commander
  given to its class (:func:`remote_adapter_class`).
* :class:`HttpsCommander`: a commander that posts one command to a base URL and
  returns the answer. The base URL is configuration: a gateway, or
  ``https://<agent>.<client>.internal`` for an agent in local mode.
* :func:`register_remote_connectors`: registers a manifest per connector code the
  far side runs, so ``registry.get_adapter("zoho_books")`` answers a remote
  adapter for it.

What the adapter is configured with
-----------------------------------
``authenticate(credentials, connection_id=None)`` reads only where to send:

* ``remote_connector_type``: the connector's code on the far side. Optional when
  the class was made for one code by :func:`remote_adapter_class`.
* ``agent_id``: the agent that runs it, when the far side is a gateway in front
  of several agents. Empty for a hosted connection or an agent reached directly.
* ``connection``: the far side's own id for the connection (the wire field's
  name, :data:`~erp_connector_sdk.agent_protocol.CONNECTION_FIELD`, is read too).
  Defaults to the host's ``connection_id``.
* ``timeout_seconds``: per call.

Nothing else is kept or sent: ERP credentials live on the far side.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections import OrderedDict
from collections.abc import Callable, Generator, Iterable, Iterator
from datetime import UTC, datetime
from typing import Any, ClassVar

from pydantic import BaseModel, ValidationError

from erp_connector_sdk.adapter import BaseERPAdapter, PollSkipped, connection_of, with_host_extras
from erp_connector_sdk.agent_protocol import (
    CALLER_PROTOCOL_FIELD,
    CONNECTION_FIELD,
    CONNECTOR_FIELD,
    ERROR_ATTACHMENT_TOO_LARGE,
    ERROR_BILL_WRITE,
    ERROR_DUPLICATE_BILL,
    ERROR_NO_BILL_WRITER,
    ERROR_POLL_SKIPPED,
    ERROR_UNAUTHORISED,
    ERROR_UNKNOWN_COMMAND,
    ERROR_UNRESOLVED_VOUCHER,
    ERROR_UNSUPPORTED_COMMAND,
    ERROR_UNSUPPORTED_RECORD_KIND,
    PROTOCOL_HEADER,
    PROTOCOL_VERSION,
    AgentCommandFailed,
    AgentCommandSkipped,
    AgentCommandUnsupported,
    AgentDispatchError,
    AgentOfflineError,
    CommandStatus,
    CommandType,
    parse_protocol,
)
from erp_connector_sdk.attachments import Attachment, AttachmentContent, AttachmentTooLarge, allowed_bytes
from erp_connector_sdk.auth import AuthSession
from erp_connector_sdk.bills import (
    BaseBillWriter,
    BillState,
    BillWriteError,
    DuplicateBillError,
    ExistingVendor,
    POPlaceholderEnqueue,
    PurchaseVoucher,
    UnresolvedVoucher,
)
from erp_connector_sdk.capabilities import DISCOVERY, ERROR_WB, FETCH, NORMALISE, POLL, STATUS_WB
from erp_connector_sdk.host import agent_capabilities, agent_command
from erp_connector_sdk.invoice import NormalisedInvoice
from erp_connector_sdk.manifest import ConnectorManifest
from erp_connector_sdk.records import (
    REFUSED_UNSUPPORTED_KIND,
    BookRecord,
    ControlFacts,
    NotTypeable,
    Period,
    RawRecord,
    RecordChange,
    RecordStatus,
    RecordStream,
    RecordTombstone,
    RecordTotal,
    TypedRecord,
    UnsupportedRecordKind,
    WriteKey,
    WriteResult,  # noqa: PLC2701 — the one version rule
)
from erp_connector_sdk.types import (
    EntityMetadata,
    ErrorPayload,
    FieldMetadata,
    HealthStatus,
    HealthStatusEnum,
    StatusPayload,
)
from erp_connector_sdk.versions import SourceVersion
from erp_connector_sdk.wire import (
    DEFAULT_PAGE_SIZE,
    MAX_TYPE_RECORDS,
    BillWriterDescription,
    BillWriterRequest,
    BillWriterResponse,
    CommandRequest,
    CommandResult,
    ConnectorDescription,
    DescribeResponse,
    DetectVersionResponse,
    ExtensionFieldsResponse,
    InvoiceStateResponse,
    ListAttachmentsRequest,
    ListAttachmentsResponse,
    ReadAttachmentRequest,
    ReadAttachmentResponse,
    ReadRecordChangesPage,
    ReadRecordChangesRequest,
    ReadRecordsPage,
    ReadTotalsRequest,
    ReadTotalsResponse,
    TypeRecordsRequest,
    TypeRecordsResponse,
    WriteRecordStatusRequest,
    WriteRecordStatusResponse,
    dump,
)

logger = logging.getLogger(__name__)

#: ``commander(agent_id, command, payload, timeout) -> dict``: the shape of
#: :data:`erp_connector_sdk.host.AgentCommander`.
Commander = Callable[[str, str, dict[str, Any], float], dict[str, Any]]


def _unsupported(exc: AgentDispatchError) -> bool:
    """Whether *exc* says the far side does not know the command, in either protocol version's words."""
    if isinstance(exc, AgentCommandUnsupported):
        return True
    if isinstance(exc, AgentCommandFailed):
        return exc.code in (ERROR_UNSUPPORTED_COMMAND, ERROR_UNKNOWN_COMMAND)
    # A port written to the 1.0 contract raises a plain AgentDispatchError, with the agent's error code in its text.
    return not isinstance(exc, AgentOfflineError) and any(
        code in str(exc) for code in (ERROR_UNSUPPORTED_COMMAND, ERROR_UNKNOWN_COMMAND)
    )


class RemoteAdapter(BaseERPAdapter):
    """An adapter whose connector runs on the far side of the wire. See the module docstring."""

    connector_type = "remote"
    #: What every far side answers (protocol 1.0). The rest is what the far side's connector declares.
    capabilities: tuple[str, ...] = (FETCH, POLL, NORMALISE, DISCOVERY, STATUS_WB, ERROR_WB)

    DEFAULT_TIMEOUT = 30.0
    #: The connector code on the far side, for a class made for one code.
    remote_code: ClassVar[str] = ""
    #: A commander for this class; ``None`` sends through the host's port.
    commander: ClassVar[Commander | None] = None
    #: How many records a ``read_records`` page asks for.
    page_size: ClassVar[int] = DEFAULT_PAGE_SIZE
    #: How many records one ``type_records`` command carries.
    type_batch: ClassVar[int] = MAX_TYPE_RECORDS
    #: Whether ``authenticate`` refuses a configuration with no agent (the 1.0 proxy's rule).
    requires_agent: ClassVar[bool] = False

    def __init__(self) -> None:
        self._agent_id = ""
        self._remote_connector_type = self.remote_code
        self._connection = ""
        self._timeout = self.DEFAULT_TIMEOUT

    # ── lifecycle ──────────────────────────────────────────

    def authenticate(self, credentials: dict, connection_id: str | None = None) -> AuthSession:
        self._agent_id = str(credentials.get("agent_id", "") or "")
        self._remote_connector_type = str(credentials.get("remote_connector_type", "") or self.remote_code)
        far_id = credentials.get("connection", "") or credentials.get(CONNECTION_FIELD, "") or connection_id
        self._connection = str(far_id or "")
        self._timeout = float(credentials.get("timeout_seconds", self.DEFAULT_TIMEOUT))
        if not self._remote_connector_type or (self.requires_agent and not self._agent_id):
            needs = "'agent_id' and 'remote_connector_type'" if self.requires_agent else "'remote_connector_type'"
            raise ValueError(f"{type(self).__name__} requires {needs}")
        return AuthSession(access_token="remote", token_type="none")  # noqa: S106 — not a secret: a marker

    # ── sending ────────────────────────────────────────────

    def _dispatch(self, command: CommandType, payload: dict) -> dict:
        envelope = {
            CONNECTOR_FIELD: self._remote_connector_type,
            CONNECTION_FIELD: self._connection,
            CALLER_PROTOCOL_FIELD: PROTOCOL_VERSION,
            **payload,
        }
        commander = type(self).commander
        if commander is not None:
            return commander(self._agent_id, str(command), envelope, self._timeout)
        return agent_command(self._agent_id, command, envelope, timeout=self._timeout)

    # ── what the far side declares ────────────────────────

    def describe(self) -> ConnectorDescription | None:
        """What the far side's connector declares, asked once; ``None`` from a far side older than 1.1."""
        cached = self.__dict__.get("_description", _UNASKED)
        if cached is not _UNASKED:
            return cached  # type: ignore[no-any-return]
        found: ConnectorDescription | None = None
        try:
            data = self._dispatch(CommandType.DESCRIBE_CONNECTOR, {})
            response = DescribeResponse.model_validate(data)
            self.__dict__["_far_protocol"] = response.protocol
            described = response.connectors
            found = next((d for d in described if d.code == self._remote_connector_type), None)
            if found is None and len(described) == 1:
                found = described[0]
        except AgentDispatchError as exc:
            if not _unsupported(exc):
                # Not answered this time (offline, timed out, a gateway that reports failures in its
                # own words): answer from the 1.0 set now, and ask again next time.
                logger.warning("%s: describe_connector was not answered: %s", self._remote_connector_type, exc)
                self.__dict__["_describe_error"] = exc
                return None
        self.__dict__["_description"] = found
        if found is not None:
            # The instance now declares what the far side declares; the class keeps the 1.0 set.
            self.capabilities = tuple(found.capabilities)
            self.books_read_kinds = frozenset(found.books_read_kinds)
            self.books_write_kinds = frozenset(found.books_write_kinds)
            self.record_status_kinds = frozenset(found.record_status_kinds)
            self.books_totals_kinds = frozenset(found.books_totals_kinds)
            self.attachment_kinds = frozenset(found.attachment_kinds)
            self.requires_credentials = found.requires_credentials
            self.supported_versions = tuple(
                SourceVersion(
                    id=v.id, label=v.label, kind=v.kind, status=v.status, is_floor=v.is_floor, wire_schema=v.wire_schema
                )
                for v in found.supported_versions
            )
        return found

    def supports(self, capability: str) -> bool:
        # No I/O here, as before 1.1: a host asks supports() often and expects a quick answer. What the far
        # side declares is used once it has been asked (describe(), or a books question below).
        described = self.__dict__.get("_description", _UNASKED)
        if described is not _UNASKED and described is not None:
            return capability in self.capabilities
        if capability in type(self).capabilities:
            return True
        if not self._agent_id:
            return False
        # A 1.0 far side: what the agent advertised is the host's record of it.
        return capability in agent_capabilities(self._agent_id, self._remote_connector_type)

    def _described_or_raise(self) -> None:
        """Ask the far side what it declares. Not answered (offline, timed out) raises: "reads nothing"
        must not be mistaken for "could not ask". A 1.0 far side answers from the 1.0 set."""
        if self.describe() is None and "_description" not in self.__dict__:
            raise self.__dict__["_describe_error"]

    def reads_records(self, kind: str) -> bool:
        self._described_or_raise()
        return super().reads_records(kind)

    def writes_records(self, kind: str) -> bool:
        self._described_or_raise()
        return super().writes_records(kind)

    def reads_changes(self, kind: str) -> bool:
        self._described_or_raise()
        return super().reads_changes(kind)

    def writes_record_status(self, kind: str) -> bool:
        self._described_or_raise()
        return super().writes_record_status(kind)

    def totals_kinds(self) -> frozenset[str]:
        self._described_or_raise()
        return super().totals_kinds()

    def lists_attachments(self, kind: str) -> bool:
        self._described_or_raise()
        return super().lists_attachments(kind)

    def control_facts(self) -> ControlFacts | None:
        """The far side's connector's control facts, read from its description once.

        Not answered (offline, timed out) raises, as :meth:`reads_records` does. A far
        side older than 1.2, or a connector that states none, answers ``None``. Facts this
        SDK cannot read raise :class:`AgentDispatchError` here, and only here: the rest of
        the description is still used. They are never copied onto the class, because a
        class registered once is kept as it is.
        """
        cached = self.__dict__.get("_control_facts", _UNASKED)
        if cached is not _UNASKED:
            return cached  # type: ignore[no-any-return]
        self._described_or_raise()
        described = self.describe()
        facts: ControlFacts | None = None
        if described is not None and described.control_facts is not None:
            try:
                facts = ControlFacts.model_validate(described.control_facts)
            except ValidationError as exc:
                raise AgentDispatchError(
                    f"{self._remote_connector_type}'s control facts are not readable by this SDK: {exc}"
                ) from exc
        self.__dict__["_control_facts"] = facts
        return facts

    # ── health ─────────────────────────────────────────────

    def health_check(self) -> HealthStatus:
        try:
            data = self._dispatch(CommandType.HEALTH_CHECK, {})
        except AgentOfflineError as exc:
            return HealthStatus(
                status=HealthStatusEnum.DISCONNECTED, latency_ms=0, message=str(exc), checked_at=datetime.now(UTC)
            )
        except AgentDispatchError as exc:
            return HealthStatus(
                status=HealthStatusEnum.DEGRADED, latency_ms=0, message=str(exc), checked_at=datetime.now(UTC)
            )
        return HealthStatus(
            status=HealthStatusEnum(data.get("status", "healthy")),
            latency_ms=int(data.get("latency_ms", 0)),
            message=data.get("message", ""),
            checked_at=datetime.now(UTC),
            details=data.get("details", {}),
        )

    def detect_version(self) -> str | None:
        try:
            data = self._dispatch(CommandType.DETECT_VERSION, {})
        except AgentDispatchError as exc:
            if _unsupported(exc):
                return None  # a 1.0 far side cannot say: the honest "does not detect"
            raise
        return DetectVersionResponse.model_validate(data).version

    # ── invoices ───────────────────────────────────────────

    def fetch_invoice(self, document_id: str) -> NormalisedInvoice:
        data = self._dispatch(CommandType.FETCH_INVOICE, {"document_id": document_id})
        return NormalisedInvoice.model_validate(data)

    def fetch_invoices_since(self, since: datetime) -> list[NormalisedInvoice]:
        try:
            data = self._dispatch(CommandType.FETCH_INVOICES_SINCE, {"since": since.isoformat()})
        except AgentCommandSkipped as exc:
            raise PollSkipped(exc.reason) from exc
        except AgentCommandFailed as exc:
            if exc.code == ERROR_POLL_SKIPPED:  # a host port that reports a skip as a failure with its code
                raise PollSkipped(exc.message) from exc
            raise
        return [NormalisedInvoice.model_validate(item) for item in data.get("invoices", [])]

    def fetch_invoices_bulk(self, document_ids: list[str]) -> list[NormalisedInvoice]:
        data = self._dispatch(CommandType.FETCH_INVOICES_BULK, {"document_ids": list(document_ids)})
        return [NormalisedInvoice.model_validate(item) for item in data.get("invoices", [])]

    def sample_invoices(self, count: int = 20) -> list[NormalisedInvoice]:
        data = self._dispatch(CommandType.SAMPLE_INVOICES, {"count": count})
        return [NormalisedInvoice.model_validate(item) for item in data.get("invoices", [])]

    def normalise(self, raw_data: dict) -> NormalisedInvoice:
        # The far side normalises; a raw document handed in here goes there and back.
        data = self._dispatch(CommandType.FETCH_INVOICE, {"raw": raw_data})
        return NormalisedInvoice.model_validate(data)

    def commit_sync_position(self) -> None:
        try:
            self._dispatch(CommandType.COMMIT_SYNC_POSITION, {})
        except AgentDispatchError as exc:
            if not _unsupported(exc):
                raise
            # A 1.0 far side commits on its own after a fetch; there is nothing to ask it.

    # ── finality: judged by the far side's connector, once per invoice ──

    def _invoice_state(self, invoice: NormalisedInvoice) -> InvoiceStateResponse | None:
        key = hashlib.sha256(json.dumps(dump(invoice), sort_keys=True).encode()).hexdigest()
        cache: OrderedDict[str, InvoiceStateResponse | None] = self.__dict__.setdefault("_states", OrderedDict())
        if key in cache:
            return cache[key]
        state: InvoiceStateResponse | None = None
        try:
            state = InvoiceStateResponse.model_validate(
                self._dispatch(CommandType.INVOICE_STATE, {"invoice": dump(invoice)})
            )
        except AgentDispatchError as exc:
            if not _unsupported(exc):
                raise
        cache[key] = state
        while len(cache) > 1024:
            cache.popitem(last=False)
        return state

    def is_dispatchable(self, normalised: NormalisedInvoice) -> bool:
        state = self._invoice_state(normalised)
        return True if state is None else state.dispatchable  # a 1.0 far side: the base class's open default

    def is_cancelled(self, normalised: NormalisedInvoice) -> bool:
        state = self._invoice_state(normalised)
        return False if state is None else state.cancelled

    # ── discovery ──────────────────────────────────────────

    def discover_entities(self) -> list[EntityMetadata]:
        data = self._dispatch(CommandType.DISCOVER_ENTITIES, {})
        return [EntityMetadata.model_validate(item) for item in data.get("entities", [])]

    def discover_extension_fields(self, entity: str) -> list[FieldMetadata]:
        try:
            data = self._dispatch(CommandType.DISCOVER_EXTENSION_FIELDS, {"entity": entity})
        except AgentDispatchError as exc:
            if not _unsupported(exc):
                raise
            data = self._dispatch(CommandType.DISCOVER_ENTITIES, {"entity": entity})  # how 1.0 asked
        return ExtensionFieldsResponse.model_validate(data).extension_fields

    # ── write-back ─────────────────────────────────────────

    def write_status(self, document_id: str, status: StatusPayload) -> bool:
        try:
            data = self._dispatch(CommandType.WRITE_STATUS, {"document_id": document_id, "status": dump(status)})
        except AgentDispatchError as exc:
            logger.warning("write_status on the far side failed: %s", exc)
            return False
        return bool(data.get("acknowledged", False))

    def write_error(self, document_id: str, error: ErrorPayload) -> bool:
        try:
            data = self._dispatch(CommandType.WRITE_ERROR, {"document_id": document_id, "error": dump(error)})
        except AgentDispatchError as exc:
            logger.warning("write_error on the far side failed: %s", exc)
            return False
        return bool(data.get("acknowledged", False))

    # ── whole books ────────────────────────────────────────

    def read_records(
        self, kind: str, *, since: datetime | None = None, cursor: str | None = None
    ) -> Iterator[RawRecord] | RecordStream:
        """Every *kind* record, a page at a time. The first page is asked for when the read starts.

        From a cursor, ``read_record_changes`` (1.3): records and tombstones in the order the
        far side read them, and the next cursor from its last page. A far side older than 1.3
        cannot read from a cursor: ``UnsupportedRecordKind`` is raised, never a whole read
        passed off as the changes.
        """
        if cursor is not None:
            changes = self._changes_page(dump(ReadRecordChangesRequest(kind=kind, cursor=cursor)))
            return RecordStream(kind, cursor, self._change_pages(kind, changes))
        first = self._read_page({"kind": kind, "since": since.isoformat() if since else None})
        return self._pages(kind, first)

    def _changes_page(self, payload: dict) -> ReadRecordChangesPage:
        try:
            data = self._dispatch(CommandType.READ_RECORD_CHANGES, {**payload, "page_size": self.page_size})
        except AgentDispatchError as exc:
            if isinstance(exc, AgentCommandFailed) and exc.code == ERROR_UNSUPPORTED_RECORD_KIND:
                raise UnsupportedRecordKind(self._remote_connector_type, payload["kind"], "read from a cursor") from exc
            if _unsupported(exc):
                refused = UnsupportedRecordKind(self._remote_connector_type, payload["kind"], "read from a cursor")
                refused.args = (f"{refused} (the far side is older than protocol 1.3)",)
                raise refused from exc
            raise
        try:
            return ReadRecordChangesPage.model_validate(data)
        except ValidationError as exc:
            raise AgentDispatchError(
                f"{self._remote_connector_type}'s read_record_changes answer is not readable by this SDK: {exc}"
            ) from exc

    def _change_pages(self, kind: str, page: ReadRecordChangesPage) -> Generator[RecordChange, None, str | None]:
        while True:
            yield from (entry.change() for entry in page.entries)
            if not page.next_page_token:
                # A far side that stopped short says so: the stream is then not complete, and keeps its cursor.
                return None if page.complete is False else page.next_cursor
            page = self._changes_page({"kind": kind, "page_token": page.next_page_token})

    def _read_page(self, payload: dict) -> ReadRecordsPage:
        try:
            data = self._dispatch(CommandType.READ_RECORDS, {**payload, "page_size": self.page_size})
        except AgentCommandFailed as exc:
            if exc.code == ERROR_UNSUPPORTED_RECORD_KIND or _unsupported(exc):
                raise UnsupportedRecordKind(self._remote_connector_type, payload["kind"], "read") from exc
            raise
        return ReadRecordsPage.model_validate(data)

    def _pages(self, kind: str, page: ReadRecordsPage) -> Iterator[RawRecord]:
        while True:
            yield from page.records
            if not page.next_page_token:
                return
            page = self._read_page({"kind": kind, "page_token": page.next_page_token})

    def typed_record(self, record: RawRecord) -> TypedRecord:
        """*record* typed by the far side's connector: one ``type_records`` command."""
        out = next(iter(self.typed_records([record])))
        if isinstance(out, NotTypeable):
            raise out
        if isinstance(out, RecordTombstone):  # a raw record was sent; it cannot come back as one
            raise AgentDispatchError("type_records answered a tombstone for a raw record")
        return out

    def typed_records(
        self, records: Iterable[RawRecord] | Iterable[RecordChange]
    ) -> Iterator[TypedRecord | NotTypeable | RecordTombstone]:
        """*records* typed by the far side's connector, :attr:`type_batch` to a command, in order.

        A tombstone among them is yielded as it is, in its place, and never sent.

        A far side older than 1.2 cannot type: ``UnsupportedRecordKind`` is raised, and
        nothing is typed here instead. A ``NotTypeable`` carries the far side's kind, id,
        reason and label, so its message reads as in process; it is this SDK's class, not
        a connector's subclass. An answer this SDK cannot read raises ``AgentDispatchError``.
        """
        batch = max(1, min(self.type_batch, MAX_TYPE_RECORDS))  # no command carries more than a far side takes
        chunk: list[RawRecord] = []
        for record in records:
            if isinstance(record, RecordTombstone):
                if chunk:
                    yield from self._type_chunk(chunk)
                    chunk = []
                yield record
                continue
            chunk.append(record)
            if len(chunk) >= batch:
                yield from self._type_chunk(chunk)
                chunk = []
        if chunk:
            yield from self._type_chunk(chunk)

    def _type_chunk(self, chunk: list[RawRecord]) -> list[TypedRecord | NotTypeable]:
        try:
            data = self._dispatch(CommandType.TYPE_RECORDS, dump(TypeRecordsRequest(records=chunk)))
        except AgentDispatchError as exc:
            if isinstance(exc, AgentCommandFailed) and exc.code == ERROR_UNSUPPORTED_RECORD_KIND:
                # The far side's message names the kind it does not type; the first record's otherwise.
                kind = next((r.kind for r in chunk if f"{r.kind!r}" in exc.message), chunk[0].kind)
                raise UnsupportedRecordKind(self._remote_connector_type, kind, "type") from exc
            if _unsupported(exc):
                refused = UnsupportedRecordKind(self._remote_connector_type, chunk[0].kind, "type")
                refused.args = (f"{refused} (the far side is older than protocol 1.2)",)
                raise refused from exc
            raise
        try:
            results = TypeRecordsResponse.model_validate(data).results
        except ValidationError as exc:
            # A record typed as another kind, an outcome both typed and not, a typed shape a newer SDK
            # added a field to: the documented error, never pydantic's.
            raise AgentDispatchError(
                f"{self._remote_connector_type}'s type_records answer is not readable by this SDK: {exc}"
            ) from exc
        if len(results) != len(chunk) or any(
            (outcome.kind, outcome.erp_id) != (raw.kind, raw.erp_id)
            for outcome, raw in zip(results, chunk, strict=True)
        ):
            raise AgentDispatchError("type_records answered for records it was not asked about")
        typed: list[TypedRecord | NotTypeable] = []
        for raw, outcome in zip(chunk, results, strict=True):
            if outcome.record is not None:
                # The host's own fields for it (0.13.0) are this side's, never the far side's.
                typed.append(with_host_extras(outcome.record, connection_of(self)))
            else:
                # Built from the caller's own raw record: only the reason and the label came over the wire.
                typed.append(NotTypeable(raw, outcome.not_typeable or "", label=outcome.label or self._label()))
        return typed

    def _label(self) -> str:
        """The far side's name for its connector, for an outcome that came without the connector's label."""
        described = self.describe()
        return (described.name if described is not None else "") or self._remote_connector_type

    def far_protocol(self) -> str | None:
        """The protocol the far side states, asked once with :meth:`describe`; ``None`` when not known."""
        self.describe()
        found = self.__dict__.get("_far_protocol")
        return str(found) if found else None

    def write_record(self, record: BookRecord, key: WriteKey) -> WriteResult:
        far = self.far_protocol()
        if far is not None:
            # An older far side refuses a field it does not know. Its revision is the source ERP's
            # and means nothing to the target; anything else would be lost, so it is refused here,
            # by name, rather than written in part.
            lost = [name for name in record.fields_lost_to(far) if name != "revision"]
            if lost:
                needed = max((record.later_field_protocol(n) for n in lost), key=parse_protocol)
                return WriteResult.refused(
                    REFUSED_UNSUPPORTED_KIND,
                    f"the far side speaks protocol {far}, older than {needed}, and cannot hold {', '.join(lost)}",
                )
        try:
            data = self._dispatch(
                CommandType.WRITE_RECORD, {"record": dump(record, peer=far), "key": dump(key, peer=far)}
            )
        except AgentDispatchError as exc:
            if _unsupported(exc):
                return super().write_record(record, key)  # the base class's refusal: unsupported_kind
            raise
        return WriteResult.model_validate(data)

    # ── the purchase side (1.3) ────────────────────────────

    def write_record_status(
        self, kind: str, source_ref: str, status: RecordStatus, *, expected_revision: str | None = None
    ) -> WriteResult:
        """Sent as ``write_record_status``. A far side older than 1.3: ``REFUSED_UNSUPPORTED_KIND``.

        The connector's own refusals arrive in its ``WriteResult``. Any other failure (an agent
        offline, a timeout, a far side that failed) says nothing of whether the status was written,
        so it raises :class:`~erp_connector_sdk.agent_protocol.AgentDispatchError`, as
        :meth:`write_record` does: the host retries, and the same status twice is written once.
        """
        request = WriteRecordStatusRequest(
            kind=kind, source_ref=source_ref, status=status, expected_revision=expected_revision
        )
        try:
            data = self._dispatch(CommandType.WRITE_RECORD_STATUS, dump(request))
        except AgentDispatchError as exc:
            if not _unsupported(exc):
                raise
            logger.warning("write_record_status was not made: the far side is older than protocol 1.3")
            return WriteResult.refused(REFUSED_UNSUPPORTED_KIND, "the far side is older than protocol 1.3")
        try:
            return WriteRecordStatusResponse.model_validate(data).result
        except ValidationError as exc:
            raise AgentDispatchError(
                f"{self._remote_connector_type}'s write_record_status answer is not readable by this SDK"
            ) from exc

    def read_totals(self, kind: str, period: Period, group_by: str = "party") -> list[RecordTotal]:
        """Sent as ``read_totals``. A far side older than 1.3, or a kind it does not total: ``UnsupportedRecordKind``."""
        request = ReadTotalsRequest(kind=kind, period=period, group_by=group_by)
        try:
            data = self._dispatch(CommandType.READ_TOTALS, dump(request))
        except AgentDispatchError as exc:
            if isinstance(exc, AgentCommandFailed) and exc.code == ERROR_UNSUPPORTED_RECORD_KIND:
                raise UnsupportedRecordKind(self._remote_connector_type, kind, "total") from exc
            if _unsupported(exc):
                refused = UnsupportedRecordKind(self._remote_connector_type, kind, "total")
                refused.args = (f"{refused} (the far side is older than protocol 1.3)",)
                raise refused from exc
            raise
        try:
            return ReadTotalsResponse.model_validate(data).totals
        except ValidationError as exc:
            raise AgentDispatchError(
                f"{self._remote_connector_type}'s read_totals answer is not readable by this SDK: {exc}"
            ) from exc

    # ── files attached to a record (1.4) ───────────────────

    def _attachment_command(self, command: CommandType, request: BaseModel, kind: str, verb: str) -> dict:
        try:
            return self._dispatch(command, dump(request))
        except AgentDispatchError as exc:
            if isinstance(exc, AgentCommandFailed) and exc.code == ERROR_UNSUPPORTED_RECORD_KIND:
                raise UnsupportedRecordKind(self._remote_connector_type, kind, verb) from exc
            if isinstance(exc, AgentCommandFailed) and exc.code == ERROR_ATTACHMENT_TOO_LARGE:
                held = getattr(request, "attachment_id", "")
                limit = allowed_bytes(getattr(request, "max_bytes", None))
                refused = AttachmentTooLarge(held, None, limit)
                refused.args = (exc.message or str(refused),)
                raise refused from exc
            if _unsupported(exc):
                refused_kind = UnsupportedRecordKind(self._remote_connector_type, kind, verb)
                refused_kind.args = (f"{refused_kind} (the far side is older than protocol 1.4)",)
                raise refused_kind from exc
            raise

    def list_attachments(self, kind: str, source_ref: str) -> list[Attachment]:
        """Sent as ``list_attachments``. A far side older than 1.4, or a kind it does not list: ``UnsupportedRecordKind``."""
        request = ListAttachmentsRequest(kind=kind, source_ref=source_ref)
        data = self._attachment_command(CommandType.LIST_ATTACHMENTS, request, kind, "list attachments of")
        try:
            return ListAttachmentsResponse.model_validate(data).attachments
        except ValidationError as exc:
            raise AgentDispatchError(
                f"{self._remote_connector_type}'s list_attachments answer is not readable by this SDK: {exc}"
            ) from exc

    def read_attachment(
        self, kind: str, source_ref: str, attachment_id: str, *, max_bytes: int | None = None
    ) -> AttachmentContent:
        """Sent as ``read_attachment``. Over the limit: ``AttachmentTooLarge``, as in-process.

        The limit is checked here again on what arrived: a far side that sent more is refused, never trusted.
        """
        limit = allowed_bytes(max_bytes)
        request = ReadAttachmentRequest(kind=kind, source_ref=source_ref, attachment_id=attachment_id, max_bytes=limit)
        data = self._attachment_command(CommandType.READ_ATTACHMENT, request, kind, "read attachments of")
        try:
            content = ReadAttachmentResponse.model_validate(data).content
        except ValidationError as exc:
            raise AgentDispatchError(
                f"{self._remote_connector_type}'s read_attachment answer is not readable by this SDK"
            ) from exc
        if len(content.content) > limit:
            raise AttachmentTooLarge(attachment_id, len(content.content), limit)
        return content

    # ── bills ──────────────────────────────────────────────

    def bill_writer(self) -> RemoteBillWriter:
        """The far side's bill writer for this connector, reached the same way as this adapter."""
        return RemoteBillWriter(self)


class _Unasked:
    pass


_UNASKED = _Unasked()

_BILL_ERRORS: dict[str, type[BillWriteError]] = {
    ERROR_DUPLICATE_BILL: DuplicateBillError,
    ERROR_UNRESOLVED_VOUCHER: UnresolvedVoucher,
    ERROR_BILL_WRITE: BillWriteError,
    ERROR_NO_BILL_WRITER: BillWriteError,
}


class RemoteBillWriter(BaseBillWriter):
    """A :class:`~erp_connector_sdk.bills.BaseBillWriter` whose writer runs on the far side.

    Its class-level facts (``is_async``, ``tax_code_table``, ...) are the far side's
    writer's, read once when it is made. The voucher guard runs here too, before
    anything is sent.
    """

    def __init__(self, adapter: RemoteAdapter) -> None:
        self._adapter = adapter
        facts = self._call(BillWriterRequest(operation="describe")).writer or BillWriterDescription()
        self.connector_type = facts.connector_type or adapter._remote_connector_type
        self.tax_code_table = facts.tax_code_table
        self.is_async = facts.is_async
        self.supports_inbound_credit_note = facts.supports_inbound_credit_note
        self.writes_po_placeholder = facts.writes_po_placeholder
        self.supports_source_attachment = facts.supports_source_attachment
        self.reads_bill_state = facts.reads_bill_state

    def _call(self, request: BillWriterRequest) -> BillWriterResponse:
        try:
            data = self._adapter._dispatch(CommandType.BILL_WRITER, request.model_dump(mode="json", exclude_none=True))
        except AgentCommandFailed as exc:
            error = _BILL_ERRORS.get(exc.code)
            if error is not None:
                raise error(exc.message) from exc
            if _unsupported(exc):
                raise BillWriteError(
                    f"the far side has no bill writer for {self._adapter._remote_connector_type}"
                ) from exc
            raise
        return BillWriterResponse.model_validate(data)

    def list_vendors(self) -> list[ExistingVendor]:
        return [v.as_vendor() for v in self._call(BillWriterRequest(operation="list_vendors")).vendors or []]

    def create_vendor(self, *, name: str, tax_id: str = "", postal_code: str = "", address: Any = None) -> str:
        answer = self._call(
            BillWriterRequest(
                operation="create_vendor", name=name, tax_id=tax_id, postal_code=postal_code, address=address
            )
        )
        return answer.vendor_ref or ""

    def backfill_vendor_address(self, *, vendor_ref: str, address: Any) -> bool:
        answer = self._call(
            BillWriterRequest(operation="backfill_vendor_address", vendor_ref=vendor_ref, address=address)
        )
        return bool(answer.written)

    def write_bill(self, *, voucher: PurchaseVoucher) -> str:
        return self._call(BillWriterRequest(operation="write_bill", voucher=voucher)).erp_id or ""

    def write_credit_note(self, *, voucher: PurchaseVoucher) -> str:
        return self._call(BillWriterRequest(operation="write_credit_note", voucher=voucher)).erp_id or ""

    def write_po_placeholder(self, *, voucher: PurchaseVoucher) -> str:
        return self._call(BillWriterRequest(operation="write_po_placeholder", voucher=voucher)).erp_id or ""

    def reserve_request_id(self) -> str:
        return self._call(BillWriterRequest(operation="reserve_request_id")).request_id or ""

    def enqueue_bill(self, *, voucher: PurchaseVoucher, inbound_record_id: str, request_id: str = "") -> str:
        answer = self._call(
            BillWriterRequest(
                operation="enqueue_bill", voucher=voucher, inbound_record_id=inbound_record_id, request_id=request_id
            )
        )
        return answer.request_id or ""

    def enqueue_po_placeholder(
        self, *, voucher: PurchaseVoucher, inbound_record_id: str, request_id: str = ""
    ) -> POPlaceholderEnqueue:
        answer = self._call(
            BillWriterRequest(
                operation="enqueue_po_placeholder",
                voucher=voucher,
                inbound_record_id=inbound_record_id,
                request_id=request_id,
            )
        )
        return POPlaceholderEnqueue(request_id=answer.request_id or "", existing_po_id=answer.existing_po_id or "")

    def attach_source_document(self, erp_bill_id: str, *, source_document: str, source_ref: str = "") -> None:
        self._call(
            BillWriterRequest(
                operation="attach_source_document",
                erp_bill_id=erp_bill_id,
                source_document=source_document,
                source_ref=source_ref,
            )
        )

    def read_bill_state(self, erp_bill_id: str) -> BillState | None:
        return self._call(BillWriterRequest(operation="read_bill_state", erp_bill_id=erp_bill_id)).state


# ── the HTTPS commander ───────────────────────────────────


def _refuse_clear(base_url: str, allow_http: bool) -> None:
    """Raise ``ValueError`` for a *base_url* the token must not be sent to: one that is not ``https``, unless it
    is ``http`` to this machine itself or the caller allowed ``http``. The URL is not quoted: it may hold a
    credential of its own."""
    from urllib.parse import urlsplit

    parts = urlsplit(base_url)
    scheme = parts.scheme.lower()
    if scheme == "https":
        return
    if scheme != "http":
        raise ValueError("HttpsCommander needs an https:// base URL")
    host = (parts.hostname or "").lower()
    local = host == "localhost" or host.endswith(".localhost")
    if not local:
        try:
            import ipaddress

            local = ipaddress.ip_address(host).is_loopback
        except ValueError:
            local = False
    if not (local or allow_http):
        raise ValueError(
            "HttpsCommander sends its token with every command: the base URL must be https://. Plain http:// "
            "is accepted to this machine itself, or with allow_http=True on a network you know is private"
        )


class HttpsCommander:
    """Posts one command to ``<base_url>/v1/commands`` and returns the far side's answer.

    The body is a :class:`~erp_connector_sdk.wire.CommandRequest` as JSON, and the
    answer it expects is a :class:`~erp_connector_sdk.wire.CommandResult` as JSON
    (:mod:`erp_connector_sdk.serve` says how a far side answers). Status 401 or 403
    is read as a refused credential, 502 to 504 as a far side that is not there.
    It states :data:`~erp_connector_sdk.agent_protocol.PROTOCOL_VERSION` in
    ``X-Agent-Protocol`` and presents *token* as a bearer credential. *verify* is
    ``True`` (the system's trust store), a path to a CA bundle (a client's own
    certificate authority), or ``False`` only in a test.

    *base_url* is ``https``: the token goes with every command, and over plain ``http`` anyone on the path
    reads it. Plain ``http`` is accepted to this machine itself (``localhost``, a loopback address), where
    there is no path to read it on, and to another host only with ``allow_http=True``, for a network the
    caller knows is private. Any other scheme is refused.

    Its errors are the port's: :class:`AgentOfflineError` when nothing answers,
    :class:`AgentDispatchError` (and its subclasses for a skip, an unknown command
    or a failure the far side names) otherwise.

    *session* is anything with ``requests.Session``'s ``post``; a test hands a fake.
    """

    PATH = "/v1/commands"

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        verify: bool | str = True,
        session: Any = None,
        cert: Any = None,
        allow_http: bool = False,
    ) -> None:
        if not base_url:
            raise ValueError("HttpsCommander needs a base URL")
        _refuse_clear(base_url, allow_http)
        self.base_url = base_url.rstrip("/")
        self._token = token
        self._verify = verify
        self._cert = cert
        if session is None:
            import requests

            session = requests.Session()
        self._session = session

    def __repr__(self) -> str:  # the token is never shown
        return f"HttpsCommander({self.base_url!r})"

    def __call__(self, agent_id: str, command: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        import requests

        body = dump(CommandRequest(command_type=str(command), payload=payload, agent_id=agent_id or ""))
        headers = {PROTOCOL_HEADER: PROTOCOL_VERSION, "Authorization": f"Bearer {self._token}"}
        try:
            response = self._session.post(
                self.base_url + self.PATH,
                json=body,
                headers=headers,
                timeout=timeout,
                verify=self._verify,
                cert=self._cert,
            )
        except requests.ConnectionError as exc:
            # Before Timeout: a ConnectTimeout is both, and a far side that cannot be connected to is offline.
            raise AgentOfflineError(f"{self.base_url} cannot be reached: {exc.__class__.__name__}") from exc
        except requests.Timeout as exc:
            raise AgentDispatchError(f"{command} was not answered within {timeout:g}s by {self.base_url}") from exc
        except requests.RequestException as exc:
            raise AgentDispatchError(f"{command} to {self.base_url} failed: {exc.__class__.__name__}") from exc
        status = getattr(response, "status_code", 0)
        if status in (401, 403):
            raise AgentCommandFailed(ERROR_UNAUTHORISED, f"{self.base_url} refused this caller's credential")
        if status in (502, 503, 504):
            raise AgentOfflineError(f"{self.base_url} answered {status}: the far side is not there to take commands")
        try:
            answer = CommandResult.model_validate(response.json())
        except Exception as exc:
            raise AgentDispatchError(f"{self.base_url} answered {status} with no command result") from exc
        return result_or_raise(command, answer)


def result_or_raise(command: str, answer: CommandResult) -> dict[str, Any]:
    """*answer*'s result, or the port's error for how it ended. For any commander that receives a ``CommandResult``."""
    if answer.status == CommandStatus.SUCCEEDED:
        return answer.result
    code = answer.error.code if answer.error else ""
    message = answer.error.message if answer.error else ""
    if answer.status == CommandStatus.SKIPPED:
        raise AgentCommandSkipped(message)
    if answer.status == CommandStatus.UNSUPPORTED or code in (ERROR_UNSUPPORTED_COMMAND, ERROR_UNKNOWN_COMMAND):
        raise AgentCommandUnsupported(str(command), answer.protocol, message)
    if answer.status == CommandStatus.EXPIRED:
        raise AgentDispatchError(f"{command} expired before the far side answered")
    raise AgentCommandFailed(code or "failed", message)


# ── registering remote connectors ─────────────────────────


def remote_adapter_class(
    code: str, *, commander: Commander | None = None, base: type[RemoteAdapter] = RemoteAdapter
) -> type[RemoteAdapter]:
    """A :class:`RemoteAdapter` subclass for the far side's connector *code*.

    Its ``connector_type`` is *code*, so a host that keys anything on the adapter's
    code sees the connector it asked for. *commander* sends its commands; ``None``
    uses the host's port.
    """
    if not code.isidentifier():
        raise ValueError(f"{code!r} is not a connector code")
    name = "Remote" + "".join(part.title() for part in code.split("_")) + "Adapter"
    return type(
        name,
        (base,),
        {
            "connector_type": code,
            "remote_code": code,
            "commander": staticmethod(commander) if commander is not None else None,
            "__module__": __name__,
            "__doc__": f"The far side's {code!r} connector, reached over the wire.",
        },
    )


def remote_manifest(code: str, *, name: str = "", commander: Commander | None = None) -> ConnectorManifest:
    """A manifest whose adapter is a remote adapter for *code*."""
    from erp_connector_sdk.manifest import ERP

    return ConnectorManifest(
        code=code, kind=ERP, name=name or code, adapter=remote_adapter_class(code, commander=commander)
    )


def advertised_connectors(
    *, agent_id: str = "", commander: Commander | None = None, timeout: float = 30.0
) -> list[ConnectorDescription]:
    """What the far side runs, by asking it (``describe_connector`` with no connector)."""
    payload: dict[str, Any] = {CONNECTOR_FIELD: "", CONNECTION_FIELD: ""}
    if commander is not None:
        data = commander(agent_id, str(CommandType.DESCRIBE_CONNECTOR), payload, timeout)
    else:
        data = agent_command(agent_id, CommandType.DESCRIBE_CONNECTOR, payload, timeout=timeout)
    return DescribeResponse.model_validate(data).connectors


def register_remote_connectors(
    registry: Any,
    codes: Iterable[str | ConnectorDescription],
    *,
    commander: Commander | None = None,
) -> list[ConnectorManifest]:
    """Register a remote manifest for each of *codes* in *registry*; answer the manifests now held.

    *codes* are connector codes, or the descriptions :func:`advertised_connectors`
    answers. After this, ``registry.get_adapter(code)`` is a remote adapter class.
    Registering the same codes twice changes nothing; a code the registry already
    holds for an in-process connector is refused by the registry (``ManifestConflict``).
    """
    held = []
    for entry in codes:
        code, name = (entry.code, entry.name) if isinstance(entry, ConnectorDescription) else (str(entry), "")
        existing = registry.get_manifest(code)
        if existing is not None:
            if isinstance(existing.adapter, type) and issubclass(existing.adapter, RemoteAdapter):
                held.append(existing)
                continue
            from erp_connector_sdk.registry import ManifestConflict

            raise ManifestConflict(f"'{code}' already names the in-process connector '{existing.code}'")
        held.append(registry.register(remote_manifest(code, name=name, commander=commander)))
    return held


__all__ = [
    "Commander",
    "HttpsCommander",
    "RemoteAdapter",
    "RemoteBillWriter",
    "advertised_connectors",
    "register_remote_connectors",
    "remote_adapter_class",
    "remote_manifest",
    "result_or_raise",
]
