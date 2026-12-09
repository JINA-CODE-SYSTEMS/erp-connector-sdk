"""Connector conformance gate — the code-based, per-connector gate every connector is held to.

SCOPE / HONESTY NOTE: this is a STATIC, DECLARATION-level gate. It checks that a
connector is registered, is a concrete ``BaseERPAdapter``, and *declares* the
right capabilities / ships the right files — it does NOT instantiate the
adapter, run ``normalise()``, or verify doc-type resolution, custom-field
passthrough, or sandbox⇄live parity. The behavioural evidence is a separate
measure (:mod:`erp_connector_sdk.conformance.fprod`). So a green BASELINE means
"wired up and declared correctly", NOT "proven to work".

Two tiers of check run against **every registered ERP connector**:

* **BASELINE** — invariants every connector MUST satisfy (registered, concrete
  ``BaseERPAdapter`` subclass, declares capabilities, fetch + normalise,
  ``ERROR_WB`` declared exactly when ``write_error`` is overridden, and from 0.10.0
  each purchase-side flag exactly with its method: ``BOOKS_CURSOR``,
  ``BOOKS_TOMBSTONES``, ``RECORD_STATUS_WB``, ``BOOKS_TOTALS``, and from 0.13.0
  ``RECORD_ATTACHMENTS``). These are
  ENFORCED: a host's test of the gate fails if any connector regresses.

* **ADOPTION** — the newer requirements (the ingestion mode and the finality
  hook, a capability declaration, status write-back, supported source
  versions). These are REPORTED
  for every connector and **ratcheted to enforced per-connector** via
  :func:`graduated`: when a connector team finishes adopting a requirement they
  add its id to that connector's graduated set, and from then on the gate blocks
  any regression. New connectors start with an empty graduated set (all adoption
  items are advisory until built).

What the gate is told
---------------------
The gate checks connectors; it does not know who hosts them. Every function takes
a :class:`GateHost` first: the registry to check, and the three facts only a host
knows (which connectors it can write received bills into, which adoption checks
each connector has graduated, and where its own load-test evidence is). So a
connector author can run the gate against their own package with one call::

    registry = ConnectorRegistry()
    registry.register(MANIFEST)
    report = check_connector(GateHost(registry), MANIFEST.code)

with no web framework and no database. A fact the host does not give reads as
the cautious answer: no bill writer, nothing graduated, platform evidence
unproven.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from erp_connector_sdk.adapter import (
    BOOKS_CURSOR,
    BOOKS_NO_LOOKUP,
    BOOKS_READ,
    BOOKS_TOMBSTONES,
    BOOKS_TOTALS,
    BOOKS_WRITE,
    BRANCH_KEY,
    ERROR_WB,
    EVENT,
    FETCH,
    INBOUND_WRITE,
    MC,
    NORMALISE,
    POLL,
    RECORD_ATTACHMENTS,
    RECORD_STATUS_WB,
    STATUS_WB,
    BaseERPAdapter,
)
from erp_connector_sdk.conformance import fprod
from erp_connector_sdk.conformance.fixtures import FixtureError, FixtureLibrary
from erp_connector_sdk.records import KNOWN_KINDS, RECORD_KINDS, TOTALS_KINDS, ControlFacts
from erp_connector_sdk.registry import ConnectorRegistry
from erp_connector_sdk.versions import validate_declaration

# ── The host ─────────────────────────────────────────────────────────


def _nobody() -> Collection[str]:
    return ()


def _nothing_graduated() -> Mapping[str, frozenset[str]]:
    return {}


@dataclass(frozen=True)
class GateHost:
    """What a host tells the gate: the registry to check, and the facts only it knows.

    * *registry*: the connectors to check. The only one a connector author needs.
    * *inbound_writer_codes*: the codes the host can write a received bill into;
      an inbound-only connector passes the baseline only when its code is here.
    * *graduated*: per connector code, the adoption checks it has graduated; a
      regression on one of those fails.
    * *platform_evidence*: the host's own load-test evidence file. ``None``: the
      host-level check reads ``unproven``, never ``met``.
    * *fixtures*: the fixture library to read; by default one over *registry*,
      which finds each connector's ``tests/fixtures/`` beside its adapter.
    * *readiness_files*: where the host keeps one connector's production-readiness
      evidence; by default beside the connector's adapter.

    The facts are callables, not values, because the gate asks on every call: a
    connector registered (or graduated) later is seen. Left out, each reads as
    the cautious answer.
    """

    #: The registry whose connectors are checked.
    registry: ConnectorRegistry
    #: The connector codes the host can write a received bill into. An
    #: inbound-only connector passes the baseline only when its code is here.
    inbound_writer_codes: Callable[[], Collection[str]] = _nobody
    #: Per connector, the adoption checks it has graduated: a regression on one fails.
    graduated: Callable[[], Mapping[str, frozenset[str]]] = _nothing_graduated
    #: The host's own load-test evidence file (the throughput check). ``None`` = the host has
    #: none, and the host-level check reads ``unproven``, never ``met``.
    platform_evidence: Path | None = None
    #: The fixture library to read, if the host keeps its own; by default one is
    #: made over :attr:`registry`.
    fixtures: FixtureLibrary | None = None
    #: Where the host keeps one connector's production-readiness evidence and the adopter
    #: that wrote it (:class:`fprod.ReadinessFiles`), asked by connector code. Both are the
    #: host's: the adopter runs the connector through the host's own pipeline. ``None`` (the
    #: hook, or its answer for a code) = beside the connector's adapter, which is right while
    #: connector and host share a repository and wrong once the connector is an installed package.
    readiness_files: Callable[[str], fprod.ReadinessFiles | None] | None = None


# ── Scope ────────────────────────────────────────────────────────────
# The scope is read from the connector manifests, not typed here. A manifest's
# ``kind`` says which tier applies: ``erp`` connectors are ERP sources subject to
# the FULL standard; ``transport`` adapters (raw inbound channels, not an ERP
# source) get the baseline only. A connector is in scope the moment it
# registers, so none can register and stay ungated.
#
# Read the scope through the three functions below; each asks the registry on
# every call, so a connector registered later is seen.


def expected_erp_connectors(host: GateHost) -> tuple[str, ...]:
    """Codes of the ERP source connectors subject to the full standard."""
    return tuple(host.registry.erp_codes())


def transport_only(host: GateHost) -> frozenset[str]:
    """Codes of the transport/relay adapters (baseline only)."""
    return frozenset(host.registry.transport_codes())


def graduated(host: GateHost) -> dict[str, frozenset[str]]:
    """Per-connector adoption ratchet: the check ids each connector has graduated, as the host says."""
    return {code: frozenset(ids) for code, ids in host.graduated().items() if ids}


BASELINE = "baseline"
ADOPTION = "adoption"


@dataclass(frozen=True)
class CheckResult:
    id: str
    level: str  # BASELINE | ADOPTION
    passed: bool
    detail: str = ""


@dataclass
class ConformanceReport:
    connector_code: str
    results: list[CheckResult] = field(default_factory=list)
    #: Behavioural check → ``met`` / ``failed`` / ``unproven``. Reported, not
    #: enforced: ``unproven`` is the honest default for a connector nobody has
    #: run through a host's harness, not a failure.
    fprod: dict[str, str] = field(default_factory=lambda: dict.fromkeys(fprod.CHECKS, fprod.UNPROVEN))
    #: All four readiness checks: ``fprod`` plus the throughput and two-way feedback checks.
    readiness_checks: dict[str, str] = field(
        default_factory=lambda: dict.fromkeys(fprod.READINESS_CHECKS, fprod.UNPROVEN)
    )
    #: The adoption checks this connector has graduated, as the host said when the
    #: report was made. A graduated check that fails is a regression.
    graduated: frozenset[str] = frozenset()

    @property
    def readiness(self) -> str:
        """``ga`` / ``beta`` / ``unproven``, derived from the evidence and never stored."""
        return fprod.readiness(self.readiness_checks)

    def _level(self, level: str) -> list[CheckResult]:
        return [r for r in self.results if r.level == level]

    @property
    def baseline_failures(self) -> list[CheckResult]:
        return [r for r in self._level(BASELINE) if not r.passed]

    @property
    def baseline_ok(self) -> bool:
        return not self.baseline_failures

    @property
    def adoption_failures(self) -> list[CheckResult]:
        return [r for r in self._level(ADOPTION) if not r.passed]

    def graduated_regressions(self) -> list[CheckResult]:
        """Adoption checks this connector has graduated but is now failing."""
        return [r for r in self.adoption_failures if r.id in self.graduated]

    def as_row(self) -> dict[str, bool]:
        return {r.id: r.passed for r in self.results}


# ── Helpers ──────────────────────────────────────────────────────────
def _sub_app_dir(adapter_cls: type) -> Path:
    """Filesystem dir of the connector's package (handles slug≠dir, e.g.
    ``quickbooks`` → ``qbo/``) by reading the adapter's own module."""
    return Path(inspect.getfile(adapter_cls)).resolve().parent


def _readiness_files(host: GateHost, code: str, adapter_cls: type) -> Path | fprod.ReadinessFiles:
    """Where *code*'s readiness is read from: the host's two files, else the adapter's own directory.

    With no answer from the host this is the directory itself, a ``Path``, exactly what the
    evidence readers were handed before the hook existed: a host that replaces one of them in a
    test still receives what it always did.
    """
    if host.readiness_files is not None:
        answered = host.readiness_files(code)
        if answered is not None:
            return answered
    return _sub_app_dir(adapter_cls)


def erp_connector_codes(host: GateHost) -> list[str]:
    """Registered connector slugs that are ERP sources (not transport-only)."""
    return [c for c in host.registry.registered_types if c not in transport_only(host)]


# ── The checks ───────────────────────────────────────────────────────
def _has_bill_writer(host: GateHost, code: str) -> bool:
    """Can the host write a received bill into *code*? Asked of the host: only
    it knows which connectors it has an inbound bill writer for."""
    return code in host.inbound_writer_codes()


def check_connector(host: GateHost, code: str) -> ConformanceReport:
    """Run all conformance checks for one connector slug, against *host*'s registry."""
    report = ConformanceReport(connector_code=code, graduated=graduated(host).get(code, frozenset()))
    add = lambda i, lvl, ok, d="": report.results.append(CheckResult(i, lvl, ok, d))  # noqa: E731

    # Resolve the adapter — a hard prerequisite for everything else.
    try:
        adapter_cls = host.registry.get_adapter(code)
    except Exception as exc:  # noqa: BLE001
        add("registered", BASELINE, False, f"registry.get_adapter raised: {exc}")
        return report
    add("registered", BASELINE, True)
    if isinstance(adapter_cls, type):
        files = _readiness_files(host, code, adapter_cls)
        report.fprod = fprod.read_checks(files)
        report.readiness_checks = fprod.read_readiness_checks(files, host.platform_evidence)

    # BASELINE
    is_sub = isinstance(adapter_cls, type) and issubclass(adapter_cls, BaseERPAdapter)
    add("subclasses_base", BASELINE, is_sub, "" if is_sub else "adapter is not a BaseERPAdapter subclass")
    concrete = is_sub and not inspect.isabstract(adapter_cls)
    add(
        "concrete",
        BASELINE,
        concrete,
        ""
        if concrete
        else f"abstract methods unimplemented: {sorted(getattr(adapter_cls, '__abstractmethods__', set()))}",
    )
    ctype = getattr(adapter_cls, "connector_type", "") or ""
    add(
        "connector_type_matches",
        BASELINE,
        ctype == code,
        "" if ctype == code else f"connector_type {ctype!r} != registry slug {code!r}",
    )
    caps = tuple(getattr(adapter_cls, "capabilities", ()) or ())
    add("declares_capabilities", BASELINE, len(caps) > 0, "" if caps else "capabilities tuple is empty")
    # An inbound-only connector (Yuki) fetches nothing outbound, so it
    # declares INBOUND_WRITE in place of FETCH. The flag alone proves nothing:
    # it counts only together with a bill writer registered for this code.
    # NORMALISE is required either way.
    inbound_only = FETCH not in caps and INBOUND_WRITE in caps and _has_bill_writer(host, code)
    has_fetch_norm = NORMALISE in caps and (FETCH in caps or inbound_only)
    if has_fetch_norm:
        fetch_detail = ""
    elif NORMALISE not in caps:
        fetch_detail = f"{code}: capabilities missing NORMALISE: {caps}"
    elif INBOUND_WRITE in caps:
        fetch_detail = (
            f"{code}: declares INBOUND_WRITE without FETCH, but no inbound bill writer is registered for it "
            f"in its manifest's bill_writer_factory slot"
        )
    else:
        fetch_detail = f"{code}: capabilities missing FETCH (or INBOUND_WRITE with a registered bill writer): {caps}"
    add("declares_fetch_and_normalise", BASELINE, has_fetch_norm, fetch_detail)
    # ERROR_WB and a real write_error override travel together, and this is
    # BASELINE, not ADOPTION: a host asks supports(ERROR_WB) before it calls
    # write_error, so an override without the flag is unreachable code, and a
    # flag over the base no-op advertises an error write-back that writes
    # nothing. Connectors that write no errors declare neither.
    ewb_declared = ERROR_WB in caps
    ewb_overrides = is_sub and adapter_cls.write_error is not BaseERPAdapter.write_error
    ewb_consistent = ewb_declared == ewb_overrides
    add(
        "error_writeback",
        BASELINE,
        ewb_consistent,
        ""
        if ewb_consistent
        else f"{code}: ERROR_WB declared={ewb_declared} but write_error overridden={ewb_overrides} — "
        f"declare the flag exactly when write_error is overridden",
    )

    # The purchase side (0.10.0). BASELINE, as ERROR_WB is: a host asks the flag
    # before it calls, so a flag over the base method promises what is not there and
    # a method without its flag is never reached.
    if is_sub and _is_remote(adapter_cls):
        # A remote adapter's methods are the wire protocol's, and its flags are what the far
        # side's connector declares when asked (describe_connector), never the class's own:
        # the far side's connector is held to these checks where it runs.
        for check in ("books_cursor", "record_status_writeback", "books_totals", "record_attachments"):
            add(check, BASELINE, True, "a remote adapter: the far side's connector declares these")
        add("books_tombstones", ADOPTION, True, "a remote adapter: the far side's connector declares these")
    elif is_sub:
        add("books_cursor", BASELINE, *_cursor_declared(adapter_cls, caps))
        # 0.9.0's check, at its own level: a remote adapter is answered above.
        add("books_tombstones", ADOPTION, *_tombstones_declared(adapter_cls, caps))
        add(
            "record_status_writeback",
            BASELINE,
            *_flag_method_kinds(
                adapter_cls, caps, RECORD_STATUS_WB, "write_record_status", "record_status_kinds", RECORD_KINDS
            ),
        )
        add(
            "books_totals",
            BASELINE,
            *_flag_method_kinds(adapter_cls, caps, BOOKS_TOTALS, "read_totals", "books_totals_kinds", TOTALS_KINDS),
        )
        add("record_attachments", BASELINE, *_attachments_declared(adapter_cls, caps))

    # ADOPTION (advisory unless graduated)
    cap_md = (_sub_app_dir(adapter_cls) / "CAPABILITIES.md").exists()
    add("capabilities_md", ADOPTION, cap_md, "" if cap_md else "no CAPABILITIES.md in the connector's package")
    # Require an OWN is_dispatchable, compared against the base — so that adding
    # a BaseERPAdapter default later can't silently green every connector at once
    # (and can't hide a connector that deleted its override after graduating).
    # NOTE: still only checks PRESENCE, not that it returns False for drafts —
    # that is behavioural, and this gate is static.
    base_fin = getattr(BaseERPAdapter, "is_dispatchable", None)
    own_fin = getattr(adapter_cls, "is_dispatchable", None)
    has_finality = callable(own_fin) and own_fin is not base_fin
    add(
        "finality_hook",
        ADOPTION,
        has_finality,
        "" if has_finality else "no own is_dispatchable() finality gate",
    )
    ingestion = POLL in caps or EVENT in caps
    add(
        "ingestion_declared",
        ADOPTION,
        ingestion,
        "" if ingestion else "declares neither POLL nor EVENT in capabilities",
    )
    # Declared AND actually overrides the base no-op — a STATUS_WB flag sitting
    # over the inherited no-op write_status would write nothing back.
    writeback = STATUS_WB in caps and adapter_cls.write_status is not BaseERPAdapter.write_status
    add(
        "status_writeback",
        ADOPTION,
        writeback,
        "" if writeback else "STATUS_WB not declared OR write_status not overridden",
    )
    # Multi-company: the MC flag and a real resolve_company_context override
    # must travel together — a flag over the base no-op resolves every invoice
    # to the parent's tax number; an override without
    # the flag is never consulted as multi-company. Connectors that are NOT
    # multi-company declare neither and pass (the requirement is optional, but
    # consistency is enforced once adopted).
    mc_declared = MC in caps
    mc_overrides = adapter_cls.resolve_company_context is not BaseERPAdapter.resolve_company_context
    mc_consistent = mc_declared == mc_overrides
    add(
        "mc_company_context",
        ADOPTION,
        mc_consistent,
        ""
        if mc_consistent
        else f"MC declared but resolve_company_context not overridden (or vice-versa): "
        f"declared={mc_declared} overrides={mc_overrides}",
    )
    # The BRANCH_KEY flag and a real resolve_branch_key override
    # travel together, for the same reason MC and resolve_company_context do:
    # a flag over the base no-op would claim a key the connector never reads.
    bk_declared = BRANCH_KEY in caps
    bk_overrides = adapter_cls.resolve_branch_key is not BaseERPAdapter.resolve_branch_key
    bk_consistent = bk_declared == bk_overrides
    add(
        "branch_key",
        ADOPTION,
        bk_consistent,
        ""
        if bk_consistent
        else f"BRANCH_KEY declared but resolve_branch_key not overridden (or vice-versa): "
        f"declared={bk_declared} overrides={bk_overrides}",
    )
    # Whole books. For each direction the flag, a real override of the
    # method and a non-empty set of known kinds travel together, for the reason
    # MC and BRANCH_KEY do: a flag over the base method claims books the connector
    # never reads (or refuses every write), and an override without the flag is
    # never asked. A connector that handles only sales invoices declares none of
    # it and passes.
    add("books_read", ADOPTION, *_books_consistent(adapter_cls, caps, BOOKS_READ, "read_records", "books_read_kinds"))
    write_ok, write_detail = _books_consistent(adapter_cls, caps, BOOKS_WRITE, "write_record", "books_write_kinds")
    if write_ok and BOOKS_NO_LOOKUP in caps and BOOKS_WRITE not in caps:
        write_ok, write_detail = (
            False,
            "BOOKS_NO_LOOKUP declared without BOOKS_WRITE: there is no write to de-duplicate",
        )
    add("books_write", ADOPTION, write_ok, write_detail)
    # A connector that reads books types what it reads: the same rule, with typed_record.
    add("books_typed", ADOPTION, *_books_consistent(adapter_cls, caps, BOOKS_READ, "typed_record", "books_read_kinds"))
    add("books_control_facts", ADOPTION, *_control_facts_declared(adapter_cls, caps))
    # Supported source versions. Declaration-level only, like everything else
    # here: it checks the connector SAYS which versions it works against, in a
    # shape a test can parametrise over — not that it does. Fixture coverage per
    # declared version is the next check, `fixtures_per_version`.
    #
    # There is deliberately no VERSIONLESS escape hatch. An evergreen SaaS with
    # no pinnable release still declares ONE entry with kind="api_version"
    # (Zoho, QBO, Oracle, NetSuite all do) — otherwise the fixture layout has a
    # hole exactly where the connectors with the least version discipline are,
    # and the fixture library's `<version_id>/` directory has nothing to key on.
    version_problems = validate_declaration(code, tuple(getattr(adapter_cls, "supported_versions", ()) or ()))
    add(
        "versions_declared",
        ADOPTION,
        not version_problems,
        "; ".join(version_problems),
    )
    # Fixture coverage per declared version. Declaring a version costs nothing
    # otherwise: `supported_versions` is read by a host's catalogue and by
    # nothing that checks a fixture exists behind it, so a connector could grow
    # its published list while its coverage does not move.
    #
    # Filesystem-only, deliberately: `check_connector` runs from a command line
    # and a test with no database, so this must not touch a database or the
    # network. It reads the manifest through the fixture library's loader —
    # never a literal fixture path.
    add("fixtures_per_version", ADOPTION, *_fixture_coverage(host, code))

    return report


def _books_consistent(
    adapter_cls: type, caps: tuple[str, ...], flag: str, method: str, kinds_attr: str
) -> tuple[bool, str]:
    """Do *flag*, an override of *method* and a non-empty, known set of kinds travel together?

    A read may name a kind beside the books (``KNOWN_KINDS``); a write only a kind of the books
    (``RECORD_KINDS``): a document posts nothing, so there is nothing of it to write.
    """
    known = RECORD_KINDS if flag == BOOKS_WRITE else KNOWN_KINDS
    declared = flag in caps
    overrides = getattr(adapter_cls, method, None) is not getattr(BaseERPAdapter, method)
    raw_kinds = getattr(adapter_cls, kinds_attr, None) or ()
    kinds = set(raw_kinds) if isinstance(raw_kinds, set | frozenset | tuple | list) else {"<not a set>"}
    unknown = sorted(str(k) for k in kinds if k not in known)
    problems = []
    if declared != overrides:
        problems.append(f"{flag} declared={declared} but {method} overridden={overrides}")
    if declared != bool(kinds):
        problems.append(f"{flag} declared={declared} but {kinds_attr}={sorted(str(k) for k in kinds)}")
    if unknown:
        problems.append(f"{kinds_attr} names unknown kinds {unknown}; known: {list(known)}")
    return (not problems), "; ".join(problems)


def _is_remote(adapter_cls: type) -> bool:
    from erp_connector_sdk.remote import RemoteAdapter

    return issubclass(adapter_cls, RemoteAdapter)


def _cursor_declared(adapter_cls: type, caps: tuple[str, ...]) -> tuple[bool, str]:
    """``BOOKS_CURSOR`` exactly when the connector's own ``read_records`` takes ``cursor``, and only with ``BOOKS_READ``."""
    from erp_connector_sdk.adapter import _takes_cursor

    declared = BOOKS_CURSOR in caps
    own = adapter_cls.read_records is not BaseERPAdapter.read_records  # type: ignore[attr-defined]
    takes = own and _takes_cursor(adapter_cls.read_records)  # type: ignore[attr-defined]
    problems = []
    if declared != takes:
        problems.append(f"BOOKS_CURSOR declared={declared} but its own read_records takes cursor={takes}")
    if declared and BOOKS_READ not in caps:
        problems.append("BOOKS_CURSOR declared without BOOKS_READ: there is no read to start from a cursor")
    return (not problems), "; ".join(problems)


def _tombstones_declared(adapter_cls: type, caps: tuple[str, ...]) -> tuple[bool, str]:
    """Do ``BOOKS_TOMBSTONES`` and an override of ``tombstone_for`` travel together, and only with ``BOOKS_READ``?"""
    declared = BOOKS_TOMBSTONES in caps
    overrides = getattr(adapter_cls, "tombstone_for", None) is not BaseERPAdapter.tombstone_for
    if declared != overrides:
        return False, f"BOOKS_TOMBSTONES declared={declared} but tombstone_for overridden={overrides}"
    if declared and BOOKS_READ not in caps:
        return False, "BOOKS_TOMBSTONES declared without BOOKS_READ: there is no read to answer tombstones for"
    return True, ""


def _flag_method_kinds(
    adapter_cls: type, caps: tuple[str, ...], flag: str, method: str, kinds_attr: str, known: tuple[str, ...]
) -> tuple[bool, str]:
    """Do *flag*, an override of *method* and a non-empty set of *known* kinds travel together?"""
    declared = flag in caps
    overrides = getattr(adapter_cls, method, None) is not getattr(BaseERPAdapter, method)
    raw_kinds = getattr(adapter_cls, kinds_attr, None) or ()
    kinds = set(raw_kinds) if isinstance(raw_kinds, set | frozenset | tuple | list) else {"<not a set>"}
    unknown = sorted(str(k) for k in kinds if k not in known)
    problems = []
    if declared != overrides:
        problems.append(f"{flag} declared={declared} but {method} overridden={overrides}")
    if declared != bool(kinds):
        problems.append(f"{flag} declared={declared} but {kinds_attr}={sorted(str(k) for k in kinds)}")
    if unknown:
        problems.append(f"{kinds_attr} names unknown kinds {unknown}; known: {list(known)}")
    return (not problems), "; ".join(problems)


def _attachments_declared(adapter_cls: type, caps: tuple[str, ...]) -> tuple[bool, str]:
    """``RECORD_ATTACHMENTS``, both of its methods and ``attachment_kinds`` (0.13.0): all or none."""
    ok, detail = _flag_method_kinds(
        adapter_cls, caps, RECORD_ATTACHMENTS, "list_attachments", "attachment_kinds", KNOWN_KINDS
    )
    declared = RECORD_ATTACHMENTS in caps
    reads = getattr(adapter_cls, "read_attachment", None) is not BaseERPAdapter.read_attachment
    if declared != reads:
        more = f"RECORD_ATTACHMENTS declared={declared} but read_attachment overridden={reads}"
        return False, f"{detail}; {more}" if detail else more
    return ok, detail


def _control_facts_declared(adapter_cls: type, caps: tuple[str, ...]) -> tuple[bool, str]:
    """Does a books connector, and only one, state its control facts? ``ControlFacts()`` states none, and passes."""
    books = BOOKS_READ in caps or BOOKS_WRITE in caps
    facts = getattr(adapter_cls, "books_control_facts", None)
    if facts is not None and not isinstance(facts, ControlFacts):
        return False, f"books_control_facts is a {type(facts).__name__}, not a ControlFacts"
    states = facts is not None
    if books != states:
        return False, f"BOOKS_READ or BOOKS_WRITE declared={books} but books_control_facts set={states}"
    return True, ""


def _fixture_coverage(host: GateHost, code: str) -> tuple[bool, str]:
    """Does every declared version have fixtures for all three flows?

    "All three" is the load-bearing part. The claim names extraction,
    normalisation and error paths; a version with one ``fetch`` file satisfies
    "has fixtures" while covering a third of what was promised, so aggregate
    presence is not the question — per-version, per-flow coverage is.
    """
    library = host.fixtures or FixtureLibrary(host.registry)
    declared = library.source_versions(code)
    if not declared:
        return False, "declares no versions to cover (see versions_declared)"

    try:
        manifest = library.load_manifest(code)
    except FixtureError as exc:
        return False, str(exc)

    gaps = [
        f"{version_id}: missing {missing}" for version_id in declared if (missing := manifest.missing_flows(version_id))
    ]
    return (not gaps), "; ".join(gaps)


# ── Reporting ────────────────────────────────────────────────────────
ALL_CHECK_IDS: tuple[str, ...] = (
    "registered",
    "subclasses_base",
    "concrete",
    "connector_type_matches",
    "declares_capabilities",
    "declares_fetch_and_normalise",
    "error_writeback",
    "books_cursor",
    "books_tombstones",
    "record_status_writeback",
    "books_totals",
    "record_attachments",
    "capabilities_md",
    "finality_hook",
    "ingestion_declared",
    "status_writeback",
    "mc_company_context",
    "branch_key",
    "books_read",
    "books_write",
    "books_typed",
    "books_control_facts",
    "versions_declared",
    "fixtures_per_version",
)


def conformance_matrix(host: GateHost, codes: list[str] | None = None) -> list[ConformanceReport]:
    return [check_connector(host, c) for c in (codes or erp_connector_codes(host))]


def format_matrix_markdown(reports: list[ConformanceReport]) -> str:
    head = "| connector | " + " | ".join(ALL_CHECK_IDS) + " |"
    sep = "|" + "---|" * (len(ALL_CHECK_IDS) + 1)
    rows = [head, sep]
    for rep in reports:
        row = rep.as_row()
        cells = " | ".join("✅" if row.get(c) else "❌" for c in ALL_CHECK_IDS)
        rows.append(f"| {rep.connector_code} | {cells} |")
    return "\n".join(rows)


def format_fprod_markdown(reports: list[ConformanceReport]) -> str:
    """The behavioural checks, one row per connector, then its readiness."""
    checks = list(fprod.CHECKS)
    rows = ["| connector | " + " | ".join(checks) + " | readiness |", "|" + "---|" * (len(checks) + 2)]
    for rep in reports:
        cells = " | ".join(rep.fprod.get(c, fprod.UNPROVEN) for c in checks)
        rows.append(f"| {rep.connector_code} | {cells} | {rep.readiness} |")
    return "\n".join(rows)


def readiness_for(host: GateHost, code: str) -> str:
    """One connector's readiness from its evidence. Filesystem only, like the gate."""
    return fprod.readiness(readiness_checks_for(host, code))


def readiness_checks_for(host: GateHost, code: str) -> dict[str, str]:
    """One connector's four readiness checks; all ``unproven`` when it is not registered."""
    try:
        adapter_cls = host.registry.get_adapter(code)
    except Exception:  # noqa: BLE001 — an unknown code proves nothing
        return dict.fromkeys(fprod.READINESS_CHECKS, fprod.UNPROVEN)
    if not isinstance(adapter_cls, type):
        return dict.fromkeys(fprod.READINESS_CHECKS, fprod.UNPROVEN)
    return fprod.read_readiness_checks(_readiness_files(host, code, adapter_cls), host.platform_evidence)


def format_fprod_section(reports: list[ConformanceReport]) -> list[str]:
    met = sum(1 for rep in reports if all(v == fprod.MET for v in rep.fprod.values()))
    return [
        "## Production readiness",
        "",
        "Behavioural evidence, unlike the static checks above: each connector's own fixtures run",
        "through the host's real pipeline, poller and delivery task, in an adopter test the host",
        "keeps for that connector.",
        "",
        f"**{met} of {len(reports)} connectors meet every behavioural check recorded here.**",
        "",
        format_fprod_markdown(reports),
        "",
        "| check | what it proves |",
        "|---|---|",
        *(
            f"| {check} | " + "; ".join(fprod.SCENARIOS[p] for p in parts) + " |"
            for check, parts in fprod.CHECKS.items()
        ),
        "",
        "`met` means the adopter's run recorded a pass. `unproven` means there is no adopter or no",
        "recorded result, and is never read as `met`. `failed` means a recorded run failed.",
        "",
        "**readiness** is derived from four checks and is never set by hand: `ga` when all four",
        "are `met`, `beta` when some are, `unproven` when none are. The throughput check is the",
        "host's own load-test run, recorded in an evidence file the host names; the two-way feedback",
        "check is recorded in the connector's own evidence once it can run against a live ERP. Until",
        "each is recorded it reads `unproven`. Readiness is separate from any maturity a host's",
        "catalogue keeps.",
        "",
    ]


#: What each check id means, for the legend. Keys must cover ALL_CHECK_IDS —
#: the tests assert that, so a new check cannot ship undocumented.
CHECK_DESCRIPTIONS: dict[str, str] = {
    "registered": "Is registered in the host's connector registry",
    "subclasses_base": "Adapter subclasses `BaseERPAdapter`",
    "concrete": "Adapter is concrete (no abstract methods left over)",
    "connector_type_matches": "`adapter.connector_type` matches its registry key",
    "declares_capabilities": "Declares a non-empty `capabilities` tuple",
    "declares_fetch_and_normalise": (
        "Declares `NORMALISE` and `FETCH` — or, for an inbound-only connector, `INBOUND_WRITE` "
        "with a registered inbound bill writer"
    ),
    "error_writeback": "Declares `ERROR_WB` exactly when it overrides `write_error` — neither or both",
    "books_cursor": (
        "Declares `BOOKS_CURSOR` exactly when its own `read_records` takes `cursor`, and only with `BOOKS_READ`"
    ),
    "record_status_writeback": (
        "Declares `RECORD_STATUS_WB`, overrides `write_record_status` and names `record_status_kinds` — "
        "all three or none"
    ),
    "books_totals": (
        "Declares `BOOKS_TOTALS`, overrides `read_totals` and names `books_totals_kinds` — all three or none"
    ),
    "record_attachments": (
        "Declares `RECORD_ATTACHMENTS`, overrides `list_attachments` and `read_attachment` and names "
        "`attachment_kinds` — all or none"
    ),
    "capabilities_md": "Ships a `CAPABILITIES.md` declaration",
    "finality_hook": "Overrides `is_dispatchable` — never dispatches a non-final document",
    "ingestion_declared": "Declares its ingestion mode: `POLL`, `EVENT`, or both",
    "status_writeback": "Declares `STATUS_WB` *and* overrides `write_status`",
    "mc_company_context": "Honours multi-company context (`MC`) where the ERP has one",
    "branch_key": "Declares `BRANCH_KEY` exactly when it overrides `resolve_branch_key` — neither or both",
    "books_read": (
        "Declares `BOOKS_READ`, overrides `read_records` and names the record kinds it reads — all three or none"
    ),
    "books_write": (
        "Declares `BOOKS_WRITE`, overrides `write_record` and names the record kinds it writes — all three or none"
    ),
    "books_typed": (
        "Declares `BOOKS_READ`, overrides `typed_record` and names the record kinds it reads — all three or none"
    ),
    "books_control_facts": (
        "Sets `books_control_facts` to a `ControlFacts` exactly when it declares `BOOKS_READ` or `BOOKS_WRITE`"
    ),
    "books_tombstones": (
        "Declares `BOOKS_TOMBSTONES` exactly when it overrides `tombstone_for`, and only with `BOOKS_READ`"
    ),
    "versions_declared": "Declares `supported_versions`",
    "fixtures_per_version": "Ships a normaliser fixture per declared source version",
}
