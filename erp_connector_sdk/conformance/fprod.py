"""Production-readiness evidence, as the conformance gate reads it.

The conformance gate in :mod:`erp_connector_sdk.conformance.gate` is static: it checks
what a connector *declares*. The production-readiness checks are behavioural: a
host's harness runs a connector's own fixtures through the host's real pipeline,
poller and delivery task. This module is the seam between the two. The harness
writes a per-connector evidence file; the gate reads it and reports each check as
``met``, ``failed`` or ``unproven``.

The check and scenario ids (``F-PROD-01`` … ``F-PROD-04``) are keys in evidence
files that hosts and connectors have already recorded, so they keep their
spelling: renaming one would turn every recorded result into ``unproven``.

Three rules make the result honest:

* **No adopter, no claim.** A connector is ``unproven`` on every check unless
  its adopter test (``tests/test_production_readiness.py``) exists, whatever an
  evidence file says. Deleting the adopter cannot leave a ``met`` behind.
* **Absent is unproven, never met.** A missing file, a missing check, or a
  value this module does not recognise all read ``unproven``.
* **A group is only as good as its weakest part.** The resilience check has
  three scenarios; it is ``met`` only when all three are, and ``failed`` if any is.

Like the rest of the gate, this is filesystem-only and deterministic: no ORM,
no network, no timestamps. A host may commit the rendered matrix and compare it
byte for byte against a fresh render, so anything here that varied between runs
would fail that comparison for no reason.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

MET = "met"
FAILED = "failed"
UNPROVEN = "unproven"
STATUSES: frozenset[str] = frozenset({MET, FAILED, UNPROVEN})

#: The evidence file, in the connector's own directory.
EVIDENCE_FILENAME = "production_readiness.json"
#: The adopter module whose presence is required before any ``met`` counts.
ADOPTER_RELPATH = Path("tests") / "test_production_readiness.py"
#: Set to ``1`` to have the harness write evidence as it runs.
RECORD_ENV = "FPROD_RECORD_EVIDENCE"

#: What each scenario id means. The harness records at this granularity.
SCENARIOS: dict[str, str] = {
    "F-PROD-01": "Weird invoice: 30+ lines, mixed tax, foreign currency, custom fields, linked credit note",
    "F-PROD-03a": "ERP unreachable for 30 minutes: nothing lost, the cursor never skips",
    "F-PROD-03b": "The receiving service returns 500: retried, sent exactly once, one delivery record",
    "F-PROD-03c": "One malformed invoice in a batch fails alone",
}

#: The columns the gate reports, and the scenarios each is made of.
CHECKS: dict[str, tuple[str, ...]] = {
    "F-PROD-01": ("F-PROD-01",),
    "F-PROD-03": ("F-PROD-03a", "F-PROD-03b", "F-PROD-03c"),
}


def evidence_path(sub_app_dir: Path) -> Path:
    return sub_app_dir / EVIDENCE_FILENAME


@dataclass(frozen=True)
class ReadinessFiles:
    """The two files one connector's readiness is read from: the evidence, and the adopter that wrote it.

    Both are a HOST's: the adopter is a test that runs the connector through the host's real
    pipeline, and the evidence is what that test recorded. While a connector and its host
    share a repository the two sit in the connector's own directory (:meth:`beside`). A host
    that installs its connectors as a package keeps them in its own tree and says where
    (``GateHost.readiness_files``).
    """

    evidence: Path
    adopter: Path

    @classmethod
    def beside(cls, sub_app_dir: Path) -> ReadinessFiles:
        """The layout of a connector that lives beside its host: both files in its own directory."""
        return cls(evidence=evidence_path(sub_app_dir), adopter=sub_app_dir / ADOPTER_RELPATH)


def _files(where: Path | ReadinessFiles) -> ReadinessFiles:
    return where if isinstance(where, ReadinessFiles) else ReadinessFiles.beside(where)


def has_adopter(where: Path | ReadinessFiles) -> bool:
    return _files(where).adopter.is_file()


def read_scenarios(where: Path | ReadinessFiles) -> dict[str, str]:
    """Every scenario's recorded status, ``unproven`` wherever there is no usable record.

    *where* is a connector's own directory, or the two files a host keeps elsewhere.
    """
    statuses = dict.fromkeys(SCENARIOS, UNPROVEN)
    if not has_adopter(where):
        return statuses
    path = _files(where).evidence
    try:
        recorded = json.loads(path.read_text(encoding="utf-8")).get("scenarios", {})
    except (OSError, ValueError, AttributeError):
        return statuses
    if not isinstance(recorded, dict):
        return statuses
    for scenario in SCENARIOS:
        entry = recorded.get(scenario)
        status = entry.get("status") if isinstance(entry, dict) else None
        if status in STATUSES:
            statuses[scenario] = status
    return statuses


def roll_up(scenarios: dict[str, str]) -> dict[str, str]:
    """Scenario statuses → one status per gate column (see :data:`CHECKS`)."""
    out: dict[str, str] = {}
    for check, parts in CHECKS.items():
        values = [scenarios.get(p, UNPROVEN) for p in parts]
        if any(v == FAILED for v in values):
            out[check] = FAILED
        elif all(v == MET for v in values):
            out[check] = MET
        else:
            out[check] = UNPROVEN
    return out


def read_checks(where: Path | ReadinessFiles) -> dict[str, str]:
    """The behavioural columns for one connector: its own directory, or the host's two files."""
    return roll_up(read_scenarios(where))


def record(path: Path, connector_code: str, scenario: str, status: str, problems: list[str]) -> None:
    """Merge one scenario's outcome into an evidence file, deterministically.

    Written sorted and indented with no timestamp, so re-running a passing
    suite leaves the committed file byte-identical.
    """
    if scenario not in SCENARIOS:
        raise ValueError(f"unknown F-PROD scenario {scenario!r}; known: {sorted(SCENARIOS)}")
    if status not in STATUSES:
        raise ValueError(f"unknown F-PROD status {status!r}; known: {sorted(STATUSES)}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    existing = data.get("scenarios")
    scenarios: dict[str, object] = dict(existing) if isinstance(existing, dict) else {}
    scenarios[scenario] = {"status": status, "problems": list(problems)}
    data = {
        "_generated": "Written by connectors/base/tests/production_readiness.py. Do not edit by hand.",
        "connector": connector_code,
        "scenarios": scenarios,
    }
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def recording_enabled() -> bool:
    return os.environ.get(RECORD_ENV, "").strip() == "1"


# ── Readiness: one word for how proven a connector is ─────────
#: The four checks a connector must meet before it reads ``ga``. The first and
#: third come from the connector's own evidence (above). The second is the host's
#: own throughput run, recorded once for every connector in an evidence file of
#: the host's own, which the host passes in. The fourth (two-way feedback against
#: a live ERP) is a scenario the connector's evidence may carry once it can be run.
READINESS_CHECKS: tuple[str, ...] = ("F-PROD-01", "F-PROD-02", "F-PROD-03", "F-PROD-04")

#: The readiness values. Deliberately the same words a host's catalogue may use for a
#: connector's maturity, so following ``readiness`` there is a copy, not a
#: translation. ``readiness`` is never stored: it is read from evidence.
GA = "ga"
BETA = "beta"
READINESS_VALUES: tuple[str, ...] = (GA, BETA, UNPROVEN)


def _recorded_status(path: Path, scenario: str) -> str:
    """One scenario's recorded status in an evidence file, ``unproven`` when unusable."""
    try:
        recorded = json.loads(path.read_text(encoding="utf-8")).get("scenarios", {})
        entry = recorded.get(scenario) if isinstance(recorded, dict) else None
    except (OSError, ValueError, AttributeError):
        return UNPROVEN
    status = entry.get("status") if isinstance(entry, dict) else None
    return status if status in STATUSES else UNPROVEN


def read_readiness_checks(where: Path | ReadinessFiles, platform_path: Path | None = None) -> dict[str, str]:
    """All four readiness checks for one connector.

    No adopter, no claim, here too: without the connector's own adopter every
    check reads ``unproven``, including the host-wide throughput check. A fast
    host says nothing about a connector nobody has run.
    """
    checks = dict.fromkeys(READINESS_CHECKS, UNPROVEN)
    if not has_adopter(where):
        return checks
    checks.update(read_checks(where))
    # The host's evidence is the host's to point at. With none passed the
    # host-level check stays unproven: it is never met by default.
    if platform_path is not None:
        checks["F-PROD-02"] = _recorded_status(platform_path, "F-PROD-02")
    checks["F-PROD-04"] = _recorded_status(_files(where).evidence, "F-PROD-04")
    return checks


def readiness(checks: dict[str, str]) -> str:
    """``ga`` when every readiness check is met, ``beta`` when some are, ``unproven`` when none are.

    A ``failed`` check is simply not met: one met check and three failed reads
    ``beta``, because something has been proven and something has not.
    """
    met = [checks.get(c, UNPROVEN) == MET for c in READINESS_CHECKS]
    if all(met):
        return GA
    if any(met):
        return BETA
    return UNPROVEN
