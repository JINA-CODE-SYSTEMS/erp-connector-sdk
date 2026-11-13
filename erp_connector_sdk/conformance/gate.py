"""Connector conformance gate — the code-based, per-connector gate against the
Connector Development Standard (``docs/connectors/CONNECTOR_DEVELOPMENT_STANDARD.md``).

SCOPE / HONESTY NOTE: this is a STATIC, DECLARATION-level gate. It checks that a
connector is registered, is a concrete ``BaseERPAdapter``, and *declares* the
right capabilities / ships the right files — it does NOT yet instantiate the
adapter, run ``normalise()``, or verify doc-type resolution, custom-field
passthrough, or sandbox⇄live parity. Those behavioural checks are tracked by
#250. So a green BASELINE means "wired up and declared correctly", NOT "proven
to work". Don't read a passing gate as full standard-compliance.

Two tiers of check run against **every registered ERP connector**:

* **BASELINE** — invariants every connector MUST satisfy (registered, concrete
  ``BaseERPAdapter`` subclass, declares capabilities, fetch + normalise,
  ``ERROR_WB`` declared exactly when ``write_error`` is overridden — #3085). These
  are ENFORCED: the pytest gate (``tests/test_conformance.py``) fails CI if any
  connector regresses, and ``manage.py connector_gate`` exits non-zero.

* **ADOPTION** — the newer framework requirements (#403 ingestion contract /
  finality, #401 Capability Declaration, #270 write-back, #2516 supported source
  versions). These are REPORTED
  for every connector and **ratcheted to enforced per-connector** via
  :func:`graduated`: when a connector team finishes adopting a requirement they
  add its id to that connector's graduated set, and from then on the gate blocks
  any regression. New connectors start with an empty graduated set (all adoption
  items are advisory until built).

What the gate is told (#3966)
-----------------------------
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

This module was ``connectors/base/conformance.py``, which is now this platform's
binding of the gate: the same function names, bound to its own registry.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from erp_connector_sdk.adapter import (
    BOOKS_NO_LOOKUP,
    BOOKS_READ,
    BOOKS_WRITE,
    BRANCH_KEY,
    ERROR_WB,
    EVENT,
    FETCH,
    INBOUND_WRITE,
    MC,
    NORMALISE,
    POLL,
    STATUS_WB,
    BaseERPAdapter,
)
from erp_connector_sdk.conformance import fprod
from erp_connector_sdk.conformance.fixtures import FixtureError, FixtureLibrary
from erp_connector_sdk.records import RECORD_KINDS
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

    The three facts are callables, not values, because the gate asks on every
    call: a connector registered (or graduated) later is seen.
    """

    #: The registry whose connectors are checked.
    registry: ConnectorRegistry
    #: The connector codes the host can write a received bill into (#2646). An
    #: inbound-only connector passes the baseline only when its code is here.
    inbound_writer_codes: Callable[[], Collection[str]] = _nobody
    #: Per connector, the adoption checks it has graduated: a regression on one fails.
    graduated: Callable[[], Mapping[str, frozenset[str]]] = _nothing_graduated
    #: The host's own load-test evidence file (F-PROD-02). ``None`` = the host has
    #: none, and the platform-level check reads ``unproven``, never ``met``.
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
# #2671 — the scope is read from the connector manifests, not typed here. A
# manifest's ``kind`` says which tier applies: ``erp`` connectors are ERP sources
# subject to the FULL standard; ``transport`` adapters (raw inbound channels, not
# an ERP source) get the baseline only. A connector is in scope the moment it
# registers — it can no longer self-register and stay ungated (#2204).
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
    #: F-PROD column → ``met`` / ``failed`` / ``unproven`` (#3122). Reported, not
    #: enforced: no connector has adopted the harness yet, and ``unproven`` is the
    #: honest default rather than a failure.
    fprod: dict[str, str] = field(default_factory=lambda: dict.fromkeys(fprod.CHECKS, fprod.UNPROVEN))
    #: All four readiness checks (#3127): ``fprod`` plus F-PROD-02 and F-PROD-04.
    readiness_checks: dict[str, str] = field(
        default_factory=lambda: dict.fromkeys(fprod.READINESS_CHECKS, fprod.UNPROVEN)
    )
    #: The adoption checks this connector has graduated, as the host said when the
    #: report was made (#3966). A graduated check that fails is a regression.
    graduated: frozenset[str] = frozenset()

    @property
    def readiness(self) -> str:
        """``ga`` / ``beta`` / ``unproven``, derived from the evidence and never stored (#3127)."""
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
    """Filesystem dir of the connector sub-app (handles slug≠dir, e.g.
    ``quickbooks`` → ``connectors/qbo``) by reading the adapter's own module."""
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
    """#2646 — can the host write a received bill into *code*? Asked of the host: only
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
    # #2646 — an inbound-only connector (Yuki) fetches nothing outbound, so it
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
    # #3085 — ERROR_WB and a real write_error override travel together, and this
    # is BASELINE, not ADOPTION: every caller (handoff.tasks.write_error_to_erp,
    # connectors.base.writer) asks supports(ERROR_WB) first, so an override
    # without the flag is unreachable code (four connectors shipped exactly
    # that), and a flag over the base no-op advertises an error write-back that
    # writes nothing. Connectors that write no errors declare neither.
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
        f"declare the flag exactly when write_error is overridden (#3085)",
    )

    # ADOPTION (advisory unless graduated)
    cap_md = (_sub_app_dir(adapter_cls) / "CAPABILITIES.md").exists()
    add("capabilities_md", ADOPTION, cap_md, "" if cap_md else "no CAPABILITIES.md in the connector sub-app (#401 §2)")
    # Require an OWN is_dispatchable, compared against the base — so that adding
    # a BaseERPAdapter default later can't silently green every connector at once
    # (and can't hide a connector that deleted its override after graduating).
    # NOTE: still only checks PRESENCE, not that it returns False for drafts —
    # behavioural verification is #250.
    base_fin = getattr(BaseERPAdapter, "is_dispatchable", None)
    own_fin = getattr(adapter_cls, "is_dispatchable", None)
    has_finality = callable(own_fin) and own_fin is not base_fin
    add(
        "finality_hook",
        ADOPTION,
        has_finality,
        "" if has_finality else "no own is_dispatchable() finality gate (#403 §3)",
    )
    ingestion = POLL in caps or EVENT in caps
    add(
        "ingestion_declared",
        ADOPTION,
        ingestion,
        "" if ingestion else "declares neither POLL nor EVENT in capabilities (#403 §3)",
    )
    # Declared AND actually overrides the base no-op — a STATUS_WB flag sitting
    # over the inherited no-op write_status would write nothing back.
    writeback = STATUS_WB in caps and adapter_cls.write_status is not BaseERPAdapter.write_status
    add(
        "status_writeback",
        ADOPTION,
        writeback,
        "" if writeback else "STATUS_WB not declared OR write_status not overridden (#270 §11)",
    )
    # Multi-company (F-MC-01 / #252): the MC flag and a real
    # resolve_company_context override must travel together — a flag over the
    # base no-op resolves every invoice to the parent's TRN; an override without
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
        f"declared={mc_declared} overrides={mc_overrides} (#252)",
    )
    # #3063 — the BRANCH_KEY flag and a real resolve_branch_key override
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
        f"declared={bk_declared} overrides={bk_overrides} (#3063)",
    )
    # #3970 — whole books. For each direction the flag, a real override of the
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
    # Supported source versions (#2516 / Item 54 Q22). Declaration-level only,
    # like everything else here: it checks the connector SAYS which versions it
    # works against, in a shape a test can parametrise over — not that it does.
    # Fixture coverage per declared version is #2518's `fixtures_per_version`.
    #
    # There is deliberately no VERSIONLESS escape hatch. An evergreen SaaS with
    # no pinnable release still declares ONE entry with kind="api_version"
    # (Zoho, QBO, Oracle, NetSuite all do) — otherwise the fixture layout has a
    # hole exactly where the connectors with the least version discipline are,
    # and #2517's `<version_id>/` directory has nothing to key on.
    version_problems = validate_declaration(code, tuple(getattr(adapter_cls, "supported_versions", ()) or ()))
    add(
        "versions_declared",
        ADOPTION,
        not version_problems,
        "; ".join(version_problems),
    )
    # Fixture coverage per declared version (#2518 — Item 54 / Q22). Declaring a
    # version costs nothing today: `supported_versions` is read by the catalogue
    # and by nothing that checks a fixture exists behind it, so a connector can
    # grow its partner-facing list while its coverage does not move.
    #
    # Filesystem-only, deliberately: `check_connector` runs from a management
    # command and a test gate with no database, so this must not touch the ORM
    # or the network. It reads the manifest through #2517's loader — never a
    # literal fixture path.
    add("fixtures_per_version", ADOPTION, *_fixture_coverage(host, code))

    return report


def _books_consistent(
    adapter_cls: type, caps: tuple[str, ...], flag: str, method: str, kinds_attr: str
) -> tuple[bool, str]:
    """#3970 — do *flag*, an override of *method* and a non-empty, known set of kinds travel together?"""
    declared = flag in caps
    overrides = getattr(adapter_cls, method, None) is not getattr(BaseERPAdapter, method)
    raw_kinds = getattr(adapter_cls, kinds_attr, None) or ()
    kinds = set(raw_kinds) if isinstance(raw_kinds, set | frozenset | tuple | list) else {"<not a set>"}
    unknown = sorted(str(k) for k in kinds if k not in RECORD_KINDS)
    problems = []
    if declared != overrides:
        problems.append(f"{flag} declared={declared} but {method} overridden={overrides}")
    if declared != bool(kinds):
        problems.append(f"{flag} declared={declared} but {kinds_attr}={sorted(str(k) for k in kinds)}")
    if unknown:
        problems.append(f"{kinds_attr} names unknown kinds {unknown}; known: {list(RECORD_KINDS)}")
    return (not problems), ("; ".join(problems) + " (#3970)" if problems else "")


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
    "capabilities_md",
    "finality_hook",
    "ingestion_declared",
    "status_writeback",
    "mc_company_context",
    "branch_key",
    "books_read",
    "books_write",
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
    """The F-PROD columns, one row per connector (#3122), then its readiness (#3127)."""
    checks = list(fprod.CHECKS)
    rows = ["| connector | " + " | ".join(checks) + " | readiness |", "|" + "---|" * (len(checks) + 2)]
    for rep in reports:
        cells = " | ".join(rep.fprod.get(c, fprod.UNPROVEN) for c in checks)
        rows.append(f"| {rep.connector_code} | {cells} | {rep.readiness} |")
    return "\n".join(rows)


def readiness_for(host: GateHost, code: str) -> str:
    """One connector's readiness from its evidence (#3127). Filesystem only, like the gate."""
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
        "## Production readiness (F-PROD)",
        "",
        "Behavioural evidence, unlike the static checks above: each connector's own fixtures run",
        "through the real pipeline, poller and delivery task in",
        "`connectors/<erp>/tests/test_production_readiness.py`, which subclasses the shared harness",
        "`connectors/base/tests/production_readiness.py` (#3122, epic #250).",
        "",
        f"**{met} of {len(reports)} connectors meet every F-PROD check recorded here.**",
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
        "**readiness** (#3127) is derived from four checks and is never set by hand: `ga` when",
        "F-PROD-01, F-PROD-02, F-PROD-03 and F-PROD-04 are all `met`, `beta` when some are, `unproven`",
        "when none are. F-PROD-02 (throughput) is the platform's nightly run, recorded in",
        "`loadtests/production_readiness.json`; F-PROD-04 (two-way feedback) is recorded in the",
        "connector's own evidence once it can run against a live ERP. Until each is recorded it reads",
        "`unproven`, so no connector reads `ga` yet. It is separate from the catalogue's `maturity`",
        "(#2688), which alone decides whether received bills are written without review.",
        "F-PROD-05 (self-service onboarding) is a platform check and is not a connector column.",
        "",
    ]


#: What each check id means, for the legend. Keys must cover ALL_CHECK_IDS —
#: `test_conformance.py` asserts that, so a new check cannot ship undocumented.
CHECK_DESCRIPTIONS: dict[str, str] = {
    "registered": "Registers itself into `connector_registry` from its `AppConfig.ready()`",
    "subclasses_base": "Adapter subclasses `BaseERPAdapter`",
    "concrete": "Adapter is concrete (no abstract methods left over)",
    "connector_type_matches": "`adapter.connector_type` matches its registry key",
    "declares_capabilities": "Declares a non-empty `capabilities` tuple",
    "declares_fetch_and_normalise": (
        "Declares `NORMALISE` and `FETCH` — or, for an inbound-only connector, `INBOUND_WRITE` "
        "with a registered inbound bill writer (#2646)"
    ),
    "error_writeback": "Declares `ERROR_WB` exactly when it overrides `write_error` — neither or both (#3085)",
    "capabilities_md": "Ships a `CAPABILITIES.md` declaration (#401)",
    "finality_hook": "Overrides `is_dispatchable` — never dispatches a non-final document (#403)",
    "ingestion_declared": "Declares its ingestion mode: `POLL`, `EVENT`, or both (#403)",
    "status_writeback": "Declares `STATUS_WB` *and* overrides `write_status` (#270 §11)",
    "mc_company_context": "Honours multi-company context (`MC`) where the ERP has one",
    "branch_key": "Declares `BRANCH_KEY` exactly when it overrides `resolve_branch_key` — neither or both (#3063)",
    "books_read": (
        "Declares `BOOKS_READ`, overrides `read_records` and names the record kinds it reads — all three or none (#3970)"
    ),
    "books_write": (
        "Declares `BOOKS_WRITE`, overrides `write_record` and names the record kinds it writes — all three or none "
        "(#3970)"
    ),
    "versions_declared": "Declares `supported_versions` (#2516)",
    "fixtures_per_version": "Ships a normaliser fixture per declared source version (#2516)",
}
