"""The wire protocol between a host and a connector that runs somewhere else.

A connector may run on another machine: an edge agent on the customer's own
network, or a hosted service. Whatever calls it (a gateway's queue, the remote
adapter in :mod:`erp_connector_sdk.remote`) sends commands, each one a call of
the connector contract, and the far side answers them. Both halves parse the
same few words, so the words are defined once, here, and neither half depends
on the other. The shapes each command carries are in
:mod:`erp_connector_sdk.wire`.

The values are on the wire and in installed agents: a command type or a status
is never renamed, and :data:`PROTOCOL_MAJOR` moves only when an old agent could
no longer understand a new caller.

The adapter contract on the wire
--------------------------------
Every data method of :class:`~erp_connector_sdk.adapter.BaseERPAdapter` either
has a command or a reason it needs none:

=============================  =====================================================
``authenticate``               none: the far side authenticates with credentials it
                               keeps itself. Credentials never cross the wire.
``health_check``               ``health_check``
``fetch_invoice``              ``fetch_invoice``
``fetch_invoices_since``       ``fetch_invoices_since``. A tick the far side skips on
                               purpose answers the status ``skipped``, and the remote
                               adapter raises ``PollSkipped`` again (1.1).
``fetch_invoices_bulk``        ``fetch_invoices_bulk``
``normalise``                  ``fetch_invoice`` with a ``raw`` document
``discover_entities``          ``discover_entities``
``discover_extension_fields``  ``discover_extension_fields`` (1.1). Before 1.1 it was
                               ``discover_entities`` with an ``entity``, which agents
                               still answer.
``sample_invoices``            ``sample_invoices``
``write_status``               ``write_status``
``write_error``                ``write_error``
``detect_version``             ``detect_version`` (1.1). ``None`` is an answer, not an
                               error.
``read_records``               ``read_records`` (1.1), paged: each answer carries a
                               ``next_page_token`` until the read is done. A read from
                               a cursor is ``read_record_changes`` (1.3), paged the
                               same way; its last page carries ``next_cursor``, and its
                               entries are records and tombstones in the order read.
``write_record``               ``write_record`` (1.1). A refusal is a ``WriteResult``,
                               as in-process.
``typed_record``,              ``type_records`` (1.2), batched: one answer per record,
``typed_records``              in order, each a typed record or the reason it has none.
                               A far side older than 1.2 cannot type: the remote
                               adapter raises ``UnsupportedRecordKind``.
``tombstone_for``              none: the far side turns its connector's records into
                               tombstones inside ``read_record_changes``.
``write_record_status``        ``write_record_status`` (1.3). A far side older than 1.3
                               answers ``unsupported``; the remote adapter refuses
                               ``REFUSED_UNSUPPORTED_KIND``, never a write it did not make.
``read_totals``                ``read_totals`` (1.3). A far side older than 1.3: the
                               remote adapter raises ``UnsupportedRecordKind``.
``list_attachments``,          ``list_attachments`` and ``read_attachment`` (1.4). The
``read_attachment``            bytes travel inline, base64, bounded
                               (:mod:`erp_connector_sdk.attachments`); a file over the
                               limit answers ``attachment_too_large``. A far side older
                               than 1.4: the remote adapter raises ``UnsupportedRecordKind``.
``commit_sync_position``       ``commit_sync_position`` (1.1). The far side commits only
                               when this command arrives, never after a fetch on its
                               own.
``is_dispatchable``,           ``invoice_state`` (1.1): the far side's connector judges
``is_cancelled``               the invoice; the remote adapter asks once per invoice.
bill writing                   ``bill_writer`` (1.1), one ``operation`` per method of
                               :class:`~erp_connector_sdk.bills.BaseBillWriter`.
``supports``,                  ``describe_connector`` (1.1): what the far side's
``reads_records``,             connector declares (capabilities, record kinds,
``writes_records``,            versions, from 1.2 its control facts, from 1.3 the kinds
``reads_changes``,             it writes a status onto and totals). Before 1.1 the
``writes_record_status``,
``control_facts``,             host's record of what an agent advertised
                               (``host.agent_capabilities``) answers; a far side older
``totals_kinds``               than 1.2 states no control facts.
``resolve_company_context``,   none: each reads a *raw* ERP document, which never
``resolve_branch_key``,        leaves the far side. A remote connector hands over
``fetch_sample_hunt``          normalised invoices only, and declares no sample hunt.
``detect_version`` probes'     none: ``record_detected_version``, ``is_supported_version``
bookkeeping                    and ``version_warning_detail`` are worked out by the
                               caller from ``detect_version`` and ``describe_connector``.
=============================  =====================================================

Why a cursor read is a command of its own
-----------------------------------------
A far side ignores the fields of a request it does not know. Had a cursor ridden on
``read_records``, a 1.2 far side would have read the whole kind and answered it as
a success with no next cursor: a wrong success. A new command is one a 1.2 far side
answers ``unsupported``, so the caller knows.

An agent that does not know a command
-------------------------------------
From 1.1 an agent answers a command it does not know with the status
``unsupported`` and the error code :data:`ERROR_UNSUPPORTED_COMMAND`, naming its own
protocol version, and keeps running. A 1.0 agent (the edge agent's dispatcher up to
erp-connectors 0.6) answers ``failed`` with the code :data:`ERROR_UNKNOWN_COMMAND` and
also keeps running. A caller treats both the same: the command is not available
there (:class:`AgentCommandUnsupported`).
"""

from __future__ import annotations

from enum import StrEnum

PROTOCOL_VERSION = "1.4"
PROTOCOL_MAJOR = 1
#: The HTTP header a peer states its protocol version in.
PROTOCOL_HEADER = "X-Agent-Protocol"

#: The payload field that names the far side's connection. Its name predates the SDK's
#: neutral vocabulary, and it is on the wire, so it is never renamed.
CONNECTION_FIELD = "tenant_connector_id"
#: The payload field that names the connector on the far side.
CONNECTOR_FIELD = "remote_connector_type"
#: The payload field in which a caller states the protocol it speaks (0.10.0), so a far side
#: answers it only in shapes it can read. A caller that states none speaks 1.2 or older. A far
#: side of 0.9.0 or older ignores the field, as it ignores any it does not know.
CALLER_PROTOCOL_FIELD = "caller_protocol"


class CommandType(StrEnum):
    """What a far side can be asked to do: one member per call of the connector contract."""

    HEALTH_CHECK = "health_check"
    FETCH_INVOICE = "fetch_invoice"
    FETCH_INVOICES_SINCE = "fetch_invoices_since"
    FETCH_INVOICES_BULK = "fetch_invoices_bulk"
    WRITE_STATUS = "write_status"
    WRITE_ERROR = "write_error"
    DISCOVER_ENTITIES = "discover_entities"
    SAMPLE_INVOICES = "sample_invoices"
    # 1.1
    DISCOVER_EXTENSION_FIELDS = "discover_extension_fields"
    DETECT_VERSION = "detect_version"
    READ_RECORDS = "read_records"
    WRITE_RECORD = "write_record"
    COMMIT_SYNC_POSITION = "commit_sync_position"
    INVOICE_STATE = "invoice_state"
    BILL_WRITER = "bill_writer"
    DESCRIBE_CONNECTOR = "describe_connector"
    # 1.2
    TYPE_RECORDS = "type_records"
    # 1.3
    READ_RECORD_CHANGES = "read_record_changes"
    WRITE_RECORD_STATUS = "write_record_status"
    READ_TOTALS = "read_totals"
    # 1.4
    LIST_ATTACHMENTS = "list_attachments"
    READ_ATTACHMENT = "read_attachment"


#: The commands each protocol version added, so a caller knows what an older peer lacks.
ADDED_IN: dict[str, tuple[CommandType, ...]] = {
    "1.0": (
        CommandType.HEALTH_CHECK,
        CommandType.FETCH_INVOICE,
        CommandType.FETCH_INVOICES_SINCE,
        CommandType.FETCH_INVOICES_BULK,
        CommandType.WRITE_STATUS,
        CommandType.WRITE_ERROR,
        CommandType.DISCOVER_ENTITIES,
        CommandType.SAMPLE_INVOICES,
    ),
    "1.1": (
        CommandType.DISCOVER_EXTENSION_FIELDS,
        CommandType.DETECT_VERSION,
        CommandType.READ_RECORDS,
        CommandType.WRITE_RECORD,
        CommandType.COMMIT_SYNC_POSITION,
        CommandType.INVOICE_STATE,
        CommandType.BILL_WRITER,
        CommandType.DESCRIBE_CONNECTOR,
    ),
    "1.2": (CommandType.TYPE_RECORDS,),
    "1.3": (CommandType.READ_RECORD_CHANGES, CommandType.WRITE_RECORD_STATUS, CommandType.READ_TOTALS),
    "1.4": (CommandType.LIST_ATTACHMENTS, CommandType.READ_ATTACHMENT),
}


class CommandStatus(StrEnum):
    """Where one command stands, and how it ended."""

    PENDING = "pending"
    DISPATCHED = "dispatched"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    EXPIRED = "expired"
    # 1.1
    #: The connector declined on purpose without asking its ERP (``PollSkipped``).
    #: Neither a failure nor an empty fetch: the caller must not move its cursor.
    SKIPPED = "skipped"
    #: The far side does not know the command.
    UNSUPPORTED = "unsupported"


#: The error code a 1.1 far side answers for a command it does not know.
ERROR_UNSUPPORTED_COMMAND = "unsupported_command"
#: The error code a 1.0 edge agent answers for a command it does not know.
ERROR_UNKNOWN_COMMAND = "unknown_command"
#: The error code of a skipped poll; its message is the connector's reason.
ERROR_POLL_SKIPPED = "poll_skipped"
#: The connector does not read or write the record kind asked for.
ERROR_UNSUPPORTED_RECORD_KIND = "unsupported_record_kind"
#: A ``read_records`` page token the far side no longer holds (expired or never issued).
ERROR_UNKNOWN_PAGE_TOKEN = "unknown_page_token"
#: The caller's credential was refused.
ERROR_UNAUTHORISED = "unauthorised"
#: A bill writer refused the document as a duplicate (``DuplicateBillError``).
ERROR_DUPLICATE_BILL = "duplicate_bill"
#: A bill writer could not book the document (``BillWriteError``).
ERROR_BILL_WRITE = "bill_write_error"
#: The voucher handed to a bill writer was not resolved (``UnresolvedVoucher``).
ERROR_UNRESOLVED_VOUCHER = "unresolved_voucher"
#: The connector has no bill writer.
ERROR_NO_BILL_WRITER = "no_bill_writer"
#: The far side is not licensed to run this connector, or has run out of connections.
ERROR_NOT_LICENSED = "not_licensed"
#: A file asked for is over the read's limit (1.4): refused, never cut short.
ERROR_ATTACHMENT_TOO_LARGE = "attachment_too_large"


def parse_protocol(value: str | None) -> tuple[int, int]:
    """``"1.2"`` as ``(1, 2)``. Anything unreadable is ``(0, 0)``, which no gateway accepts."""
    if not value:
        return (0, 0)
    try:
        major_s, _, minor_s = value.partition(".")
        return (int(major_s), int(minor_s or 0))
    except ValueError:
        return (0, 0)


def is_compatible(client_version: str | None) -> bool:
    """Whether a peer stating *client_version* speaks this protocol: the major versions match."""
    major, _ = parse_protocol(client_version)
    return major == PROTOCOL_MAJOR


class AgentDispatchError(RuntimeError):
    """A command sent to an agent failed, or was not answered in time."""


class AgentOfflineError(AgentDispatchError):
    """No live agent is there to take the command."""


class AgentCommandFailed(AgentDispatchError):
    """The far side ran the command and it failed. ``code`` says how, in the protocol's words."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message


class AgentCommandUnsupported(AgentCommandFailed):
    """The far side does not know the command. ``protocol`` is the version it states, when it does."""

    def __init__(self, command: str, protocol: str = "", message: str = "") -> None:
        super().__init__(ERROR_UNSUPPORTED_COMMAND, message or f"{command} is not supported by the far side")
        self.command = command
        self.protocol = protocol


class AgentCommandSkipped(AgentDispatchError):
    """The far side's connector declined this tick on purpose (``PollSkipped``). ``reason`` is its own."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def older_than(version: object, than: str) -> bool:
    """Whether protocol *version* comes before *than*, by major and minor. Text that is not a version is older."""
    try:
        have = tuple(int(part) for part in str(version).split(".")[:2])
    except ValueError:
        return True
    return have < tuple(int(part) for part in than.split(".")[:2])


__all__ = [
    "ADDED_IN",
    "ERROR_ATTACHMENT_TOO_LARGE",
    "CONNECTION_FIELD",
    "CONNECTOR_FIELD",
    "ERROR_BILL_WRITE",
    "ERROR_DUPLICATE_BILL",
    "ERROR_NOT_LICENSED",
    "ERROR_NO_BILL_WRITER",
    "ERROR_POLL_SKIPPED",
    "ERROR_UNAUTHORISED",
    "ERROR_UNKNOWN_COMMAND",
    "ERROR_UNKNOWN_PAGE_TOKEN",
    "ERROR_UNRESOLVED_VOUCHER",
    "ERROR_UNSUPPORTED_COMMAND",
    "ERROR_UNSUPPORTED_RECORD_KIND",
    "PROTOCOL_HEADER",
    "older_than",
    "CALLER_PROTOCOL_FIELD",
    "PROTOCOL_MAJOR",
    "PROTOCOL_VERSION",
    "AgentCommandFailed",
    "AgentCommandSkipped",
    "AgentCommandUnsupported",
    "AgentDispatchError",
    "AgentOfflineError",
    "CommandStatus",
    "CommandType",
    "is_compatible",
    "parse_protocol",
]
