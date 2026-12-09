"""The Model Context Protocol layer: the protocol's two generations, and each tool over the shared commands.

The far side is the SDK's own ``CommandAnswerer`` over the made-up Ledgerly connector, as a host
would wire it; where a test needs an answer Ledgerly does not give, ``run`` is a stub.
"""

from __future__ import annotations

import base64
import datetime as _dt
import json
from typing import Any

import pytest

from erp_connector_sdk import mcp
from erp_connector_sdk.agent_protocol import CALLER_PROTOCOL_FIELD, CONNECTION_FIELD, CONNECTOR_FIELD, PROTOCOL_VERSION
from erp_connector_sdk.serve import CommandAnswerer, describe_adapter
from erp_connector_sdk.wire import CommandResult
from tests.remote_fakes import LedgerlyAdapter

CONNECTION = "conn-made-up-1"
META = {
    mcp.META_PROTOCOL_VERSION: mcp.STATELESS_VERSION,
    mcp.META_CLIENT_CAPABILITIES: {},
    "io.modelcontextprotocol/clientInfo": {"name": "a-test", "version": "1"},
}


class Host:
    """What a host gives the layer: one caller's connections, and its commands answered by Ledgerly."""

    def __init__(self) -> None:
        self.adapter = LedgerlyAdapter()
        self.answerer = CommandAnswerer()
        self.commands: list[tuple[str, dict[str, Any]]] = []
        self.rows = [{"id": CONNECTION, "connector": "ledgerly", "state": "active"}]

    def run(self, command_type: str, payload: dict[str, Any]) -> CommandResult:
        self.commands.append((command_type, payload))
        if payload.get(CONNECTION_FIELD) not in (None, CONNECTION):
            return CommandResult.failed("unknown_connection", "not yours")
        return self.answerer.answer(
            self.adapter,
            command_type,
            payload,
            caller="a-test",
            description=lambda: describe_adapter("ledgerly", self.adapter, name="Ledgerly"),
            bill_writer=None,
        )

    def server(self, **kwargs: Any) -> mcp.McpServer:
        return mcp.McpServer(self.run, lambda: self.rows, name="made-up-host", version="1.2.3", **kwargs)


@pytest.fixture
def host() -> Host:
    return Host()


def _request(method: str, params: dict[str, Any] | None = None, *, request_id: Any = 1) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def _call(host: Host, name: str, arguments: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    """A tool's result over the handshake generation: the result object, error results included."""
    reply = host.server(**kwargs).handle(_request("tools/call", {"name": name, "arguments": arguments or {}}))
    assert reply.status == 200, reply.body
    assert reply.body is not None and "result" in reply.body, reply.body
    result = reply.body["result"]
    # What the assistant reads as text is the structured answer, serialised.
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    return result


# ── the handshake generation ─────────────────────────────


def test_initialize_answers_the_version_asked_for_and_names_the_tools_capability(host):
    reply = host.server(title="Made-up host").handle(
        _request(
            "initialize",
            {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "c", "version": "1"}},
        )
    )
    assert reply.status == 200
    result = reply.body["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert result["capabilities"] == {"tools": {"listChanged": False}}
    assert result["serverInfo"] == {"name": "made-up-host", "version": "1.2.3", "title": "Made-up host"}
    assert "list_connections" in result["instructions"]
    assert "resultType" not in result


def test_initialize_with_a_version_this_server_does_not_speak_answers_its_newest_handshake_version(host):
    reply = host.server().handle(_request("initialize", {"protocolVersion": "1999-01-01", "capabilities": {}}))
    assert reply.body["result"]["protocolVersion"] == mcp.HANDSHAKE_VERSIONS[0]


def test_a_notification_takes_no_answer(host):
    reply = host.server().handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert reply == mcp.McpReply(202, None)


def test_ping_answers_an_empty_result(host):
    assert host.server().handle(_request("ping", request_id="p-1")).body == {
        "jsonrpc": "2.0",
        "id": "p-1",
        "result": {},
    }


def test_the_tool_list_is_the_seven_reads_and_every_one_is_marked_read_only(host):
    reply = host.server().handle(_request("tools/list"))
    tools = reply.body["result"]["tools"]
    assert [t["name"] for t in tools] == [
        "list_connections",
        "describe_connector",
        "health_check",
        "read_records",
        "read_record_changes",
        "read_totals",
        "fetch_invoice",
    ]
    for tool in tools:
        assert tool["annotations"]["readOnlyHint"] is True
        assert tool["inputSchema"]["type"] == "object"
        assert tool["inputSchema"]["additionalProperties"] is False
        assert set(tool["inputSchema"]["required"]) <= set(tool["inputSchema"]["properties"])
        assert tool["description"]
    assert "resultType" not in reply.body["result"]


def test_no_tool_names_a_command_that_writes(host):
    host.server().handle(_request("tools/list"))
    for name in ("list_connections", "describe_connector", "health_check", "read_records", "fetch_invoice"):
        arguments: dict[str, Any] = {}
        if name not in ("list_connections", "describe_connector"):
            arguments["connection"] = CONNECTION
        if name == "read_records":
            arguments["kind"] = "customer"
        if name == "fetch_invoice":
            arguments["document_id"] = "inv-1001"
        assert _call(host, name, arguments)["isError"] is False
    assert {command for command, _ in host.commands} <= {
        "describe_connector",
        "health_check",
        "read_records",
        "type_records",
        "fetch_invoice",
    }
    assert not [name for name, _, _ in host.adapter.calls if name.startswith("write")]


def test_an_unknown_method_and_an_unknown_tool_are_protocol_errors(host):
    reply = host.server().handle(_request("resources/list"))
    assert reply.status == 200 and reply.body["error"]["code"] == mcp.METHOD_NOT_FOUND
    reply = host.server().handle(_request("tools/call", {"name": "write_record", "arguments": {}}))
    assert reply.body["error"]["code"] == mcp.INVALID_PARAMS
    assert host.commands == []


@pytest.mark.parametrize(
    "message",
    [
        [{"jsonrpc": "2.0", "id": 1, "method": "ping"}],
        {"id": 1, "method": "ping"},
        {"jsonrpc": "2.0", "id": 1},
        {"jsonrpc": "2.0", "id": True, "method": "ping"},
        {"jsonrpc": "2.0", "id": 1.5, "method": "ping"},
        "ping",
    ],
)
def test_what_is_not_one_request_is_refused(host, message):
    reply = host.server().handle(message)
    assert reply.status == 400 and reply.body["error"]["code"] == mcp.INVALID_REQUEST


def test_a_body_that_is_not_json_is_a_parse_error(host):
    reply = host.server().handle_text(b"{not json")
    assert reply.status == 400 and reply.body["error"]["code"] == mcp.PARSE_ERROR
    assert host.server().handle_text(json.dumps(_request("ping"))).body["result"] == {}


def test_a_handshake_request_stating_a_version_nobody_speaks_is_refused(host):
    reply = host.server().handle(_request("tools/list"), headers={"mcp-protocol-version": "1999-01-01"})
    assert reply.status == 400
    assert reply.body["error"]["code"] == mcp.UNSUPPORTED_PROTOCOL_VERSION
    assert reply.body["error"]["data"] == {"supported": list(mcp.SUPPORTED_VERSIONS), "requested": "1999-01-01"}
    assert host.server().handle(_request("tools/list"), headers={"MCP-Protocol-Version": "2025-06-18"}).status == 200


# ── the stateless generation ─────────────────────────────


def _headers(method: str, name: str | None = None) -> dict[str, str]:
    headers = {"MCP-Protocol-Version": mcp.STATELESS_VERSION, "Mcp-Method": method}
    if name is not None:
        headers["Mcp-Name"] = name
    return headers


def test_discover_names_the_versions_the_capabilities_and_the_server(host):
    reply = host.server().handle(_request("server/discover", {"_meta": META}), headers=_headers("server/discover"))
    assert reply.status == 200, reply.body
    result = reply.body["result"]
    assert result["resultType"] == "complete"
    assert result["supportedVersions"] == list(mcp.SUPPORTED_VERSIONS)
    assert result["capabilities"] == {"tools": {}}
    assert result["_meta"] == {mcp.META_SERVER_INFO: {"name": "made-up-host", "version": "1.2.3"}}
    assert result["ttlMs"] > 0 and result["cacheScope"] in ("public", "private")


def test_a_stateless_tool_list_and_call_carry_the_result_type_and_the_server(host):
    listed = host.server().handle(_request("tools/list", {"_meta": META}), headers=_headers("tools/list"))
    assert listed.status == 200
    assert listed.body["result"]["resultType"] == "complete"
    assert len(listed.body["result"]["tools"]) == 7
    assert listed.body["result"]["ttlMs"] > 0 and listed.body["result"]["cacheScope"] == "private"
    called = host.server().handle(
        _request("tools/call", {"name": "list_connections", "arguments": {}, "_meta": META}),
        headers=_headers("tools/call", "list_connections"),
    )
    assert called.status == 200
    result = called.body["result"]
    assert result["resultType"] == "complete" and result["isError"] is False
    assert result["structuredContent"] == {"connections": host.rows}
    assert result["_meta"][mcp.META_SERVER_INFO]["name"] == "made-up-host"
    assert "ttlMs" not in result


def test_a_stateless_request_needs_no_handshake_and_no_headers_on_a_transport_without_them(host):
    reply = host.server().handle(_request("tools/list", {"_meta": META}))
    assert reply.status == 200 and reply.body["result"]["resultType"] == "complete"


def test_a_stateless_version_this_server_does_not_speak_is_refused_with_the_ones_it_does(host):
    meta = {**META, mcp.META_PROTOCOL_VERSION: "2027-01-01"}
    reply = host.server().handle(_request("tools/list", {"_meta": meta}))
    assert reply.status == 400
    assert reply.body["error"]["code"] == mcp.UNSUPPORTED_PROTOCOL_VERSION
    assert reply.body["error"]["data"]["requested"] == "2027-01-01"


def test_a_stateless_request_without_client_capabilities_is_refused(host):
    reply = host.server().handle(_request("tools/list", {"_meta": {mcp.META_PROTOCOL_VERSION: mcp.STATELESS_VERSION}}))
    assert reply.status == 400 and reply.body["error"]["code"] == mcp.INVALID_PARAMS


@pytest.mark.parametrize(
    ("headers", "said"),
    [
        ({"Mcp-Method": "tools/call", "Mcp-Name": "health_check"}, "MCP-Protocol-Version header is missing"),
        ({"MCP-Protocol-Version": "2025-11-25", "Mcp-Method": "tools/call", "Mcp-Name": "health_check"}, "2025-11-25"),
        ({"MCP-Protocol-Version": mcp.STATELESS_VERSION, "Mcp-Name": "health_check"}, "Mcp-Method header is missing"),
        ({"MCP-Protocol-Version": mcp.STATELESS_VERSION, "Mcp-Method": "tools/list", "Mcp-Name": "x"}, "tools/list"),
        ({"MCP-Protocol-Version": mcp.STATELESS_VERSION, "Mcp-Method": "tools/call"}, "Mcp-Name header is missing"),
        ({"MCP-Protocol-Version": mcp.STATELESS_VERSION, "Mcp-Method": "tools/call", "Mcp-Name": "other"}, "other"),
    ],
)
def test_stateless_headers_that_disagree_with_the_body_are_refused_before_anything_runs(host, headers, said):
    message = _request("tools/call", {"name": "health_check", "arguments": {"connection": CONNECTION}, "_meta": META})
    reply = host.server().handle(message, headers=headers)
    assert reply.status == 400
    assert reply.body["error"]["code"] == mcp.HEADER_MISMATCH
    assert said in reply.body["error"]["message"]
    assert host.commands == []


def test_a_header_value_may_come_base64_wrapped_and_header_names_in_any_case(host):
    wrapped = "=?base64?" + base64.b64encode(b"list_connections").decode() + "?="
    reply = host.server().handle(
        _request("tools/call", {"name": "list_connections", "_meta": META}),
        headers={"mcp-protocol-version": mcp.STATELESS_VERSION, "MCP-METHOD": "tools/call", "mcp-name": wrapped},
    )
    assert reply.status == 200 and reply.body["result"]["isError"] is False


def test_stateless_unknowns_carry_their_http_status(host):
    reply = host.server().handle(_request("ping", {"_meta": META}), headers=_headers("ping"))
    assert reply.status == 404 and reply.body["error"]["code"] == mcp.METHOD_NOT_FOUND
    reply = host.server().handle(
        _request("tools/call", {"name": "nope", "_meta": META}), headers=_headers("tools/call", "nope")
    )
    assert reply.status == 400 and reply.body["error"]["code"] == mcp.INVALID_PARAMS


def test_discover_without_the_meta_and_a_stateless_header_without_it_are_refused(host):
    assert host.server().handle(_request("server/discover")).body["error"]["code"] == mcp.INVALID_PARAMS
    reply = host.server().handle(_request("tools/list"), headers={"MCP-Protocol-Version": mcp.STATELESS_VERSION})
    assert reply.status == 400 and reply.body["error"]["code"] == mcp.INVALID_PARAMS


# ── the tools ────────────────────────────────────────────


def test_list_connections_shows_what_the_host_gave_and_runs_no_command(host):
    assert _call(host, "list_connections")["structuredContent"] == {"connections": host.rows}
    assert host.commands == []


def test_every_command_names_the_connection_its_connector_and_the_protocol(host):
    assert _call(host, "health_check", {"connection": CONNECTION})["structuredContent"]["status"] == "healthy"
    command, payload = host.commands[0]
    assert command == "health_check"
    assert payload == {
        CONNECTION_FIELD: CONNECTION,
        CONNECTOR_FIELD: "ledgerly",
        CALLER_PROTOCOL_FIELD: PROTOCOL_VERSION,
    }


def test_a_connection_the_caller_does_not_have_is_an_error_result_and_no_command_runs(host):
    result = _call(host, "health_check", {"connection": "conn-of-someone-else"})
    assert result["isError"] is True
    assert result["structuredContent"]["error"]["code"] == "unknown_connection"
    assert host.commands == []


def test_describe_connector_by_connection_by_code_and_for_all(host):
    by_connection = _call(host, "describe_connector", {"connection": CONNECTION})["structuredContent"]
    assert by_connection["connectors"][0]["code"] == "ledgerly"
    assert by_connection["connectors"][0]["books_read_kinds"] == ["customer"]
    _call(host, "describe_connector", {"connector": "ledgerly"})
    _call(host, "describe_connector")
    assert [payload.get(CONNECTOR_FIELD) for _, payload in host.commands] == ["ledgerly", "ledgerly", ""]
    wrong = _call(host, "describe_connector", {"connection": CONNECTION, "connector": "other"})
    assert wrong["isError"] is True and len(host.commands) == 3


def test_read_records_pages_and_answers_the_typed_form(host):
    first = _call(host, "read_records", {"connection": CONNECTION, "kind": "customer", "page_size": 3})
    page = first["structuredContent"]
    assert page["form"] == "typed" and page["count"] == 3 and page["kind"] == "customer"
    assert [r["source_ref"] for r in page["records"]] == ["c-0", "c-1", "c-2"]
    assert page["records"][0]["name"] == "Customer 0" and page["records"][0]["kind"] == "customer"
    seen = 3
    token = page["next_page_token"]
    while token:
        page = _call(
            host, "read_records", {"connection": CONNECTION, "kind": "customer", "page_token": token, "page_size": 3}
        )["structuredContent"]
        seen += page["count"]
        token = page["next_page_token"]
    assert seen == 7
    assert [command for command, _ in host.commands][:2] == ["read_records", "type_records"]


def test_read_records_raw_shows_the_erp_s_own_record_and_types_nothing(host):
    page = _call(host, "read_records", {"connection": CONNECTION, "kind": "customer", "raw": True})["structuredContent"]
    assert page["form"] == "raw" and page["count"] == 7
    assert page["records"][0]["data"] == {"name": "Customer 0", "balance": "10.125"}
    assert [command for command, _ in host.commands] == ["read_records"]


def test_the_default_page_and_the_host_s_ceiling(host):
    _call(host, "read_records", {"connection": CONNECTION, "kind": "customer", "raw": True})
    assert host.commands[-1][1]["page_size"] == mcp.DEFAULT_PAGE
    _call(
        host, "read_records", {"connection": CONNECTION, "kind": "customer", "raw": True, "page_size": 90}, max_page=5
    )
    assert host.commands[-1][1]["page_size"] == 5
    with pytest.raises(ValueError):
        host.server(max_page=mcp.MAX_PAGE + 1)


def test_a_cursor_goes_with_the_first_page_only():
    seen: list[tuple[str, dict[str, Any]]] = []
    server = _stub({"read_record_changes": {"kind": "supplier", "entries": []}}, seen)
    arguments = {"connection": CONNECTION, "kind": "supplier", "cursor": "c-1", "page_token": "t", "raw": True}
    server.handle(_request("tools/call", {"name": "read_record_changes", "arguments": arguments}))
    assert "cursor" not in seen[0][1] and seen[0][1]["page_token"] == "t"


def test_the_read_takes_no_since_which_is_on_its_way_out(host):
    result = _call(host, "read_records", {"connection": CONNECTION, "kind": "customer", "since": "2026-06-01"})
    assert result["isError"] is True and host.commands == []


def test_a_record_with_no_typed_form_says_why_in_its_place(host):
    raw = {
        "kind": "customer",
        "source_connector": "ledgerly",
        "erp_id": "archived",
        "data": {"name": "Gone"},
        "fetched_at": "2026-06-01T00:00:00Z",
    }
    good = {**raw, "erp_id": "c-9", "data": {"name": "Here"}}

    def run(command_type: str, payload: dict[str, Any]) -> CommandResult:
        if command_type == "read_records":
            return CommandResult.succeeded({"kind": "customer", "records": [raw, good], "next_page_token": None})
        return host.run(command_type, payload)

    server = mcp.McpServer(run, lambda: host.rows, name="h", version="1")
    reply = server.handle(
        _request("tools/call", {"name": "read_records", "arguments": {"connection": CONNECTION, "kind": "customer"}})
    )
    records = reply.body["result"]["structuredContent"]["records"]
    assert records[0]["erp_id"] == "archived" and "archived" in records[0]["not_typeable"]
    assert records[1]["name"] == "Here"


def test_where_typing_is_refused_the_raw_records_are_shown_and_the_form_says_so(host):
    def run(command_type: str, payload: dict[str, Any]) -> CommandResult:
        if command_type == "type_records":
            return CommandResult.unsupported(command_type)
        return host.run(command_type, payload)

    server = mcp.McpServer(run, lambda: host.rows, name="h", version="1")
    reply = server.handle(
        _request("tools/call", {"name": "read_records", "arguments": {"connection": CONNECTION, "kind": "customer"}})
    )
    page = reply.body["result"]["structuredContent"]
    assert reply.body["result"]["isError"] is False
    assert page["form"] == "raw" and page["records"][0]["erp_id"] == "c-0"


def _stub(answers: dict[str, dict[str, Any]], seen: list[tuple[str, dict[str, Any]]]) -> mcp.McpServer:
    def run(command_type: str, payload: dict[str, Any]) -> CommandResult:
        seen.append((command_type, payload))
        return CommandResult.succeeded(answers[command_type])

    return mcp.McpServer(run, lambda: [{"id": CONNECTION, "connector": "buyly"}], name="h", version="1")


def test_read_record_changes_keeps_the_order_types_the_records_and_passes_tombstones_and_the_cursor():
    record = {
        "kind": "supplier",
        "source_connector": "buyly",
        "erp_id": "s-1",
        "data": {"name": "Acme"},
        "fetched_at": "2026-06-01T00:00:00Z",
    }
    tombstone = {"kind": "supplier", "source_ref": "s-0", "reason": "deleted"}
    typed = {"kind": "supplier", "source_ref": "s-1", "name": "Acme"}
    seen: list[tuple[str, dict[str, Any]]] = []
    server = _stub(
        {
            "read_record_changes": {
                "kind": "supplier",
                "entries": [{"tombstone": tombstone}, {"record": record}],
                "next_page_token": None,
                "next_cursor": "cursor-2",
                "complete": True,
            },
            "type_records": {"results": [{"kind": "supplier", "erp_id": "s-1", "record": typed}]},
        },
        seen,
    )
    reply = server.handle(
        _request(
            "tools/call",
            {
                "name": "read_record_changes",
                "arguments": {"connection": CONNECTION, "kind": "supplier", "cursor": "cursor-1"},
            },
        )
    )
    page = reply.body["result"]["structuredContent"]
    assert page["changes"] == [{"tombstone": tombstone}, {"record": typed}]
    assert page["next_cursor"] == "cursor-2" and page["complete"] is True and page["next_page_token"] is None
    assert seen[0][0] == "read_record_changes" and seen[0][1]["cursor"] == "cursor-1"
    assert seen[1] == (
        "type_records",
        {
            "records": [record],
            CONNECTION_FIELD: CONNECTION,
            CONNECTOR_FIELD: "buyly",
            CALLER_PROTOCOL_FIELD: PROTOCOL_VERSION,
        },
    )


def test_read_totals_sends_the_period_and_answers_the_totals():
    total = {"kind": "purchase", "party": "s-1", "period": {"start": "2026-04-01", "end": "2026-04-30"}, "count": 2}
    seen: list[tuple[str, dict[str, Any]]] = []
    server = _stub({"read_totals": {"totals": [total]}}, seen)
    reply = server.handle(
        _request(
            "tools/call",
            {
                "name": "read_totals",
                "arguments": {"connection": CONNECTION, "kind": "purchase", "start": "2026-04-01", "end": "2026-04-30"},
            },
        )
    )
    assert reply.body["result"]["structuredContent"] == {"totals": [total]}
    assert seen[0][1]["period"] == {"start": "2026-04-01", "end": "2026-04-30"}
    assert seen[0][1]["group_by"] == "party" and seen[0][1]["kind"] == "purchase"


def test_fetch_invoice_answers_the_normalised_invoice(host):
    result = _call(host, "fetch_invoice", {"connection": CONNECTION, "document_id": "inv-1001"})
    assert result["structuredContent"]["invoice"]["erp_document_id"] == "inv-1001"


def test_a_command_that_failed_is_an_error_result_with_its_code_and_message(host):
    result = _call(host, "read_records", {"connection": CONNECTION, "kind": "voucher"})
    assert result["isError"] is True
    error = result["structuredContent"]["error"]
    assert error["code"] and "voucher" in error["message"]


@pytest.mark.parametrize(
    ("arguments", "said"),
    [
        ({"kind": "customer"}, "connection is required"),
        ({"connection": CONNECTION, "kind": "invoice"}, "kind is one of"),
        ({"connection": CONNECTION, "kind": "customer", "page_size": 0}, "page_size is from 1 to 100"),
        ({"connection": CONNECTION, "kind": "customer", "page_size": 101}, "page_size is from 1 to 100"),
        ({"connection": CONNECTION, "kind": "customer", "page_size": True}, "page_size is a whole number"),
        ({"connection": CONNECTION, "kind": "customer", "raw": "yes"}, "raw is true or false"),
        ({"connection": "", "kind": "customer"}, "connection is not empty"),
        ({"connection": CONNECTION, "kind": "customer", "limit": 5}, "limit is not an argument of read_records"),
    ],
)
def test_arguments_the_tool_does_not_take_are_an_error_result_the_assistant_can_act_on(host, arguments, said):
    result = _call(host, "read_records", arguments)
    assert result["isError"] is True
    assert result["structuredContent"]["error"]["code"] == "invalid_arguments"
    assert said in result["structuredContent"]["error"]["message"]
    assert host.commands == []


def test_a_host_s_own_failure_shows_its_type_and_none_of_its_words():
    def run(command_type: str, payload: dict[str, Any]) -> CommandResult:
        raise RuntimeError("the vault said: made-up-secret-value")

    server = mcp.McpServer(run, lambda: [{"id": CONNECTION, "connector": "x"}], name="h", version="1")
    reply = server.handle(_request("tools/call", {"name": "health_check", "arguments": {"connection": CONNECTION}}))
    assert reply.body["result"]["isError"] is True
    assert "made-up-secret-value" not in json.dumps(reply.body)
    assert reply.body["result"]["structuredContent"]["error"]["code"] == "RuntimeError"


# ── the tools that write ─────────────────────────────────

AT = _dt.datetime(2026, 12, 9, 10, 30, tzinfo=_dt.UTC)
WRITE_TOOLS = ["write_record", "write_record_status", "write_invoice_status", "write_invoice_error"]
CUSTOMER_RECORD = {"kind": "customer", "source_ref": "my-1", "name": "Example Customer Ltd"}


@pytest.fixture
def writing(host) -> Host:
    """A host that offers the write tools, with one connection that takes writes and one that does not."""
    host.rows = [
        {"id": CONNECTION, "connector": "ledgerly", "state": "active", "writes": True},
        {"id": "conn-read-only", "connector": "ledgerly", "state": "active", "writes": False},
    ]
    return host


def _write(host: Host, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return _call(host, name, arguments, writes=True, now=lambda: AT)


def test_a_server_built_without_writes_offers_no_write_tool_and_knows_none(host):
    host.rows[0]["writes"] = True  # the connection's say alone is not enough
    names = [t["name"] for t in host.server().handle(_request("tools/list")).body["result"]["tools"]]
    assert not set(names) & set(WRITE_TOOLS)
    reply = host.server().handle(
        _request("tools/call", {"name": "write_record", "arguments": {"connection": CONNECTION, "record": {}}})
    )
    assert reply.body["error"]["code"] == mcp.INVALID_PARAMS
    assert host.commands == [] and host.adapter.written == {}
    assert (
        "No tool here changes anything" in host.server().handle(_request("initialize")).body["result"]["instructions"]
    )


def test_with_writes_the_four_are_listed_after_the_reads_and_marked_as_writing(writing):
    reply = writing.server(writes=True).handle(_request("tools/list"))
    tools = {t["name"]: t for t in reply.body["result"]["tools"]}
    assert list(tools)[-4:] == WRITE_TOOLS and len(tools) == 11
    for name in WRITE_TOOLS:
        assert tools[name]["annotations"]["readOnlyHint"] is False
        assert tools[name]["annotations"]["destructiveHint"] is (name == "write_record")
    assert tools["read_records"]["annotations"] == {"title": "Read records", "readOnlyHint": True}
    told = writing.server(writes=True).handle(_request("initialize")).body["result"]["instructions"]
    assert "only when the person asked" in told and "No tool here changes anything" not in told
    assert (
        writing.server(writes=True, instructions="ours").handle(_request("initialize")).body["result"]["instructions"]
        == "ours"
    )


@pytest.mark.parametrize("name", WRITE_TOOLS)
def test_a_connection_that_does_not_say_writes_true_takes_none_and_no_command_runs(writing, name):
    arguments = {
        "write_record": {"record": CUSTOMER_RECORD},
        "write_record_status": {"kind": "supplier", "source_ref": "s-1", "code": "checked"},
        "write_invoice_status": {"document_id": "inv-1001", "status_code": "submitted"},
        "write_invoice_error": {"document_id": "inv-1001", "error_type": "validation_error"},
    }[name]
    for connection in ("conn-read-only", "conn-of-someone-else"):
        result = _write(writing, name, {"connection": connection, **arguments})
        assert result["isError"] is True
        expected = mcp.ERROR_WRITES_NOT_ALLOWED if connection == "conn-read-only" else "unknown_connection"
        assert result["structuredContent"]["error"]["code"] == expected
    for value in ("true", 1, None):  # only the boolean true allows
        writing.rows[0]["writes"] = value
        refused = _write(writing, name, {"connection": CONNECTION, **arguments})
        assert refused["structuredContent"]["error"]["code"] == mcp.ERROR_WRITES_NOT_ALLOWED
    assert writing.commands == [] and writing.adapter.written == {}
    assert not [call for call in writing.adapter.calls if call[0].startswith("write")]


def test_write_record_writes_once_under_its_key_and_a_repeat_answers_the_same_record(writing):
    first = _write(writing, "write_record", {"connection": CONNECTION, "record": CUSTOMER_RECORD})
    assert first["isError"] is False
    assert first["structuredContent"]["ok"] is True and first["structuredContent"]["created"] is True
    command, payload = writing.commands[-1]
    assert command == "write_record"
    assert payload["key"] == {"source_connector": mcp.DEFAULT_WRITE_SOURCE, "kind": "customer", "source_ref": "my-1"}
    assert payload["record"] == CUSTOMER_RECORD
    again = _write(writing, "write_record", {"connection": CONNECTION, "record": CUSTOMER_RECORD})
    assert again["structuredContent"]["erp_id"] == first["structuredContent"]["erp_id"]
    assert again["structuredContent"]["created"] is False
    _write(writing, "write_record", {"connection": CONNECTION, "record": CUSTOMER_RECORD, "source": "zoho_books"})
    assert writing.commands[-1][1]["key"]["source_connector"] == "zoho_books"


def test_a_refused_write_is_an_error_result_that_names_what_to_write_first(writing):
    ledger = {"kind": "ledger", "source_ref": "l-2", "name": "Sub", "nature": "asset", "parent": "l-1"}
    result = _write(writing, "write_record", {"connection": CONNECTION, "record": ledger})
    assert result["isError"] is True
    error = result["structuredContent"]["error"]
    assert error["code"] == "missing_dependency" and "ledger l-1" in error["message"]
    unsupported = _write(
        writing,
        "write_record",
        {"connection": CONNECTION, "record": {"kind": "item", "source_ref": "i-1", "name": "X"}},
    )
    assert unsupported["structuredContent"]["error"]["code"] == "unsupported_kind"


@pytest.mark.parametrize(
    "record",
    [{}, {"kind": "customer"}, {"kind": "customer", "source_ref": ""}, {"kind": "sales_receipt", "source_ref": "r-1"}],
)
def test_a_record_without_a_kind_of_the_books_or_a_source_ref_is_refused_before_any_command(writing, record):
    result = _write(writing, "write_record", {"connection": CONNECTION, "record": record})
    assert result["structuredContent"]["error"]["code"] == "invalid_arguments"
    assert writing.commands == []


def test_a_record_the_far_side_cannot_read_is_an_error_result_that_quotes_none_of_it(writing):
    record = {"kind": "customer", "source_ref": "my-2", "name": 5, "made_up_field": "made-up-account-number"}
    result = _write(writing, "write_record", {"connection": CONNECTION, "record": record})
    assert result["isError"] is True and result["structuredContent"]["error"]["code"] == "bad_request"
    assert "made-up-account-number" not in json.dumps(result)


def test_write_invoice_status_stamps_the_time_and_writes_through_the_connector(writing):
    arguments = {
        "connection": CONNECTION,
        "document_id": "inv-1001",
        "status_code": "submitted",
        "status_label": "Submitted",
        "reference": "ref-9",
    }
    result = _write(writing, "write_invoice_status", arguments)
    assert result["isError"] is False and result["structuredContent"] == {"acknowledged": True}
    command, payload = writing.commands[-1]
    assert command == "write_status" and payload["document_id"] == "inv-1001"
    assert payload["status"] == {
        "status_code": "submitted",
        "status_label": "Submitted",
        "asp_reference_id": "ref-9",
        "timestamp": AT.isoformat(),
    }
    assert ("write_status", ("inv-1001", "submitted"), {}) in writing.adapter.calls


def _writing_stub(answers: dict[str, dict[str, Any]], seen: list[tuple[str, dict[str, Any]]]) -> mcp.McpServer:
    def run(command_type: str, payload: dict[str, Any]) -> CommandResult:
        seen.append((command_type, payload))
        return CommandResult.succeeded(answers[command_type])

    rows = [{"id": CONNECTION, "connector": "buyly", "writes": True}]
    return mcp.McpServer(run, lambda: rows, name="h", version="1", writes=True, now=lambda: AT)


def test_write_record_status_sends_the_status_and_answers_the_write():
    seen: list[tuple[str, dict[str, Any]]] = []
    server = _writing_stub({"write_record_status": {"result": {"ok": True, "erp_id": "s-1", "revision": "7"}}}, seen)
    arguments = {
        "connection": CONNECTION,
        "kind": "supplier",
        "source_ref": "s-1",
        "code": "bank_checked",
        "label": "Bank details checked",
        "severity": "warning",
        "expected_revision": "6",
    }
    reply = server.handle(_request("tools/call", {"name": "write_record_status", "arguments": arguments}))
    assert reply.body["result"]["isError"] is False
    assert reply.body["result"]["structuredContent"] == {"ok": True, "erp_id": "s-1", "revision": "7"}
    command, payload = seen[0]
    assert command == "write_record_status"
    assert payload["kind"] == "supplier" and payload["source_ref"] == "s-1" and payload["expected_revision"] == "6"
    assert payload["status"] == {
        "code": "bank_checked",
        "label": "Bank details checked",
        "severity": "warning",
        "at": AT.isoformat(),
    }
    # The shape is the wire's own: the far side reads it.
    from erp_connector_sdk.wire import WriteRecordStatusRequest

    WriteRecordStatusRequest.model_validate(payload)


def test_a_refused_status_and_an_unacknowledged_write_are_error_results():
    seen: list[tuple[str, dict[str, Any]]] = []
    refused = {"result": {"ok": False, "reason": "conflict", "detail": "the record changed"}}
    server = _writing_stub({"write_record_status": refused, "write_error": {"acknowledged": False}}, seen)
    arguments = {"connection": CONNECTION, "kind": "supplier", "source_ref": "s-1", "code": "c"}
    result = server.handle(_request("tools/call", {"name": "write_record_status", "arguments": arguments})).body[
        "result"
    ]
    assert result["isError"] is True
    assert result["structuredContent"]["error"] == {"code": "conflict", "message": "the record changed"}
    arguments = {"connection": CONNECTION, "document_id": "inv-1", "error_type": "validation_error"}
    result = server.handle(_request("tools/call", {"name": "write_invoice_error", "arguments": arguments})).body[
        "result"
    ]
    assert result["isError"] is True and result["structuredContent"]["error"]["code"] == "not_written"


def test_write_invoice_error_sends_an_error_the_far_side_reads():
    from erp_connector_sdk.types import ErrorPayload

    seen: list[tuple[str, dict[str, Any]]] = []
    server = _writing_stub({"write_error": {"acknowledged": True}}, seen)
    arguments = {
        "connection": CONNECTION,
        "document_id": "inv-1",
        "error_type": "missing_field",
        "error_message": "The buyer's tax number is missing",
        "affected_fields": ["buyer.tax_number"],
        "suggested_resolution": "Add it on the customer",
    }
    reply = server.handle(_request("tools/call", {"name": "write_invoice_error", "arguments": arguments}))
    assert reply.body["result"]["structuredContent"] == {"acknowledged": True}
    command, payload = seen[0]
    assert command == "write_error" and payload["document_id"] == "inv-1"
    assert ErrorPayload(**payload["error"]).affected_fields == ["buyer.tax_number"]
    bad = {**arguments, "affected_fields": [1]}
    result = server.handle(_request("tools/call", {"name": "write_invoice_error", "arguments": bad})).body["result"]
    assert result["structuredContent"]["error"]["code"] == "invalid_arguments" and len(seen) == 1
    wrong_type = {**arguments, "error_type": "made_up"}
    result = server.handle(_request("tools/call", {"name": "write_invoice_error", "arguments": wrong_type})).body[
        "result"
    ]
    assert "error_type is one of" in result["structuredContent"]["error"]["message"]


def test_the_argument_types_a_write_takes_are_checked(writing):
    result = _write(writing, "write_record", {"connection": CONNECTION, "record": "a customer"})
    assert "record is an object" in result["structuredContent"]["error"]["message"]
    result = _write(
        writing,
        "write_invoice_error",
        {"connection": CONNECTION, "document_id": "i", "error_type": "validation_error", "affected_fields": "x"},
    )
    assert "affected_fields is a list" in result["structuredContent"]["error"]["message"]
    assert writing.commands == []
