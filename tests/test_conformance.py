"""#3966 — the conformance gate, as the SDK holds it.

The gate is what makes connectors interchangeable, so a connector written outside
any one platform needs the same gate. It takes what it checks as an argument: a
``GateHost`` holding the registry and the facts only a host knows. These cases
run it against one small connector written here, with no platform at all.

This module imports the SDK and nothing else of the repository.
"""

from __future__ import annotations

import json
import textwrap
from datetime import datetime
from pathlib import Path

from erp_connector_sdk.adapter import BaseERPAdapter
from erp_connector_sdk.capabilities import FETCH, INBOUND_WRITE, NORMALISE
from erp_connector_sdk.conformance import fprod
from erp_connector_sdk.conformance.fixtures import FixtureLibrary, ManifestError
from erp_connector_sdk.conformance.gate import (
    ALL_CHECK_IDS,
    BASELINE,
    CHECK_DESCRIPTIONS,
    GateHost,
    check_connector,
    conformance_matrix,
    erp_connector_codes,
    graduated,
    readiness_for,
)
from erp_connector_sdk.manifest import ConnectorManifest
from erp_connector_sdk.registry import ConnectorRegistry
from tests.test_boundary import ESTATE, FRAMEWORKS, _fresh_interpreter


class _Stub(BaseERPAdapter):
    """A connector with every abstract method filled in and nothing behind it."""

    connector_type = "acme"
    capabilities = (FETCH, NORMALISE)

    def authenticate(self, credentials):
        raise NotImplementedError

    def health_check(self):
        raise NotImplementedError

    def fetch_invoice(self, document_id):
        raise NotImplementedError

    def fetch_invoices_since(self, since: datetime):
        raise NotImplementedError

    def fetch_invoices_bulk(self, document_ids):
        raise NotImplementedError

    def discover_entities(self):
        raise NotImplementedError

    def discover_extension_fields(self, entity):
        raise NotImplementedError

    def sample_invoices(self, count=20):
        raise NotImplementedError

    def normalise(self, raw_data):
        raise NotImplementedError


class _InboundOnly(_Stub):
    """Fetches nothing outbound: it declares INBOUND_WRITE in place of FETCH (#2646)."""

    connector_type = "inbound_acme"
    capabilities = (INBOUND_WRITE, NORMALISE)


def _registry(*adapters: type) -> ConnectorRegistry:
    registry = ConnectorRegistry()
    for adapter in adapters:
        registry.register(ConnectorManifest(code=adapter.connector_type, adapter=adapter))
    return registry


# The same connector, written to disk as its own package and gated in a new interpreter.
_SCRATCH_CONNECTOR = """
from erp_connector_sdk.adapter import BaseERPAdapter
from erp_connector_sdk.capabilities import FETCH, NORMALISE


class ScratchAdapter(BaseERPAdapter):
    connector_type = "scratch"
    capabilities = (FETCH, NORMALISE)

    def authenticate(self, credentials): ...
    def health_check(self): ...
    def fetch_invoice(self, document_id): ...
    def fetch_invoices_since(self, since): ...
    def fetch_invoices_bulk(self, document_ids): ...
    def discover_entities(self): ...
    def discover_extension_fields(self, entity): ...
    def sample_invoices(self, count=20): ...
    def normalise(self, raw_data): ...
"""

_GATE_ALONE = r"""
import json, sys

sys.path.insert(0, sys.argv[1])
from erp_connector_sdk.conformance import GateHost, check_connector
from erp_connector_sdk.manifest import ConnectorManifest
from erp_connector_sdk.registry import ConnectorRegistry

registry = ConnectorRegistry()
registry.register(ConnectorManifest(code="scratch", adapter="scratch_connector_3966.adapter.ScratchAdapter"))
report = check_connector(GateHost(registry), "scratch")

banned = set(json.loads(sys.argv[2]))
print(json.dumps({
    "results": {r.id: r.passed for r in report.results},
    "baseline_ok": report.baseline_ok,
    "readiness": report.readiness,
    "leaked": sorted({m.split(".")[0] for m in sys.modules if m.split(".")[0] in banned}),
}))
"""


def test_gate_runs_without_django_on_a_scratch_connector(tmp_path):
    package = tmp_path / "scratch_connector_3966"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "adapter.py").write_text(textwrap.dedent(_SCRATCH_CONNECTOR), encoding="utf-8")
    (package / "CAPABILITIES.md").write_text("# Scratch\n", encoding="utf-8")

    result = _fresh_interpreter(_GATE_ALONE, str(tmp_path), json.dumps([*ESTATE, *FRAMEWORKS]))

    assert result["leaked"] == [], f"the gate pulled in {result['leaked']}"
    assert set(result["results"]) >= set(ALL_CHECK_IDS), "every listed check ran"
    assert result["baseline_ok"] is True, result["results"]
    # It read the connector's own package: the declaration file it shipped is seen...
    assert result["results"]["capabilities_md"] is True
    # ...and what it did not ship is reported, not assumed.
    assert result["results"]["finality_hook"] is False
    assert result["results"]["fixtures_per_version"] is False
    assert result["readiness"] == "unproven"


def test_inbound_write_needs_the_host_to_confirm_a_writer():
    registry = _registry(_InboundOnly)

    def baseline(host: GateHost) -> dict[str, bool]:
        report = check_connector(host, "inbound_acme")
        return {r.id: r.passed for r in report.results if r.level == BASELINE}

    # The flag alone proves nothing: with a host that names no writer, the check fails...
    silent = baseline(GateHost(registry))
    assert silent["declares_fetch_and_normalise"] is False
    # ...and so does a host that has writers, but not for this connector.
    assert (
        baseline(GateHost(registry, inbound_writer_codes=lambda: {"somebody_else"}))["declares_fetch_and_normalise"]
        is False
    )
    # Only the host saying it can write bills into this connector makes it pass.
    confirmed = baseline(GateHost(registry, inbound_writer_codes=lambda: {"inbound_acme"}))
    assert confirmed["declares_fetch_and_normalise"] is True
    assert {k: v for k, v in confirmed.items() if k != "declares_fetch_and_normalise"} == {
        k: v for k, v in silent.items() if k != "declares_fetch_and_normalise"
    }, "the host's answer changes that one check and nothing else"

    # The host is asked on every call, not once: a writer registered later is seen.
    writers: set[str] = set()
    host = GateHost(registry, inbound_writer_codes=lambda: writers)
    assert baseline(host)["declares_fetch_and_normalise"] is False
    writers.add("inbound_acme")
    assert baseline(host)["declares_fetch_and_normalise"] is True


def _connector_with_evidence(tmp_path: Path) -> Path:
    """A connector directory whose own evidence says every scenario is met."""
    app = tmp_path / "acme_connector"
    (app / "tests").mkdir(parents=True)
    (app / fprod.ADOPTER_RELPATH).write_text("", encoding="utf-8")
    scenarios = {name: {"status": fprod.MET} for name in (*fprod.SCENARIOS, "F-PROD-04")}
    fprod.evidence_path(app).write_text(json.dumps({"scenarios": scenarios}), encoding="utf-8")
    return app


def test_missing_platform_evidence_is_unproven(tmp_path):
    app = _connector_with_evidence(tmp_path)

    # The connector's own three checks are met. With no platform evidence passed, the
    # platform-level one is unproven, so the connector reads beta: never ga by default.
    alone = fprod.read_readiness_checks(app)
    assert alone["F-PROD-02"] == fprod.UNPROVEN
    assert {k: v for k, v in alone.items() if k != "F-PROD-02"} == dict.fromkeys(
        ("F-PROD-01", "F-PROD-03", "F-PROD-04"), fprod.MET
    )
    assert fprod.readiness(alone) == fprod.BETA
    assert fprod.read_readiness_checks(app, None) == alone

    # A path to a file that is not there, or that does not say so, is unproven too.
    assert fprod.read_readiness_checks(app, tmp_path / "nowhere.json")["F-PROD-02"] == fprod.UNPROVEN
    silent = tmp_path / "platform.json"
    silent.write_text(json.dumps({"scenarios": {}}), encoding="utf-8")
    assert fprod.read_readiness_checks(app, silent)["F-PROD-02"] == fprod.UNPROVEN

    # Only evidence the host points at, saying met, makes it met.
    silent.write_text(json.dumps({"scenarios": {"F-PROD-02": {"status": fprod.MET}}}), encoding="utf-8")
    assert fprod.readiness(fprod.read_readiness_checks(app, silent)) == fprod.GA

    # The gate hands the host's path through, and a host with none gets unproven.
    registry = _registry(_Stub)
    assert check_connector(GateHost(registry), "acme").readiness_checks["F-PROD-02"] == fprod.UNPROVEN
    assert readiness_for(GateHost(registry), "not_registered") == fprod.UNPROVEN
    assert not hasattr(fprod, "PLATFORM_EVIDENCE_PATH"), "the SDK must not know where a platform keeps its evidence"


def test_a_host_that_says_nothing_gets_the_cautious_answers():
    registry = _registry(_Stub)
    host = GateHost(registry)

    assert host.inbound_writer_codes() == () and host.graduated() == {} and host.platform_evidence is None
    assert graduated(host) == {}
    assert erp_connector_codes(host) == ["acme"]

    (report,) = conformance_matrix(host)
    assert report.connector_code == "acme" and report.baseline_ok
    assert report.graduated == frozenset()
    assert report.adoption_failures, "the stub adopts nothing, so adoption checks fail"
    assert report.graduated_regressions() == [], "but with nothing graduated none of them is a regression"
    assert set(CHECK_DESCRIPTIONS) == set(ALL_CHECK_IDS) <= {r.id for r in report.results}

    # A code the registry does not hold is reported, not raised.
    missing = check_connector(host, "nobody")
    assert [(r.id, r.passed) for r in missing.results] == [("registered", False)]


def test_a_report_carries_what_the_host_graduated():
    registry = _registry(_Stub)
    ratchet = {"acme": frozenset({"finality_hook", "capabilities_md"}), "empty": frozenset()}
    host = GateHost(registry, graduated=lambda: ratchet)

    assert graduated(host) == {"acme": frozenset({"finality_hook", "capabilities_md"})}, "an empty set is left out"
    report = check_connector(host, "acme")
    assert report.graduated == frozenset({"finality_hook", "capabilities_md"})
    # The stub has no finality hook of its own and ships no declaration file: both regressed.
    assert sorted(r.id for r in report.graduated_regressions()) == ["capabilities_md", "finality_hook"]

    # The report keeps what it was made with; the host is asked again for the next one.
    ratchet["acme"] = frozenset({"finality_hook"})
    assert sorted(r.id for r in report.graduated_regressions()) == ["capabilities_md", "finality_hook"]
    assert [r.id for r in check_connector(host, "acme").graduated_regressions()] == ["finality_hook"]


def test_a_fixture_library_reads_its_own_registry():
    library = FixtureLibrary(_registry(_Stub))

    # The corpus is found from the adapter's own module: this test file's directory.
    assert library.sub_app_dir("acme") == Path(__file__).resolve().parent
    assert library.fixtures_root("acme") == Path(__file__).resolve().parent / "tests" / "fixtures"
    assert library.source_versions("acme") == []
    assert library.source_versions("nobody") == []

    # A connector in some other registry does not exist for this library.
    try:
        library.fixtures_root("inbound_acme")
    except ManifestError as refused:
        assert "not a registered connector code" in str(refused)
    else:  # pragma: no cover - the assertion above is the test
        raise AssertionError("a library answered for a connector its registry does not hold")
    assert FixtureLibrary(_registry(_InboundOnly)).sub_app_dir("inbound_acme") == Path(__file__).resolve().parent

    # The gate uses the host's own library when it is given one.
    class _Counting(FixtureLibrary):
        asked: list[str] = []

        def source_versions(self, connector: str) -> list[str]:
            self.asked.append(connector)
            return super().source_versions(connector)

    registry = _registry(_Stub)
    check_connector(GateHost(registry, fixtures=_Counting(registry)), "acme")
    assert _Counting.asked == ["acme"]


def test_a_host_says_where_it_keeps_readiness_evidence(tmp_path):
    """A connector installed as a package has no host's test or evidence beside it; the host says where they are."""
    from erp_connector_sdk.conformance.gate import readiness_checks_for

    registry = _registry(_Stub)
    met = {name: {"status": fprod.MET} for name in (*fprod.SCENARIOS, "F-PROD-04")}

    # Beside the adapter there is nothing, so with no hook every check is unproven.
    assert set(check_connector(GateHost(registry), "acme").fprod.values()) == {fprod.UNPROVEN}

    # The host keeps the two files in its own tree, in any layout it likes.
    evidence = tmp_path / "host" / "evidence" / "acme.json"
    adopter = tmp_path / "host" / "tests" / "acme" / "test_production_readiness.py"
    evidence.parent.mkdir(parents=True)
    adopter.parent.mkdir(parents=True)
    evidence.write_text(json.dumps({"scenarios": met}), encoding="utf-8")
    files = fprod.ReadinessFiles(evidence=evidence, adopter=adopter)
    asked: list[str] = []

    def where(code: str) -> fprod.ReadinessFiles | None:
        asked.append(code)
        return files if code == "acme" else None

    host = GateHost(registry, readiness_files=where)

    # No adopter, no claim: evidence alone still proves nothing, wherever the host keeps it.
    assert set(check_connector(host, "acme").fprod.values()) == {fprod.UNPROVEN}
    assert fprod.has_adopter(files) is False

    # With the adopter there, the host's evidence is what the gate reports, by both doors.
    adopter.write_text("", encoding="utf-8")
    report = check_connector(host, "acme")
    assert report.fprod == dict.fromkeys(fprod.CHECKS, fprod.MET)
    assert report.readiness_checks["F-PROD-04"] == fprod.MET
    assert readiness_checks_for(host, "acme")["F-PROD-01"] == fprod.MET
    assert "acme" in asked

    # A code the host has no answer for falls back to beside the adapter, as with no hook.
    silent = GateHost(registry, readiness_files=lambda code: None)
    assert set(check_connector(silent, "acme").fprod.values()) == {fprod.UNPROVEN}

    # With no answer the evidence readers are handed the adapter's directory, a Path, as they
    # were before the hook existed (a host's test may replace a reader and look at it).
    handed: list[object] = []
    real = fprod.read_checks
    fprod.read_checks = lambda where: handed.append(where) or real(where)
    try:
        check_connector(GateHost(registry), "acme")
        check_connector(silent, "acme")
        check_connector(host, "acme")
    finally:
        fprod.read_checks = real
    assert isinstance(handed[0], Path) and isinstance(handed[1], Path) and handed[2] is files

    # The old layout is the same question asked with a directory.
    app = _connector_with_evidence(tmp_path)
    assert fprod.read_checks(app) == fprod.read_checks(fprod.ReadinessFiles.beside(app))
    assert fprod.ReadinessFiles.beside(app).adopter == app / fprod.ADOPTER_RELPATH
