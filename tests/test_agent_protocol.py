"""The wire protocol between an edge agent and its gateway is one definition, the SDK's."""

from __future__ import annotations

from erp_connector_sdk import agent_protocol
from erp_connector_sdk.agent_protocol import (
    PROTOCOL_HEADER,
    PROTOCOL_MAJOR,
    PROTOCOL_VERSION,
    AgentDispatchError,
    AgentOfflineError,
    CommandStatus,
    CommandType,
    is_compatible,
    parse_protocol,
)


def test_the_wire_protocol_is_one_definition():
    # What is on the wire, and in agents already installed: none of it may change by accident.
    # 1.1 added commands and statuses, 1.2 one command, 1.3 three, 1.4 two; none renamed or removed
    # anything, so the major is still 1.
    assert (PROTOCOL_VERSION, PROTOCOL_MAJOR, PROTOCOL_HEADER) == ("1.4", 1, "X-Agent-Protocol")
    assert [c.value for c in CommandType][:8] == [
        "health_check",
        "fetch_invoice",
        "fetch_invoices_since",
        "fetch_invoices_bulk",
        "write_status",
        "write_error",
        "discover_entities",
        "sample_invoices",
    ]
    assert [c.value for c in CommandType][8:16] == [
        "discover_extension_fields",
        "detect_version",
        "read_records",
        "write_record",
        "commit_sync_position",
        "invoice_state",
        "bill_writer",
        "describe_connector",
    ]
    assert [c.value for c in CommandType][16:17] == ["type_records"]
    assert [c.value for c in CommandType][17:20] == ["read_record_changes", "write_record_status", "read_totals"]
    assert [c.value for c in CommandType][20:] == ["list_attachments", "read_attachment"]
    assert list(agent_protocol.ADDED_IN) == ["1.0", "1.1", "1.2", "1.3", "1.4"]
    assert [c for added in agent_protocol.ADDED_IN.values() for c in added] == list(CommandType)
    assert [s.value for s in CommandStatus] == [
        "pending",
        "dispatched",
        "succeeded",
        "failed",
        "expired",
        "skipped",
        "unsupported",
    ]
    # A command type travels as its value, whichever way it is turned into text.
    assert str(CommandType.FETCH_INVOICE) == f"{CommandType.FETCH_INVOICE}" == "fetch_invoice"
    assert CommandType("write_status") is CommandType.WRITE_STATUS

    # The compatibility rule: the major versions match. Anything unreadable matches nothing.
    assert parse_protocol("1.0") == (1, 0) and parse_protocol("2") == (2, 0) and parse_protocol("1.7") == (1, 7)
    assert parse_protocol(None) == parse_protocol("") == parse_protocol("one") == (0, 0)
    assert is_compatible("1.0") and is_compatible("1.9")
    assert not is_compatible("2.0") and not is_compatible(None) and not is_compatible("garbage")

    assert issubclass(AgentOfflineError, AgentDispatchError) and issubclass(AgentDispatchError, RuntimeError)
    for name in agent_protocol.__all__:
        assert getattr(agent_protocol, name).__class__.__module__ in ("builtins", "enum") or (
            getattr(getattr(agent_protocol, name), "__module__", "") == "erp_connector_sdk.agent_protocol"
        ), name
