"""The readiness tier a connector declares: what has it actually been exercised against?

Every connector's ``CAPABILITIES.md`` carries one machine-readable row, placed with its
``sandbox:`` prose (which says the same thing in words)::

    readiness_tier: live_instance    # a real, running instance of the ERP was exercised
    readiness_tier: vendor_sandbox   # the vendor's own sandbox / demo / trial company was exercised
    readiness_tier: fixtures_only    # only dummy fixtures here; no hosted instance exists to exercise
    readiness_tier: none             # a real account is the intended path, and none has been exercised
    readiness_tier: reconstructed    # nothing exercised, AND the interface itself (endpoints, tables,
                                     # columns, voucher types) is reconstructed, not vendor-documented

The transports whose declaration is a Markdown table carry the same fact as a table row
(``| **Readiness tier** | `fixtures_only` — … |``).

The tier is **not** a host catalogue's maturity, and nothing at runtime reads it. It is the
evidence a maturity can be held against: a host can state one mapping from tier to maturity
and test that a declaration and its own record agree, so the document and the catalogue
cannot drift. Nor is it the evidence-derived ``readiness`` of
:mod:`erp_connector_sdk.conformance.fprod`, which is a different, later measure.

A line scan, not a YAML parse: a ``CAPABILITIES.md`` is prose with a few machine-read rows,
and a YAML parser would refuse the prose around them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: The Capability Declaration row this module reads.
READINESS_TIER_ROW = "readiness_tier"

LIVE_INSTANCE = "live_instance"
VENDOR_SANDBOX = "vendor_sandbox"
FIXTURES_ONLY = "fixtures_only"
NONE = "none"
RECONSTRUCTED = "reconstructed"

#: The closed set. A value outside it reads as no declaration at all.
READINESS_TIERS: frozenset[str] = frozenset({LIVE_INSTANCE, VENDOR_SANDBOX, FIXTURES_ONLY, NONE, RECONSTRUCTED})

# Column 0 only, like the ``inbound:`` row: an indented key belongs to some other row.
_YAML_ROW = re.compile(r"^readiness_tier\s*:\s*(?P<value>[^#\s]+)\s*(?:#\s?(?P<note>.*))?$")
_TABLE_ROW = re.compile(
    r"^\|\s*\*\*readiness tier\*\*\s*\|\s*`?(?P<value>[a-z_]+)`?(?P<note>.*?)\|\s*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ReadinessTierDeclaration:
    """One connector's declared readiness tier, and the plain words that go with it."""

    value: str
    note: str


def parse_readiness_tier(text: str) -> ReadinessTierDeclaration | None:
    """The ``readiness_tier:`` row of a ``CAPABILITIES.md`` body, or ``None``.

    ``None`` means the row is absent or its value is not one of :data:`READINESS_TIERS` —
    never a guess.
    """
    lines = text.splitlines()
    for index, line in enumerate(lines):
        match = _YAML_ROW.match(line)
        if match:
            value = match.group("value").strip().strip("\"'")
            if value not in READINESS_TIERS:
                return None
            parts = [match.group("note") or ""]
            for continuation in lines[index + 1 :]:
                stripped = continuation.strip()
                if not (continuation[:1].isspace() and stripped.startswith("#")):
                    break
                parts.append(stripped.lstrip("#").strip())
            return ReadinessTierDeclaration(value=value, note=" ".join(p.strip() for p in parts if p.strip()))

        match = _TABLE_ROW.match(line)
        if match:
            value = match.group("value").strip().lower()
            if value not in READINESS_TIERS:
                return None
            note = match.group("note").strip().lstrip("—-").strip()
            return ReadinessTierDeclaration(value=value, note=note)
    return None


__all__ = [
    "FIXTURES_ONLY",
    "LIVE_INSTANCE",
    "NONE",
    "READINESS_TIERS",
    "READINESS_TIER_ROW",
    "RECONSTRUCTED",
    "VENDOR_SANDBOX",
    "ReadinessTierDeclaration",
    "parse_readiness_tier",
]
