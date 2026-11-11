"""The boundary: the SDK loads alone, and imports no web framework or task queue.

A connector depends on this package and on nothing else, and it runs on a
customer's own machine inside an edge agent as well as inside a platform. So a
fact only a host knows reaches the SDK through an argument or a port
(``erp_connector_sdk.host``), never through an import.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

#: Top-level packages of a host the SDK must never load. Empty here: this repository
#: holds the SDK alone. A host's own tests add theirs.
ESTATE: tuple[str, ...] = ()
FRAMEWORKS = ("django", "celery", "rest_framework")


def _fresh_interpreter(script: str, *args: str) -> dict:
    """Run *script* in a new interpreter with no Django settings; it prints one JSON line."""
    env = {k: v for k, v in os.environ.items() if k != "DJANGO_SETTINGS_MODULE"}
    out = subprocess.run(  # noqa: S603 — our own interpreter, our own script
        [sys.executable, "-c", script, *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode == 0, f"the probe failed:\n{out.stderr}"
    return json.loads(out.stdout.strip().splitlines()[-1])


# ── the contract ──────────────────────────────────────────


def test_the_import_contract_holds():
    """``lint-imports`` passes: no module of the SDK imports a framework, directly or through a chain."""
    run = subprocess.run(  # noqa: S603 — our own interpreter, our own config
        [
            str(Path(sys.executable).parent / "lint-imports"),
            "--config",
            str(REPO_ROOT / "pyproject.toml"),
            "--no-cache",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stdout[-3000:] + run.stderr[-1000:]
    assert "KEPT" in run.stdout


_ALONE = r"""
import importlib, json, pkgutil, sys

import erp_connector_sdk

imported = []
for info in pkgutil.walk_packages(erp_connector_sdk.__path__, prefix="erp_connector_sdk."):
    if ".tests" in info.name:
        continue
    importlib.import_module(info.name)
    imported.append(info.name)

banned = set(json.loads(sys.argv[1]))
print(json.dumps({
    "imported": sorted(imported),
    "leaked": sorted({m.split(".")[0] for m in sys.modules if m.split(".")[0] in banned}),
}))
"""


def test_sdk_loads_alone_without_django():
    """Every SDK module imports with no settings, and brings in nothing it must not."""
    result = _fresh_interpreter(_ALONE, json.dumps([*ESTATE, *FRAMEWORKS]))
    assert set(result["imported"]) >= {
        "erp_connector_sdk.auth",
        "erp_connector_sdk.capabilities",
        "erp_connector_sdk.conformance",
        "erp_connector_sdk.conformance.fixtures",
        "erp_connector_sdk.conformance.fprod",
        "erp_connector_sdk.conformance.gate",
        "erp_connector_sdk.conformance.readiness_tier",
        "erp_connector_sdk.currency",
        "erp_connector_sdk.hunt",
        "erp_connector_sdk.invoice",
        "erp_connector_sdk.manifest",
        "erp_connector_sdk.money",
        "erp_connector_sdk.normaliser",
        "erp_connector_sdk.registry",
        "erp_connector_sdk.review_flags",
        "erp_connector_sdk.types",
        "erp_connector_sdk.versions",
    }
    assert result["leaked"] == [], (
        f"importing the SDK loaded {result['leaked']}. The SDK is what every connector depends on, and it "
        "runs on a customer's machine inside the edge agent: a fact only a host knows reaches it through an "
        "argument or a port, never through an import."
    )
