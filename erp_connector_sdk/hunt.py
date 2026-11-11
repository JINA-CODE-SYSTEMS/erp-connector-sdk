"""#2585 (epic #2583 ii) — the contract a connector's sample-hunt map is written against.

Each connector declares, in its own sub-app, which declared cases its ERP can be
asked for directly and which it cannot fetch at all
(``connectors/<erp>/sample_hunt.py``, hung on the adapter class as
``sample_hunt``). The planner (``core.onboarding.stratification``) reads that
declaration and never the other way round, so no planner code names a connector
(Connector Standard rule 1).

A LEAF MODULE ON PURPOSE. Adapter modules import this at class-definition time,
and adapters load early (``core.api.connector_poll`` imports several at module
scope). The planner pulls in the coverage catalogue and, through it, the quality
gate; importing that from an adapter module would make a cheap declaration
drag the classifier into app loading. Stdlib only.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

#: The ERP is asked for this kind of document directly.
METHOD_FILTER = "filter"
#: The ERP cannot be asked; the fetch window is taken wide and sorted here.
METHOD_WINDOW = "window"
#: This connection cannot fetch this kind of document at all.
METHOD_UNAVAILABLE = "unavailable"
#: Seeded: the demo catalogue supplies it.
METHOD_CATALOGUE = "catalogue"


@dataclass(frozen=True)
class HuntCapabilities:
    """What one connector can ask its ERP for when hunting a declared case.

    Both maps are keyed by coverage scenario (``coverage_matrix.SCENARIOS``).

    * ``filters`` — the cases the ERP can be asked for directly, each with a
      plain line saying how ("Odoo is asked for customer credit notes"). The
      line is recorded on the batch, not executed: executing is the connector's
      own ``fetch_sample_hunt``.
    * ``unfetchable`` — the cases this connection cannot fetch AT ALL, each with
      the reason in words an operator can read. Listing a case here is what
      turns "none among the documents we checked" into "we could not look".

    Any case in neither map is hunted by over-fetching the window and sorting it
    server-side — always possible, never an error. A connector that declares no
    map at all hunts everything that way.
    """

    filters: Mapping[str, str] = field(default_factory=dict)
    unfetchable: Mapping[str, str] = field(default_factory=dict)

    def method_for(self, scenario: str) -> str:
        if scenario in self.unfetchable:
            return METHOD_UNAVAILABLE
        if scenario in self.filters:
            return METHOD_FILTER
        return METHOD_WINDOW

    def reason_for(self, scenario: str) -> str:
        return str(self.unfetchable.get(scenario) or self.filters.get(scenario) or "")


__all__ = [
    "METHOD_CATALOGUE",
    "METHOD_FILTER",
    "METHOD_UNAVAILABLE",
    "METHOD_WINDOW",
    "HuntCapabilities",
]
