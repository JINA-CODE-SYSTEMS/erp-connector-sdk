"""A named table the host keeps, as a connector's helper is handed it.

Some ERPs name a tax treatment with a short code that only means something in
one company's books. Which of those codes stands for which tax category is the
company's own answer, kept by the host in a named table. A connector's helper
that turns one into the other takes the table through this protocol; it never
imports whatever holds it.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable


@runtime_checkable
class TableLookup(Protocol):
    """Something that can look a value up in a named table and say how it found it."""

    def resolve_with_provenance(self, table_name: str, erp_value: str) -> tuple[str | None, str]:
        """``(value, how)``. *how* is ``"exact"`` for a row of the table itself and ``"miss"`` when
        the table has no row for *erp_value*; a caller treats a miss as "flag it", never as a guess."""
        ...


__all__ = ["TableLookup"]
