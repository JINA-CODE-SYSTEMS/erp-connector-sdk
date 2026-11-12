"""The wire protocol between an edge agent and the gateway it reports to (#249, #263, #3979).

An edge agent runs a connector on the customer's own machine and takes its
work from a gateway: a queue of commands, each one a call of the connector
contract (check health, fetch a document, write a status back). Both halves
parse the same few words, so the words are defined once, here, and neither half
depends on the other.

The values are on the wire and in installed agents: a command type or a status
is never renamed, and :data:`PROTOCOL_MAJOR` moves only when an old agent could
no longer understand a new gateway.
"""

from __future__ import annotations

from enum import StrEnum

PROTOCOL_VERSION = "1.0"
PROTOCOL_MAJOR = 1
#: The HTTP header an agent states its protocol version in.
PROTOCOL_HEADER = "X-Agent-Protocol"


class CommandType(StrEnum):
    """What an agent can be asked to do: one member per call of the connector contract."""

    HEALTH_CHECK = "health_check"
    FETCH_INVOICE = "fetch_invoice"
    FETCH_INVOICES_SINCE = "fetch_invoices_since"
    FETCH_INVOICES_BULK = "fetch_invoices_bulk"
    WRITE_STATUS = "write_status"
    WRITE_ERROR = "write_error"
    DISCOVER_ENTITIES = "discover_entities"
    SAMPLE_INVOICES = "sample_invoices"


class CommandStatus(StrEnum):
    """Where one command stands."""

    PENDING = "pending"
    DISPATCHED = "dispatched"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    EXPIRED = "expired"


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


__all__ = [
    "PROTOCOL_HEADER",
    "PROTOCOL_MAJOR",
    "PROTOCOL_VERSION",
    "AgentDispatchError",
    "AgentOfflineError",
    "CommandStatus",
    "CommandType",
    "is_compatible",
    "parse_protocol",
]
