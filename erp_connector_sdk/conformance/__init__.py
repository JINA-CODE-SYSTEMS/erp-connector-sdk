"""The conformance gate: one set of checks every connector is held to (#3966).

What makes connectors interchangeable is that each is held to the same checks.
A connector written outside any one platform needs the same gate, so it ships
with the SDK:

* :mod:`erp_connector_sdk.conformance.gate` - the checks, the baseline and adoption
  levels, and the readiness roll-up. Every function takes a :class:`GateHost`;
* :mod:`erp_connector_sdk.conformance.fixtures` - the versioned fixture library
  and its manifest;
* :mod:`erp_connector_sdk.conformance.fprod` - production-readiness evidence files;
* :mod:`erp_connector_sdk.conformance.readiness_tier` - the readiness tier a
  connector's capability declaration states.

A connector author runs the gate against their own package with one call, with
no web framework and no database::

    from erp_connector_sdk.conformance import GateHost, check_connector

    report = check_connector(GateHost(registry), "acme")
    assert report.baseline_ok, report.baseline_failures
"""

from erp_connector_sdk.conformance.fixtures import FixtureLibrary
from erp_connector_sdk.conformance.gate import (
    ADOPTION,
    ALL_CHECK_IDS,
    BASELINE,
    CheckResult,
    ConformanceReport,
    GateHost,
    check_connector,
    conformance_matrix,
    readiness_for,
)

__all__ = [
    "ADOPTION",
    "ALL_CHECK_IDS",
    "BASELINE",
    "CheckResult",
    "ConformanceReport",
    "FixtureLibrary",
    "GateHost",
    "check_connector",
    "conformance_matrix",
    "readiness_for",
]
