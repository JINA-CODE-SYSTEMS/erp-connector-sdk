"""Machine-readable supported-source-version declarations (#2516 — Item 54 / Q22).

    "…tested against every supported source version"

    — JCS partner response to Dariba Technologies LLC, Item 54 (Q22)

Before this, "which versions do we support?" had **five** answers scattered
across the codebase, and the one a customer actually saw was the worst of them:
``versions_for()`` fell back to the catalogue row's ``version`` whenever a connector
had no ``CONNECTOR_VERSIONS`` entry, so **Tally was reported to customers as
"v2.3"** — an internal seed sequence number, not a Tally release. Three
Capability Declarations already warned about exactly this leak.

A version is now declared once, on the adapter, as data:

    class TallyAdapter(BaseERPAdapter):
        supported_versions = (
            SourceVersion("tallyprime_4_1", "TallyPrime 4.1", "erp_release"),
            SourceVersion("tallyprime_5_0", "TallyPrime 5.0", "erp_release"),
        )

``id`` is load-bearing, not decoration. It is:

* the **fixture directory name** the versioned fixture library keys on (#2517);
* the **parametrise value** the CI coverage gate iterates (#2518);
* the token a ``CAPABILITIES.md`` declaration is matched against by **set
  equality** (#2516) — not substring matching. Prose matching is how five
  sources drifted apart in the first place.

Hence the slug constraint: a label like ``"TallyPrime 4.1"`` cannot be a
directory name, and a directory name is a poor thing to show a partner.

**A set is not enough — a floor matters too.** "We support 17.0 and 18.0" and
"we support 17.0 and later" are different commitments, and the second cannot be
expressed by enumeration. ``is_floor`` says the entry is open-ended: everything
at or above it is in scope.

**Two axes, one entry** (#2516's QBD decision, Option C). QuickBooks Desktop is
the case where the version a partner reads and the version the code varies on
are different things: a reader wants "QuickBooks Enterprise 2024", while what
actually changes the bytes is the qbXML schema. Declaring only the wire schema
reads as nonsense to a partner; declaring only the product year hides the axis
fixtures deduplicate on. So ``label`` carries the product and the optional
``wire_schema`` carries the protocol underneath it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: Fixture-directory-safe. Enforced, because #2517 turns this into a path and
#: #2518 turns it into a test id.
_ID_RE = re.compile(r"^[a-z0-9_]+$")

#: What kind of thing the version identifies. An evergreen SaaS has no release
#: to pin, so it declares its *API* version — which keeps the fixture layout
#: uniform across connectors that version very differently.
VERSION_KINDS = frozenset({"erp_release", "api_version", "wire_schema"})

#: ``supported`` — tested, declared to partners.
#: ``best_effort`` — expected to work, not covered by the fixture gate.
#: ``eol`` — no longer supported; kept so a customer on it gets a real answer.
VERSION_STATUSES = frozenset({"supported", "best_effort", "eol"})


@dataclass(frozen=True)
class SourceVersion:
    """One version of a source system a connector is declared to work against."""

    #: Slug. Fixture directory name and CI parametrise id. ``^[a-z0-9_]+$``.
    id: str
    #: What a partner reads, e.g. ``"TallyPrime 4.1"``.
    label: str
    #: One of :data:`VERSION_KINDS`.
    kind: str = "erp_release"
    #: One of :data:`VERSION_STATUSES`.
    status: str = "supported"
    #: True when this entry means "and later" rather than "exactly this".
    #: A set of versions cannot express a floor, and the two are different
    #: commitments.
    is_floor: bool = False
    #: The protocol version this entry speaks, when that differs from the
    #: product a partner names — QuickBooks Desktop 2024 *is* a product year,
    #: and what varies underneath it is qbXML. Fixtures deduplicate on this,
    #: so two product years speaking the same schema need one recording, not
    #: two. ``None`` when the product and the wire are the same axis.
    wire_schema: str | None = None

    def __post_init__(self) -> None:
        if not _ID_RE.match(self.id or ""):
            raise ValueError(
                f"SourceVersion id {self.id!r} must match {_ID_RE.pattern} — it becomes a "
                "fixture directory name (#2517) and a CI test id (#2518)."
            )
        if not (self.label or "").strip():
            raise ValueError(f"SourceVersion {self.id!r} needs a partner-facing label.")
        if self.kind not in VERSION_KINDS:
            raise ValueError(f"SourceVersion {self.id!r} kind {self.kind!r} not in {sorted(VERSION_KINDS)}")
        if self.status not in VERSION_STATUSES:
            raise ValueError(f"SourceVersion {self.id!r} status {self.status!r} not in {sorted(VERSION_STATUSES)}")


def labels(versions: tuple[SourceVersion, ...], *, include_eol: bool = False) -> list[str]:
    """Partner-facing labels, in declared order.

    EOL versions are excluded by default: the customer-facing list answers
    "what can I use", not "what has ever existed".
    """
    return [v.label for v in versions if include_eol or v.status != "eol"]


def ids(versions: tuple[SourceVersion, ...]) -> list[str]:
    """Slugs, for fixture lookup and CI parametrisation."""
    return [v.id for v in versions]


def validate_declaration(connector_type: str, versions: tuple[SourceVersion, ...]) -> list[str]:
    """Problems with a connector's declaration. Empty means it is well-formed."""
    problems: list[str] = []
    if not versions:
        problems.append(f"{connector_type}: declares no supported_versions")
        return problems

    seen: set[str] = set()
    for version in versions:
        if version.id in seen:
            problems.append(f"{connector_type}: duplicate SourceVersion id {version.id!r}")
        seen.add(version.id)

    if all(v.status == "eol" for v in versions):
        problems.append(
            f"{connector_type}: every declared version is eol — the connector supports nothing. "
            "(`best_effort` is a legitimate whole-connector state and is NOT a problem here: it "
            "means shipped and expected to work but not yet covered by the fixture gate, which is "
            "the honest state of any connector awaiting its #2518 backfill. Only a declaration "
            "made entirely of dead versions is broken.)"
        )
    return problems


# ── Comparing a DETECTED version against the declaration (#2511) ────
#
# A template keyed on "(source system, source system version, jurisdiction)"
# cannot be selected without a detected version, and comparing one is harder
# than it looks. **Naive membership regresses both connectors that already
# detect** — Odoo reports ``"18.0+e"`` or ``"saas~17.2"``, ERPNext the composite
# ``"frappe 15.45.1 / erpnext 15.34.2"``, and neither is ever a literal member of
# a tuple of release strings. A membership check would make every authenticate
# log a spurious "unsupported version" warning on day one.
#
# So the default is leading-numeric-token based, and connectors whose versioning
# is genuinely different (Odoo's major set, ERPNext's floor) override it.

_LEADING_NUMBER = re.compile(r"(\d+(?:\.\d+)*)")
_VERSIONISH_SEGMENT = re.compile(r"^v?\d+$")


def version_token(version: SourceVersion) -> str | None:
    """Comparable numeric token for *version*, or ``None`` when it has none.

    Derived from the **id**, not the label: the comparison is against a raw
    string an ERP's own version probe reported, so ``odoo_17_0`` must yield
    ``"17.0"`` and never ``"Odoo 17.0"``. Leading name segments are dropped and
    the contiguous run of numeric segments is joined with dots —
    ``sap_b1_9_3`` → ``"9.3"``, ``zoho_books_v3`` → ``"v3"``,
    ``qbo_v3_minor70`` → ``"v3"`` (the run stops at ``minor70``).

    ``None`` for a declaration with no version-shaped token at all
    (``fusion_rest_latest``, ``wave_graphql_public``): a rolling ``latest`` has
    nothing an ERP probe could meaningfully differ from.
    """
    segments = version.id.split("_")
    first = next((i for i, seg in enumerate(segments) if _VERSIONISH_SEGMENT.match(seg)), None)
    if first is None:
        return None

    run: list[str] = []
    for segment in segments[first:]:
        if not _VERSIONISH_SEGMENT.match(segment):
            break
        run.append(segment)
    return ".".join(run)


def matches_declared(detected: str, versions: tuple[SourceVersion, ...]) -> bool:
    """Is *detected* plausibly one of the declared versions?

    **An undeclared connector always matches.** Empty ``versions`` means "not
    declared", and warning about a version nobody declared would be noise the
    operator cannot act on.

    Likewise a declaration carrying no numeric token (a rolling ``latest``)
    matches anything: there is no pin to be outside of.

    Otherwise the detected string's leading numeric run is compared against each
    declared token by prefix, in both directions — ``"18.0+e"`` matches
    ``odoo_18_0``, and a declared floor like ``erpnext_v15`` matches a detected
    ``"15.45.1"``. Prefix rather than equality because an ERP reports a patch
    level and a declaration names a series; requiring equality would reject
    every real-world tenant.

    Deliberately permissive: this feeds a warning, never a block (#416's
    warn-don't-block stance is unchanged). A false "supported" is a missed
    warning; a false "unsupported" is a warning on every authenticate, which
    teaches operators to ignore it.
    """
    if not versions:
        return True

    tokens = [token for token in (version_token(v) for v in versions) if token]
    if not tokens:
        return True

    match = _LEADING_NUMBER.search(detected or "")
    if match is None:
        # Nothing numeric to compare — e.g. a purely nominal build string.
        return True
    found = match.group(1)

    return any(found.startswith(token.lstrip("v")) or token.lstrip("v").startswith(found) for token in tokens)


# ── CAPABILITIES.md ⇄ adapter sync (#2516 scope item 4) ─────────────
#
# The declaration lives in two places by design: the adapter (what code reads)
# and the Capability Declaration (what a reviewer reads, and what the standard
# makes PR-blocking). Two places drift, which is how this ticket's five sources
# came to disagree — so they are compared by SET EQUALITY on the ids, not by
# substring matching on the prose. Prose matching is what let the drift hide.
#
# Deliberately a token scan, not a YAML parse: `PyYAML` is not a declared
# dependency of this package (it is present only transitively), and
# `connectors/base/` is on the production import path. Modelled on
# `_parse_capabilities_md_regions` in connectors/viewsets/wizard.py.

#: The Capability Declaration row this module reads.
CAPABILITIES_ROW = "supported_versions"

_ROW_RE = re.compile(r"^\s*" + CAPABILITIES_ROW + r"\s*:\s*(.*)$")


def parse_capabilities_versions(text: str) -> frozenset[str] | None:
    """Version ids declared by a ``CAPABILITIES.md`` body.

    Returns ``None`` when the file carries **no machine-readable list** — either
    the row is absent entirely, or it is still the free-text prose this ticket
    replaces. The caller decides whether that is a failure; it is not one for a
    connector that has not adopted yet, and it *is* one for a connector that has
    graduated ``versions_declared``.

    An empty list (``[]``) is a real answer and returns an empty set — that is
    how a transport relay declares "N/A" without leaving the mandatory row
    blank, which the standard forbids.
    """
    lines = text.splitlines()
    for index, line in enumerate(lines):
        match = _ROW_RE.match(line)
        if not match:
            continue

        value = _strip_comment(match.group(1))
        if not value.startswith("["):
            # Prose form (`supported_versions: "Odoo 17.0, 18.0"`) — carries no
            # ids to compare. Not an error here; the sync gate reports it.
            return None

        # The list may wrap; keep consuming until it closes. Bounded by the
        # file, so a malformed unterminated list degrades to `None`.
        for continuation in lines[index + 1 :]:
            if "]" in value:
                break
            value += " " + _strip_comment(continuation)
        if "]" not in value:
            return None

        inner = value[1 : value.index("]")]
        return frozenset(token.strip() for token in inner.split(",") if token.strip())

    return None


def _strip_comment(line: str) -> str:
    """Drop a trailing ``#`` comment. Safe because ids are bare slugs."""
    return line.split("#", 1)[0].strip()


__all__ = [
    "CAPABILITIES_ROW",
    "VERSION_KINDS",
    "VERSION_STATUSES",
    "SourceVersion",
    "ids",
    "labels",
    "matches_declared",
    "parse_capabilities_versions",
    "validate_declaration",
    "version_token",
]
