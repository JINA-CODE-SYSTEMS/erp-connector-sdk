"""The wire protocol between an edge agent and its gateway is one definition, the SDK's (#3979)."""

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
    assert (PROTOCOL_VERSION, PROTOCOL_MAJOR, PROTOCOL_HEADER) == ("1.0", 1, "X-Agent-Protocol")
    assert [c.value for c in CommandType] == [
        "health_check",
        "fetch_invoice",
        "fetch_invoices_since",
        "fetch_invoices_bulk",
        "write_status",
        "write_error",
        "discover_entities",
        "sample_invoices",
    ]
    assert [s.value for s in CommandStatus] == ["pending", "dispatched", "succeeded", "failed", "expired"]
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
