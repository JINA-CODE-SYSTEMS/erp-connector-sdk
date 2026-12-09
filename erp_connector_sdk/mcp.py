"""A Model Context Protocol server over the shared commands: one layer for every connector.

An assistant that speaks the Model Context Protocol (MCP) calls *tools*. This module offers
the connector contract's reads as tools, and answers each by asking a host to run one of the
shared commands (:class:`~erp_connector_sdk.agent_protocol.CommandType`). Nothing here knows an
ERP: a connector that answers ``read_records`` is read through the same tool as every other.

The layer is the protocol and nothing else. It opens no socket and imports no web framework:
a host hands :meth:`McpServer.handle` one decoded JSON-RPC message (and, over HTTP, the
request's headers) and sends back the :class:`McpReply` it gets, with whatever transport it
runs. The host gives the server two callables:

* ``run(command_type, payload) -> CommandResult``: answer one command for the caller the host
  has already authenticated. Authentication, limits, audit and the removal of the host's own
  secrets from a message are the host's, exactly as for any other command.
* ``connections() -> list[dict]``: the caller's connections, each a JSON object holding at
  least ``id`` and ``connector``. Whatever else it holds is shown to the assistant as it is,
  so it must hold no credential.

Seven tools read, and they are always offered. Four write (a record of the books, a status on
one, a status or an error on an invoice), and they are off unless two things are both true: the
host built the server with ``writes=True``, and the connection a call names says ``"writes":
true`` in what ``connections()`` answers. A host that never passes ``writes`` offers reads only.

Two generations of the protocol are answered from the same address. A client that opens with
``initialize`` is served as revisions 2025-03-26 to 2025-11-25 describe. A client that sends
the protocol version in each request's ``_meta`` is served statelessly, as revision 2026-07-28
describes: no handshake, no session, ``server/discover`` in place of ``initialize``.
"""

from __future__ import annotations

import base64
import binascii
import datetime as _dt
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from erp_connector_sdk.agent_protocol import (
    CALLER_PROTOCOL_FIELD,
    CONNECTION_FIELD,
    CONNECTOR_FIELD,
    PROTOCOL_VERSION,
    CommandStatus,
    CommandType,
)
from erp_connector_sdk.records import KNOWN_KINDS, RECORD_KINDS, STATUS_SEVERITIES
from erp_connector_sdk.types import ErrorType
from erp_connector_sdk.wire import MAX_TYPE_RECORDS, CommandResult

#: The revision served without a handshake: each request names it in ``_meta``.
STATELESS_VERSION = "2026-07-28"
#: The revisions served after ``initialize``, newest first.
HANDSHAKE_VERSIONS: tuple[str, ...] = ("2025-11-25", "2025-06-18", "2025-03-26")
#: Every revision this server answers, newest first.
SUPPORTED_VERSIONS: tuple[str, ...] = (STATELESS_VERSION, *HANDSHAKE_VERSIONS)

META_PROTOCOL_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CLIENT_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"

HEADER_PROTOCOL_VERSION = "MCP-Protocol-Version"
HEADER_METHOD = "Mcp-Method"
HEADER_NAME = "Mcp-Name"

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
HEADER_MISMATCH = -32020
UNSUPPORTED_PROTOCOL_VERSION = -32022

#: Records a read answers when the assistant names no ``page_size``, and the most it may ask for.
DEFAULT_PAGE = 25
MAX_PAGE = 100
#: How long a client may keep the tool list and the discovery answer, in milliseconds.
CACHE_MS = 300_000

_GUIDE = (
    "Reads accounting data from the ERP systems connected to this account. Call list_connections first: "
    "every other tool takes the id of one connection. describe_connector says what a connection's "
    "connector can read. Reads are paged: pass next_page_token back to get the next page."
)
DEFAULT_INSTRUCTIONS = _GUIDE + " No tool here changes anything in an ERP."

#: Added to the instructions of a server that offers the write tools.
WRITE_INSTRUCTIONS = (
    " The write tools change the ERP's books. Use one only when the person asked for that change, say what "
    "you are about to write before you write it, and never write to try something out. A connection takes "
    "writes only where list_connections shows writes true."
)
#: What a write names as its source when the assistant names none: the key that makes a repeated write the same write.
DEFAULT_WRITE_SOURCE = "assistant"
#: The field of a connection (in what ``connections()`` answers) that lets the write tools write to it.
WRITES_FIELD = "writes"
ERROR_WRITES_NOT_ALLOWED = "writes_not_allowed"

Run = Callable[[str, dict[str, Any]], CommandResult]
Connections = Callable[[], list[dict[str, Any]]]


@dataclass(frozen=True)
class McpReply:
    """What a host sends back for one message: the HTTP status and the JSON body.

    ``body`` is ``None`` for a message that takes no answer (a notification): over HTTP that is
    ``202`` with no body, and over a stream nothing is written.
    """

    status: int
    body: dict[str, Any] | None = None


class _Refused(Exception):
    """A tool that could not answer: shown to the assistant as an error result, never raised to the host."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class _Tool:
    name: str
    title: str
    description: str
    properties: dict[str, dict[str, Any]]
    required: tuple[str, ...]
    call: Callable[[dict[str, Any]], dict[str, Any]]
    #: ``None`` for a tool that reads. For one that writes: whether a write can replace what was there.
    destructive: bool | None = None

    def listed(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": {
                "type": "object",
                "properties": self.properties,
                "required": list(self.required),
                "additionalProperties": False,
            },
            "annotations": (
                {"title": self.title, "readOnlyHint": True}
                if self.destructive is None
                else {"title": self.title, "readOnlyHint": False, "destructiveHint": self.destructive}
            ),
        }


_CONNECTION = {"type": "string", "minLength": 1, "description": "A connection's id, from list_connections."}
_KIND = {
    "type": "string",
    "enum": list(KNOWN_KINDS),
    "description": "The kind of record. describe_connector lists the kinds a connection's connector reads.",
}
_PAGE_TOKEN = {
    "type": "string",
    "minLength": 1,
    "description": "next_page_token from the page before, for the next page of the same read.",
}
_PAGE_SIZE = {
    "type": "integer",
    "minimum": 1,
    "maximum": MAX_PAGE,
    "description": f"Records in this page. {DEFAULT_PAGE} when left out.",
}
_RAW = {
    "type": "boolean",
    "description": "true: each record exactly as the ERP holds it. Left out or false: the connector's typed, "
    "ERP-neutral form, the same fields whatever the ERP.",
}


class McpServer:
    """The tools, and the protocol around them. One instance answers one caller's message.

    Build one per request (it is cheap: it holds the two callables and some text), or keep one
    whose callables find the current caller themselves.
    """

    def __init__(
        self,
        run: Run,
        connections: Connections,
        *,
        name: str,
        version: str,
        title: str = "",
        instructions: str = "",
        max_page: int = MAX_PAGE,
        writes: bool = False,
        now: Callable[[], _dt.datetime] | None = None,
    ) -> None:
        """*writes*: offer the write tools. Each call is still refused unless its connection says
        ``"writes": true``. *instructions*: what the assistant is told about the server; the default says
        how to use the tools, and what to hold to before writing when *writes* is on. *now*: the time a
        status is stamped with (default: the clock, UTC)."""
        if not 1 <= max_page <= min(MAX_PAGE, MAX_TYPE_RECORDS):
            raise ValueError(f"max_page is from 1 to {min(MAX_PAGE, MAX_TYPE_RECORDS)}")
        self._run = run
        self._connections = connections
        self._info: dict[str, Any] = {"name": name, "version": version}
        if title:
            self._info["title"] = title
        self._writes = writes
        self._instructions = instructions or (_GUIDE + WRITE_INSTRUCTIONS if writes else DEFAULT_INSTRUCTIONS)
        self._max_page = max_page
        self._now = now or (lambda: _dt.datetime.now(_dt.UTC))
        self._tools = {tool.name: tool for tool in [*self._build(), *(self._build_writes() if writes else [])]}

    # ── the protocol ─────────────────────────────────────

    def handle_text(self, raw: str | bytes, *, headers: Mapping[str, str] | None = None) -> McpReply:
        """:meth:`handle`, for a body not yet decoded."""
        try:
            message = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            return _error(None, PARSE_ERROR, "the body is not JSON", 400)
        return self.handle(message, headers=headers)

    def handle(self, message: Any, *, headers: Mapping[str, str] | None = None) -> McpReply:
        """The answer to one JSON-RPC message.

        *headers*: the HTTP request's headers, when the transport is HTTP; a stateless request is
        then refused unless they agree with its body, as the protocol requires. ``None`` for a
        transport with no headers.
        """
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _error(None, INVALID_REQUEST, "one JSON-RPC 2.0 message is expected; a batch is not taken", 400)
        method = message.get("method")
        if not isinstance(method, str):
            if "result" in message or "error" in message:
                return McpReply(202)  # a client's answer to a request this server never makes
            return _error(None, INVALID_REQUEST, "the message names no method", 400)
        if "id" not in message:
            return McpReply(202)  # a notification
        request_id = message["id"]
        if isinstance(request_id, bool) or not isinstance(request_id, str | int):
            return _error(None, INVALID_REQUEST, "a request's id is a string or a whole number", 400)
        params = message.get("params", {})
        if not isinstance(params, dict):
            return _error(request_id, INVALID_PARAMS, "params is an object", 400)
        lowered = {str(k).lower(): str(v) for k, v in headers.items()} if headers is not None else None
        meta = params.get("_meta")
        if isinstance(meta, dict) and META_PROTOCOL_VERSION in meta:
            return self._stateless(request_id, method, params, meta, lowered)
        return self._handshaken(request_id, method, params, lowered)

    def _handshaken(
        self, request_id: str | int, method: str, params: dict[str, Any], headers: dict[str, str] | None
    ) -> McpReply:
        stated = (headers or {}).get(HEADER_PROTOCOL_VERSION.lower())
        if method == "server/discover" or stated == STATELESS_VERSION:
            return _error(
                request_id, INVALID_PARAMS, f"a {STATELESS_VERSION} request names {META_PROTOCOL_VERSION} in _meta", 400
            )
        if stated is not None and stated not in HANDSHAKE_VERSIONS:
            return _unsupported(request_id, stated)
        if method == "initialize":
            asked = params.get("protocolVersion")
            return _result(
                request_id,
                {
                    # The version asked for when this server speaks it; else the newest one it does.
                    "protocolVersion": asked if asked in HANDSHAKE_VERSIONS else HANDSHAKE_VERSIONS[0],
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": self._info,
                    "instructions": self._instructions,
                },
            )
        if method == "ping":
            return _result(request_id, {})
        if method == "tools/list":
            if params.get("cursor"):
                return _error(request_id, INVALID_PARAMS, "the tool list is one page; this cursor is not one of its")
            return _result(request_id, {"tools": [tool.listed() for tool in self._tools.values()]})
        if method == "tools/call":
            return self._call(request_id, params, stateless=False)
        return _error(request_id, METHOD_NOT_FOUND, f"{method!r} is not a method of this server")

    def _stateless(
        self,
        request_id: str | int,
        method: str,
        params: dict[str, Any],
        meta: dict[str, Any],
        headers: dict[str, str] | None,
    ) -> McpReply:
        version = meta[META_PROTOCOL_VERSION]
        if version != STATELESS_VERSION:
            return _unsupported(request_id, str(version))
        if not isinstance(meta.get(META_CLIENT_CAPABILITIES), dict):
            return _error(request_id, INVALID_PARAMS, f"_meta names {META_CLIENT_CAPABILITIES}, an object", 400)
        if headers is not None:
            expected = [(HEADER_PROTOCOL_VERSION, version), (HEADER_METHOD, method)]
            if method == "tools/call" and isinstance(params.get("name"), str):
                expected.append((HEADER_NAME, params["name"]))
            for header, value in expected:
                sent = headers.get(header.lower())
                if sent is None:
                    return _error(request_id, HEADER_MISMATCH, f"Header mismatch: the {header} header is missing", 400)
                if _header_value(sent) != value:
                    return _error(
                        request_id,
                        HEADER_MISMATCH,
                        f"Header mismatch: {header} header value {sent!r} does not match body value {value!r}",
                        400,
                    )
        if method == "server/discover":
            return self._complete(
                request_id,
                {
                    "supportedVersions": list(SUPPORTED_VERSIONS),
                    "capabilities": {"tools": {}},
                    "instructions": self._instructions,
                    "ttlMs": CACHE_MS,
                    "cacheScope": "private",
                },
            )
        if method == "tools/list":
            if params.get("cursor"):
                return _error(
                    request_id, INVALID_PARAMS, "the tool list is one page; this cursor is not one of its", 400
                )
            return self._complete(
                request_id,
                {"tools": [tool.listed() for tool in self._tools.values()], "ttlMs": CACHE_MS, "cacheScope": "private"},
            )
        if method == "tools/call":
            return self._call(request_id, params, stateless=True)
        return _error(request_id, METHOD_NOT_FOUND, f"{method!r} is not a method of this server", 404)

    def _complete(self, request_id: str | int, result: dict[str, Any]) -> McpReply:
        return _result(request_id, {"resultType": "complete", **result, "_meta": {META_SERVER_INFO: self._info}})

    def _call(self, request_id: str | int, params: dict[str, Any], *, stateless: bool) -> McpReply:
        refusal_status = 400 if stateless else 200
        name = params.get("name")
        tool = self._tools.get(name) if isinstance(name, str) else None
        if tool is None:
            return _error(request_id, INVALID_PARAMS, f"Unknown tool: {name!r}", refusal_status)
        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict):
            return _error(request_id, INVALID_PARAMS, "arguments is an object", refusal_status)
        # A tool that cannot answer says so in its result, so the assistant reads why and tries again:
        # only a call that names no tool of this server is a protocol error.
        problems = _problems(tool, arguments)
        try:
            if problems:
                raise _Refused("invalid_arguments", "; ".join(problems))
            shown = tool.call(arguments)
            failed = False
        except _Refused as refused:
            shown = {"error": {"code": refused.code, "message": refused.message}}
            failed = True
        except Exception as exc:
            # A host's failure may quote what the host holds: its type is shown, its words are not.
            shown = {"error": {"code": type(exc).__name__, "message": "the tool failed before it could answer"}}
            failed = True
        result = {
            "content": [{"type": "text", "text": json.dumps(shown, ensure_ascii=False, default=str)}],
            "structuredContent": shown,
            "isError": failed,
        }
        return self._complete(request_id, result) if stateless else _result(request_id, result)

    # ── the tools ────────────────────────────────────────

    def _build(self) -> list[_Tool]:
        return [
            _Tool(
                "list_connections",
                "List connections",
                "The ERP connections this account can read: each one's id, its connector (which ERP) and its "
                "state. Start here; every other tool takes a connection's id.",
                {},
                (),
                self._list_connections,
            ),
            _Tool(
                "describe_connector",
                "Describe a connector",
                "What a connector can do: its capabilities, the record kinds it reads and writes, the voucher "
                "types it totals. Name a connection, or a connector's code, or neither for every connector.",
                {
                    "connection": _CONNECTION,
                    "connector": {"type": "string", "minLength": 1, "description": "A connector's code."},
                },
                (),
                self._describe_connector,
            ),
            _Tool(
                "health_check",
                "Check a connection",
                "Whether the ERP behind a connection answers right now, and how fast.",
                {"connection": _CONNECTION},
                ("connection",),
                self._health_check,
            ),
            _Tool(
                "read_records",
                "Read records",
                "One page of the records of one kind in a connection's books: customers, suppliers, items, "
                "ledgers, tax codes, vouchers. next_page_token is null on the last page.",
                {
                    "connection": _CONNECTION,
                    "kind": _KIND,
                    "page_token": _PAGE_TOKEN,
                    "page_size": _PAGE_SIZE,
                    "raw": _RAW,
                },
                ("connection", "kind"),
                self._read_records,
            ),
            _Tool(
                "read_record_changes",
                "Read what changed",
                "One page of what changed in one kind of record since a cursor: changed records, and tombstones "
                "for records deleted, cancelled or voided. The last page (next_page_token null) carries "
                "next_cursor: pass it as cursor next time to read only what changed after. Leave cursor out to "
                "read from the start.",
                {
                    "connection": _CONNECTION,
                    "kind": _KIND,
                    "cursor": {"type": "string", "description": "next_cursor from an earlier read. First page only."},
                    "page_token": _PAGE_TOKEN,
                    "page_size": _PAGE_SIZE,
                    "raw": _RAW,
                },
                ("connection", "kind"),
                self._read_record_changes,
            ),
            _Tool(
                "read_totals",
                "Read totals",
                "Totals of one voucher type for a period, as the ERP's own report states them: per supplier or "
                "customer, the count and the net, tax and gross amounts. describe_connector lists the voucher "
                "types a connector totals (books_totals_kinds).",
                {
                    "connection": _CONNECTION,
                    "kind": {
                        "type": "string",
                        "minLength": 1,
                        "description": "A voucher type, such as purchase or debit_note.",
                    },
                    "start": {
                        "type": "string",
                        "minLength": 1,
                        "description": "The period's first day, YYYY-MM-DD.",
                    },
                    "end": {
                        "type": "string",
                        "minLength": 1,
                        "description": "The period's last day, YYYY-MM-DD, included.",
                    },
                    "group_by": {"type": "string", "minLength": 1, "description": "party when left out."},
                },
                ("connection", "kind", "start", "end"),
                self._read_totals,
            ),
            _Tool(
                "fetch_invoice",
                "Fetch an invoice",
                "One sales invoice by its id in the ERP, in the normalised form: header, parties, lines, taxes "
                "and totals.",
                {
                    "connection": _CONNECTION,
                    "document_id": {"type": "string", "minLength": 1, "description": "The invoice's id in the ERP."},
                },
                ("connection", "document_id"),
                self._fetch_invoice,
            ),
        ]

    def _connection(self, connection_id: str) -> dict[str, Any]:
        for connection in self._connections():
            if str(connection.get("id")) == connection_id:
                return connection
        raise _Refused("unknown_connection", "no connection with this id; list_connections shows the ids there are")

    def _ask(
        self, command: CommandType, payload: dict[str, Any], connection: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        body = {**payload, CALLER_PROTOCOL_FIELD: PROTOCOL_VERSION}
        if connection is not None:
            body[CONNECTION_FIELD] = str(connection["id"])
            body[CONNECTOR_FIELD] = str(connection.get("connector") or "")
        answer = self._run(command.value, body)
        if answer.status != CommandStatus.SUCCEEDED:
            code = answer.error.code if answer.error is not None else str(answer.status)
            raise _Refused(code, answer.error.message if answer.error is not None else "")
        return answer.result

    def _list_connections(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return {"connections": list(self._connections())}

    def _describe_connector(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if "connection" in arguments:
            connection = self._connection(arguments["connection"])
            named = arguments.get("connector")
            if named and named != connection.get("connector"):
                raise _Refused("bad_request", f"this connection's connector is {connection.get('connector')!r}")
            return self._ask(CommandType.DESCRIBE_CONNECTOR, {}, connection)
        return self._ask(CommandType.DESCRIBE_CONNECTOR, {CONNECTOR_FIELD: arguments.get("connector", "")})

    def _health_check(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return self._ask(CommandType.HEALTH_CHECK, {}, self._connection(arguments["connection"]))

    def _page(self, arguments: dict[str, Any], first: str = "") -> dict[str, Any]:
        payload: dict[str, Any] = {
            "kind": arguments["kind"],
            "page_size": min(arguments.get("page_size", DEFAULT_PAGE), self._max_page),
        }
        if "page_token" in arguments:
            payload["page_token"] = arguments["page_token"]
        elif first and first in arguments:
            payload[first] = arguments[first]
        return payload

    def _read_records(self, arguments: dict[str, Any]) -> dict[str, Any]:
        connection = self._connection(arguments["connection"])
        page = self._ask(CommandType.READ_RECORDS, self._page(arguments), connection)
        records = list(page.get("records") or [])
        shown, form = self._shown(connection, records, raw=bool(arguments.get("raw")))
        return {
            "kind": arguments["kind"],
            "form": form,
            "count": len(shown),
            "records": shown,
            "next_page_token": page.get("next_page_token"),
        }

    def _read_record_changes(self, arguments: dict[str, Any]) -> dict[str, Any]:
        connection = self._connection(arguments["connection"])
        page = self._ask(CommandType.READ_RECORD_CHANGES, self._page(arguments, "cursor"), connection)
        entries = [entry for entry in page.get("entries") or [] if isinstance(entry, dict)]
        records = [entry["record"] for entry in entries if entry.get("record") is not None]
        shown, form = self._shown(connection, records, raw=bool(arguments.get("raw")))
        typed = iter(shown)
        changes = [
            {"record": next(typed)} if entry.get("record") is not None else {"tombstone": entry.get("tombstone")}
            for entry in entries
        ]
        return {
            "kind": arguments["kind"],
            "form": form,
            "count": len(changes),
            "changes": changes,
            "next_page_token": page.get("next_page_token"),
            "next_cursor": page.get("next_cursor"),
            "complete": page.get("complete"),
        }

    def _shown(self, connection: dict[str, Any], records: list[Any], *, raw: bool) -> tuple[list[Any], str]:
        """*records* as the assistant sees them, and the form they are in: ``typed`` or ``raw``.

        Typing is a second command to the same connector. Where it is refused (an older far side,
        a connector that types nothing) the raw records are shown, and the form says so.
        """
        if raw or not records:
            return records, "raw" if raw else "typed"
        try:
            answer = self._ask(CommandType.TYPE_RECORDS, {"records": records}, connection)
        except _Refused:
            return records, "raw"
        outcomes = answer.get("results") or []
        if len(outcomes) != len(records):
            return records, "raw"
        shown = [
            outcome["record"]
            if outcome.get("record") is not None
            else {
                "kind": outcome.get("kind"),
                "erp_id": outcome.get("erp_id"),
                "not_typeable": outcome.get("not_typeable"),
            }
            for outcome in outcomes
        ]
        return shown, "typed"

    def _read_totals(self, arguments: dict[str, Any]) -> dict[str, Any]:
        payload = {
            "kind": arguments["kind"],
            "period": {"start": arguments["start"], "end": arguments["end"]},
            "group_by": arguments.get("group_by", "party"),
        }
        answer = self._ask(CommandType.READ_TOTALS, payload, self._connection(arguments["connection"]))
        return {"totals": answer.get("totals") or []}

    def _fetch_invoice(self, arguments: dict[str, Any]) -> dict[str, Any]:
        connection = self._connection(arguments["connection"])
        return {"invoice": self._ask(CommandType.FETCH_INVOICE, {"document_id": arguments["document_id"]}, connection)}

    # ── the tools that write ─────────────────────────────

    def _build_writes(self) -> list[_Tool]:
        return [
            _Tool(
                "write_record",
                "Write a record",
                "Create or update one record in a connection's books: a customer, supplier, item, ledger, tax "
                "code or voucher, in the typed form read_records answers (kind, source_ref and the kind's own "
                "fields). source_ref is your id for the record: writing the same source_ref again from the same "
                "source answers the record already written, never a second one. A record that needs another "
                "first (a voucher's party, a ledger's parent) is refused missing_dependency, naming what to "
                "write first. describe_connector lists the kinds a connector writes (books_write_kinds).",
                {
                    "connection": _CONNECTION,
                    "record": {
                        "type": "object",
                        "description": "The typed record. Its kind is one of: " + ", ".join(RECORD_KINDS) + ".",
                    },
                    "source": {
                        "type": "string",
                        "minLength": 1,
                        "description": "Where the record comes from: the connector code of the ERP it was read "
                        f"from, or a name for your own data. {DEFAULT_WRITE_SOURCE!r} when left out.",
                    },
                },
                ("connection", "record"),
                self._write_record,
                destructive=True,
            ),
            _Tool(
                "write_record_status",
                "Write a status onto a record",
                "Write a status onto a supplier or a purchase voucher in the ERP, where a person there reads "
                "it: a short label, with optional detail and a link. The record itself is not changed. "
                "describe_connector lists the kinds a connector takes a status on (record_status_kinds).",
                {
                    "connection": _CONNECTION,
                    "kind": _KIND,
                    "source_ref": {"type": "string", "minLength": 1, "description": "The record's id in the ERP."},
                    "code": {"type": "string", "minLength": 1, "description": "A short machine-readable state."},
                    "label": {"type": "string", "description": "What a person in the ERP reads."},
                    "detail": {"type": "string", "description": "More, where the ERP has room for it."},
                    "link": {"type": "string", "description": "Where a person reads more."},
                    "severity": {
                        "type": "string",
                        "enum": list(STATUS_SEVERITIES),
                        "description": "How much it matters. info when left out.",
                    },
                    "expected_revision": {
                        "type": "string",
                        "minLength": 1,
                        "description": "The record's revision as you read it: the write is refused if it changed.",
                    },
                },
                ("connection", "kind", "source_ref", "code"),
                self._write_record_status,
                destructive=False,
            ),
            _Tool(
                "write_invoice_status",
                "Write a status onto an invoice",
                "Write a delivery or submission status onto a sales invoice in the ERP (submitted, approved, "
                "rejected and the like), where a person there reads it. The invoice itself is not changed.",
                {
                    "connection": _CONNECTION,
                    "document_id": {"type": "string", "minLength": 1, "description": "The invoice's id in the ERP."},
                    "status_code": {"type": "string", "minLength": 1, "description": "A machine-readable status."},
                    "status_label": {"type": "string", "description": "What a person in the ERP reads."},
                    "status_detail": {"type": "string", "description": "More detail, from whoever took the invoice."},
                    "reference": {"type": "string", "description": "The receiving service's reference for it."},
                    "link": {"type": "string", "description": "Where a person reads more."},
                },
                ("connection", "document_id", "status_code"),
                self._write_invoice_status,
                destructive=False,
            ),
            _Tool(
                "write_invoice_error",
                "Write an error onto an invoice",
                "Write an error onto a sales invoice in the ERP, for the person who must correct it: what is "
                "wrong, which fields, and how to fix it. The invoice itself is not changed.",
                {
                    "connection": _CONNECTION,
                    "document_id": {"type": "string", "minLength": 1, "description": "The invoice's id in the ERP."},
                    "error_type": {"type": "string", "enum": [member.value for member in ErrorType]},
                    "error_code": {"type": "string", "description": "A machine-readable code."},
                    "error_message": {"type": "string", "description": "What is wrong, for a person."},
                    "affected_fields": {"type": "array", "description": "The names of the fields affected."},
                    "suggested_resolution": {"type": "string", "description": "How to fix it."},
                },
                ("connection", "document_id", "error_type"),
                self._write_invoice_error,
                destructive=False,
            ),
        ]

    def _writable(self, connection_id: str) -> dict[str, Any]:
        connection = self._connection(connection_id)
        if connection.get(WRITES_FIELD) is not True:
            raise _Refused(
                ERROR_WRITES_NOT_ALLOWED,
                "this connection does not take writes from an assistant; whoever owns it turns that on, "
                "and nothing was written",
            )
        return connection

    @staticmethod
    def _written(result: Any) -> dict[str, Any]:
        """A write's answer, or the refusal it carries: a refused write is an error the assistant reads."""
        if not isinstance(result, dict) or result.get("ok") is not True:
            refused = result if isinstance(result, dict) else {}
            missing = ", ".join(f"{m.get('kind')} {m.get('source_ref')}" for m in refused.get("missing") or [])
            said = " ".join(part for part in (str(refused.get("detail") or ""), f"write first: {missing}") if part)
            raise _Refused(
                str(refused.get("reason") or "refused"), said if missing else str(refused.get("detail") or "")
            )
        return result

    def _write_record(self, arguments: dict[str, Any]) -> dict[str, Any]:
        connection = self._writable(arguments["connection"])
        record = arguments["record"]
        kind, source_ref = record.get("kind"), record.get("source_ref")
        if kind not in RECORD_KINDS or not isinstance(source_ref, str) or not source_ref:
            raise _Refused(
                "invalid_arguments",
                f"record holds kind (one of {', '.join(RECORD_KINDS)}) and a source_ref that is not empty",
            )
        key = {
            "source_connector": arguments.get("source", DEFAULT_WRITE_SOURCE),
            "kind": kind,
            "source_ref": source_ref,
        }
        return self._written(self._ask(CommandType.WRITE_RECORD, {"record": record, "key": key}, connection))

    def _write_record_status(self, arguments: dict[str, Any]) -> dict[str, Any]:
        connection = self._writable(arguments["connection"])
        status = {
            name: arguments[name] for name in ("code", "label", "detail", "link", "severity") if name in arguments
        }
        payload: dict[str, Any] = {
            "kind": arguments["kind"],
            "source_ref": arguments["source_ref"],
            "status": {**status, "at": self._now().isoformat()},
        }
        if "expected_revision" in arguments:
            payload["expected_revision"] = arguments["expected_revision"]
        answer = self._ask(CommandType.WRITE_RECORD_STATUS, payload, connection)
        return self._written(answer.get("result"))

    @staticmethod
    def _acknowledged(answer: dict[str, Any]) -> dict[str, Any]:
        if answer.get("acknowledged") is not True:
            raise _Refused("not_written", "the connector did not write it")
        return {"acknowledged": True}

    def _write_invoice_status(self, arguments: dict[str, Any]) -> dict[str, Any]:
        connection = self._writable(arguments["connection"])
        status: dict[str, Any] = {
            name: arguments[name]
            for name in ("status_code", "status_label", "status_detail", "link")
            if name in arguments
        }
        if "reference" in arguments:
            status["asp_reference_id"] = arguments["reference"]
        status["timestamp"] = self._now().isoformat()
        payload = {"document_id": arguments["document_id"], "status": status}
        return self._acknowledged(self._ask(CommandType.WRITE_STATUS, payload, connection))

    def _write_invoice_error(self, arguments: dict[str, Any]) -> dict[str, Any]:
        connection = self._writable(arguments["connection"])
        names = ("error_type", "error_code", "error_message", "affected_fields", "suggested_resolution")
        error = {name: arguments[name] for name in names if name in arguments}
        if not all(isinstance(field, str) for field in error.get("affected_fields", [])):
            raise _Refused("invalid_arguments", "affected_fields is a list of field names")
        payload = {"document_id": arguments["document_id"], "error": error}
        return self._acknowledged(self._ask(CommandType.WRITE_ERROR, payload, connection))


# ── helpers ───────────────────────────────────────────────


def _result(request_id: str | int, result: dict[str, Any]) -> McpReply:
    return McpReply(200, {"jsonrpc": "2.0", "id": request_id, "result": result})


def _error(request_id: str | int | None, code: int, message: str, status: int = 200, data: Any = None) -> McpReply:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return McpReply(status, {"jsonrpc": "2.0", "id": request_id, "error": error})


def _unsupported(request_id: str | int, requested: str) -> McpReply:
    return _error(
        request_id,
        UNSUPPORTED_PROTOCOL_VERSION,
        "Unsupported protocol version",
        400,
        {"supported": list(SUPPORTED_VERSIONS), "requested": requested},
    )


def _header_value(sent: str) -> str:
    """A header's value as the body would state it: ``=?base64?...?=`` carries what a header cannot."""
    sent = sent.strip()
    if sent.startswith("=?base64?") and sent.endswith("?="):
        try:
            return base64.b64decode(sent[len("=?base64?") : -2], validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError):
            return sent
    return sent


_TYPES: dict[str, type] = {"string": str, "integer": int, "boolean": bool, "object": dict, "array": list}
_A = {
    "string": "a string",
    "integer": "a whole number",
    "boolean": "true or false",
    "object": "an object",
    "array": "a list",
}


def _problems(tool: _Tool, arguments: dict[str, Any]) -> list[str]:
    """What is wrong with *arguments* for *tool*, in words the assistant can act on. Empty when nothing is."""
    problems = [f"{name} is required" for name in tool.required if name not in arguments]
    for name, value in arguments.items():
        schema = tool.properties.get(name)
        if schema is None:
            known = ", ".join(tool.properties) or "none"
            problems.append(f"{name} is not an argument of {tool.name} (its arguments: {known})")
            continue
        expected = _TYPES[schema["type"]]
        if not isinstance(value, expected) or (expected is int and isinstance(value, bool)):
            problems.append(f"{name} is {_A[schema['type']]}")
        elif "enum" in schema and value not in schema["enum"]:
            problems.append(f"{name} is one of {', '.join(schema['enum'])}")
        elif isinstance(value, str) and len(value) < schema.get("minLength", 0):
            problems.append(f"{name} is not empty")
        elif expected is int and not schema.get("minimum", value) <= value <= schema.get("maximum", value):
            problems.append(f"{name} is from {schema.get('minimum')} to {schema.get('maximum')}")
    return problems


__all__ = [
    "DEFAULT_PAGE",
    "DEFAULT_WRITE_SOURCE",
    "ERROR_WRITES_NOT_ALLOWED",
    "HANDSHAKE_VERSIONS",
    "MAX_PAGE",
    "STATELESS_VERSION",
    "SUPPORTED_VERSIONS",
    "WRITES_FIELD",
    "Connections",
    "McpReply",
    "McpServer",
    "Run",
]
