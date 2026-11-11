"""Versioned connector fixture library — layout, manifest and shared loader (#2517).

    "**Versioned fixture libraries** per supported source system … exercising
    extraction, normalisation and error paths against **recorded
    request/response pairs**"

    — JCS partner response to Dariba Technologies LLC, Item 54 (Q22/Q26)

Two words in that sentence have to be earned, and neither was.

**"library"** implies something a reviewer can navigate. What existed was three
incompatible ideas of what a fixture is: two connector-local directories with
different names, formats and loading idioms (``yuki/tests/fixtures/soap/`` raw
XML, ``zoho/tests/cassettes/`` vcrpy YAML); twenty test modules each
hand-rolling ``Path(__file__).resolve().parents[3] / "eval" / …`` into a
*different* tree; and several hundred Python literals inline. Nine private
``_load_fixture()`` helpers is the clearest possible statement that no shared
loader existed. **None of it was keyed by version**, so "show me the Tally 4.1
fixture library" had nowhere to point.

**"recorded"** implies a capture. Every fixture we own is hand-authored, and
with no provenance field a future genuine recording and a hand-typed sample
would sit in the same directory indistinguishable — at which point the claim
becomes unverifiable even to us. ``connectors/yuki/tests/test_soap.py`` already
described its fixtures as "recorded" when they are not; that is the failure
mode, already live, in the one place it was written down.

Layout::

    connectors/<erp>/tests/fixtures/
      MANIFEST.json               # index + provenance for every file below
      <version_id>/               # SourceVersion.id from the declaration (#2516)
        fetch/                    # wire request/response pairs
        normalise/                # inputs to normalise()
        error/                    # fault / rejection paths

The three flow directories map one-to-one onto the claim's "extraction,
normalisation and error paths", so #2518's gate can assert all three **per
version** rather than "some file exists somewhere".

Decisions taken here, both of which the ticket left open:

**JSON, not YAML.** ``PyYAML`` is in neither ``requirements.txt`` nor
``requirements-dev.txt`` (present only transitively), and this module is on the
production import path — inside the connectors coverage gate and the mypy
invocation. Importing ``yaml`` here would add an undeclared runtime dependency.
JSON also matches the repo's existing precedent: all 218 eval fixtures are JSON,
and ``jsonschema>=4.0`` is already a declared dependency, so the manifest is
schema-validated with nothing new added.

**The identifier is the registry connector code**, not the sub-app directory —
``quickbooks_desktop``, not ``qbd``; ``zoho_books``, not ``zoho``. That is the
vocabulary ``connectors/base/conformance.py`` already uses. The directory is
resolved from the adapter's own module rather than a hand-kept map, because a
map would be one more thing to drift — the exact failure #2516 spent a ticket
undoing. (The eval corpus uses a third vocabulary again, mapped by
``ERP_TO_NORMALISER`` in ``eval/uae/_harness.py``; this does not add a fourth.)

**Naming collision, deliberate and worth knowing.** ``provenance`` already means
something else in connector code — ``resolve_category()`` returns ``"exact"`` /
``"fallback"`` to describe *tax-category resolution confidence*
(``connectors/myob/tax.py`` and siblings). The manifest field is unrelated: it
describes **where a fixture came from**. The two never meet — one is a runtime
value on a tax result, the other a static field in a JSON index — so they are
not namespaced apart, but do not read one as the other.
"""

from __future__ import annotations

import inspect
import json
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from erp_connector_sdk.versions import ids

if TYPE_CHECKING:
    from erp_connector_sdk.registry import ConnectorRegistry

#: Directory under ``connectors/<erp>/tests/`` holding the versioned corpus.
FIXTURES_DIRNAME = "fixtures"

#: Index + provenance file at the root of that directory.
MANIFEST_NAME = "MANIFEST.json"

#: Schema the manifest is validated against — committed, and the same object
#: ``load_manifest`` uses, so "valid" means one thing.
SCHEMA_PATH = Path(__file__).resolve().parent / "fixture_manifest.schema.json"

#: The claim's three paths. A version is only covered when it has all three.
FLOWS: tuple[str, ...] = ("fetch", "normalise", "error")

#: Where a fixture came from. **Required, with no default** — a default would
#: let the honest-but-wrong case recur silently, which is precisely what
#: happened when Yuki's module described hand-authored XML as "recorded".
PROVENANCES: tuple[str, ...] = ("recorded", "hand_authored", "derived")


class FixtureError(Exception):
    """Base for every fixture-library failure."""


class ManifestError(FixtureError):
    """The manifest is missing, malformed, or disagrees with the disk."""


class UnknownSourceVersion(ManifestError):
    """An entry names a version the connector does not declare (#2516)."""


class UnregisteredFixture(ManifestError):
    """A file exists under the corpus but no manifest entry claims it."""


class FixtureNotFound(FixtureError):
    """A requested fixture is not in the manifest."""


@dataclass(frozen=True)
class FixtureEntry:
    """One file in the library, with the provenance that makes it reviewable."""

    path: str
    source_version: str
    flow: str
    provenance: str
    captured_from: str = ""
    captured_at: str = ""
    scrubbed: bool = False
    scenario_id: str = ""
    notes: str = ""

    @property
    def name(self) -> str:
        return Path(self.path).name


@dataclass(frozen=True)
class Manifest:
    connector: str
    root: Path
    entries: tuple[FixtureEntry, ...]

    def for_version(self, version_id: str) -> tuple[FixtureEntry, ...]:
        return tuple(e for e in self.entries if e.source_version == version_id)

    def flows_for_version(self, version_id: str) -> set[str]:
        return {e.flow for e in self.for_version(version_id)}

    def missing_flows(self, version_id: str) -> list[str]:
        """Flows this version does not cover, in the claim's own order."""
        present = self.flows_for_version(version_id)
        return [flow for flow in FLOWS if flow not in present]


# ── loading + validating ──────────────────────────────────


def _schema() -> dict[str, Any]:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def _validate_against_schema(connector: str, raw: Any) -> None:
    import jsonschema

    validator = jsonschema.Draft202012Validator(_schema())
    errors = sorted(validator.iter_errors(raw), key=lambda e: list(e.absolute_path))
    if not errors:
        return
    first = errors[0]
    pointer = "/" + "/".join(str(part) for part in first.absolute_path)
    raise ManifestError(f"{connector}: MANIFEST.json fails the schema at {pointer} — {first.message}")


def _check_provenance(connector: str, entry: FixtureEntry) -> None:
    """Provenance rules the schema cannot express readably.

    ``recorded`` is the claim the partner is being asked to trust, so it is the
    one that has to carry evidence: what it was captured from, and when. A
    ``recorded`` entry with neither is indistinguishable from something typed
    out of a vendor PDF, which is the state we are trying to leave.
    """
    if entry.provenance == "recorded" and not (entry.captured_from and entry.captured_at):
        raise ManifestError(
            f"{connector}: {entry.path} is marked `recorded` but carries "
            f"captured_from={entry.captured_from!r} captured_at={entry.captured_at!r}. "
            "A recording without a source and a date cannot be told apart from a "
            "hand-authored sample — which is the confusion this field exists to prevent."
        )
    if entry.provenance == "hand_authored" and not entry.notes:
        raise ManifestError(
            f"{connector}: {entry.path} is marked `hand_authored` but has no `notes` "
            "citing the spec or ticket it was written from. Say where the shape came from."
        )


class FixtureLibrary:
    """One host's fixture corpus: every connector in *registry*, read from its own package.

    #3966 — these were module-level functions that read a process-wide registry.
    The library holds the registry it reads, so a connector author can point one
    at a registry holding only their own connector.
    """

    def __init__(self, registry: ConnectorRegistry) -> None:
        self.registry = registry

    # ── locating a connector's corpus ─────────────────────────

    def sub_app_dir(self, connector: str) -> Path:
        """Filesystem directory of the connector sub-app, from its adapter module.

        Resolved rather than mapped: ``quickbooks`` lives in ``connectors/qbo/`` and
        ``zoho_books`` in ``connectors/zoho/``, and a hand-kept slug→directory table
        would be one more source to drift out of sync.
        """
        try:
            adapter_cls = self.registry.get_adapter(connector)
        except Exception as exc:  # noqa: BLE001 - registry raises several types
            raise ManifestError(
                f"{connector!r} is not a registered connector code — use the registry slug "
                f"(e.g. 'quickbooks_desktop', not 'qbd'), the same vocabulary conformance.py uses."
            ) from exc
        return Path(inspect.getfile(adapter_cls)).resolve().parent

    def fixtures_root(self, connector: str) -> Path:
        """``connectors/<erp>/tests/fixtures/`` for *connector*."""
        return self.sub_app_dir(connector) / "tests" / FIXTURES_DIRNAME

    def source_versions(self, connector: str) -> list[str]:
        """Declared version ids, for ``@pytest.mark.parametrize`` (#2516 accessor).

        Reads the adapter declaration, never a literal list — that is the whole
        point of #2516, and #2518's gate parametrises over exactly this.
        """
        try:
            adapter_cls = self.registry.get_adapter(connector)
        except Exception:  # noqa: BLE001 - unregistered code has no versions
            return []
        return ids(getattr(adapter_cls, "supported_versions", ()))

    def load_manifest(self, connector: str) -> Manifest:
        """Parse, schema-validate and cross-check a connector's fixture manifest.

        Raises on the three ways a manifest goes quietly wrong:

        * an entry naming a ``source_version`` the connector does not declare
          (#2516) — a fixture for a version we do not claim to support;
        * a file present on disk but claimed by no entry, found with ``rglob`` and
          not a single-level ``glob``. That is #1561's lesson, learned the
          expensive way: ``eval/uae/_verify_fixtures.py`` used a non-recursive glob
          and consequently only ever saw 30 of 218 fixtures;
        * provenance that is missing, out of vocabulary, or unevidenced.
        """
        root = self.fixtures_root(connector)
        manifest_path = root / MANIFEST_NAME
        if not manifest_path.exists():
            raise ManifestError(f"{connector}: no {MANIFEST_NAME} at {manifest_path}")

        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ManifestError(f"{connector}: {MANIFEST_NAME} is not valid JSON — {exc}") from exc

        _validate_against_schema(connector, raw)

        entries = tuple(FixtureEntry(**entry) for entry in raw["fixtures"])
        declared = set(self.source_versions(connector))

        for entry in entries:
            if entry.source_version not in declared:
                raise UnknownSourceVersion(
                    f"{connector}: {entry.path} declares source_version={entry.source_version!r}, "
                    f"which the adapter does not declare. Declared: {sorted(declared)}. "
                    "Either the fixture is for a version we do not support, or the declaration "
                    "is missing one (#2516)."
                )
            _check_provenance(connector, entry)
            if not (root / entry.path).exists():
                raise ManifestError(f"{connector}: {MANIFEST_NAME} lists {entry.path}, which is not on disk")

        claimed = {entry.path.replace("\\", "/") for entry in entries}
        for found in sorted(root.rglob("*")):
            if found.is_dir() or found.name == MANIFEST_NAME:
                continue
            relative = found.relative_to(root).as_posix()
            if relative not in claimed:
                raise UnregisteredFixture(
                    f"{connector}: {relative} exists under {FIXTURES_DIRNAME}/ but no manifest entry "
                    "claims it. A fixture with no provenance is exactly what this manifest exists to "
                    "prevent — add an entry, or delete the file."
                )

        return Manifest(connector=connector, root=root, entries=entries)

    def load_fixture(self, connector: str, version_id: str, flow: str, name: str) -> bytes:
        """One fixture's bytes — replaces twenty hand-rolled ``read_bytes()`` idioms."""
        manifest = self.load_manifest(connector)
        for entry in manifest.entries:
            if entry.source_version == version_id and entry.flow == flow and entry.name == name:
                return (manifest.root / entry.path).read_bytes()

        available = sorted(e.name for e in manifest.entries if e.source_version == version_id and e.flow == flow)
        raise FixtureNotFound(
            f"{connector}: no {flow} fixture named {name!r} for version {version_id!r}. Available: {available}"
        )

    # ── cassette replay ───────────────────────────────────────

    def versioned_vcr(self, connector: str, version_id: str, **overrides: Any):
        """A ``vcr.VCR`` pointed at one version's ``fetch/`` directory.

        Generalises ``connectors/zoho/tests/test_client_vcr.py`` verbatim, including
        ``record_mode="none"`` — a missing interaction is a hard error and the test
        can never reach the network, which is the "without live systems" property
        the partner claim actually asserts.

        ``vcr`` is imported **lazily and deliberately**: ``vcrpy`` is dev-only
        (``requirements-dev.txt``) while ``connectors/base/`` is on the production
        import path, so a module-level import would leak a dev pin into production.
        ``import connectors.base.fixtures`` must succeed with ``requirements.txt``
        alone, and there is a test asserting exactly that.

        *overrides* exists because the defaults cannot be universal — Zoho filters
        an ``organization_id`` query parameter no other connector has.
        """
        import vcr

        settings: dict[str, Any] = {
            "cassette_library_dir": str(self.fixtures_root(connector) / version_id / "fetch"),
            "record_mode": "none",
            "match_on": ["method", "path"],
            "filter_headers": ["authorization"],
            "filter_post_data_parameters": ["client_id", "client_secret", "refresh_token"],
        }
        settings.update(overrides)
        return vcr.VCR(**settings)


__all__ = [
    "FLOWS",
    "PROVENANCES",
    "FixtureEntry",
    "FixtureError",
    "FixtureLibrary",
    "FixtureNotFound",
    "Manifest",
    "ManifestError",
    "UnknownSourceVersion",
    "UnregisteredFixture",
]
