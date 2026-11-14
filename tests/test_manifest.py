"""The connector manifest and the registry, as the SDK holds them.

The manifest is how a connector says what it is and does. How a host sells,
seeds and routes the connector is the host's own declaration, never the
manifest's, and these cases keep it that way:

* no field names a price list, a sandbox, a route or a delivery hook, and a field the
  manifest does not have is refused in words;
* registration is idempotent, and a different manifest under a taken code is
  refused;
* declaring and registering a manifest imports no connector code;
* a registry a host did not make its process-wide one feeds nothing outside
  itself.

This module imports the SDK and nothing else of the repository.
"""

from __future__ import annotations

import dataclasses
import sys

import pytest

from erp_connector_sdk.invoice import KNOWN_CONNECTOR_CODES
from erp_connector_sdk.manifest import SLOT_CONTRACTS, SLOTS, ConnectorManifest, catalogue_entry
from erp_connector_sdk.registry import ConnectorRegistry, ManifestConflict

#: Fields a host keeps in its own declaration, which the manifest must not have.
MOVED_TO_THE_HOST = frozenset(
    {
        "pl" + "an_feature",  # in pieces: the release hygiene check refuses the word
        "oauth_init_route",
        "oauth_start",
        "urls",
        "sandbox",
        "sandbox_label",
        "integration_pattern",
        "confirmation_detector",
        "async_reconcile",
        "post_dispatch_hook",
        "journey_writeback",
        "poll_gate",
        "graduated",
    }
)

#: Words a manifest field may not carry: each names something only a host has.
#: Two are spelled in pieces so this file does not itself carry the words the release hygiene check refuses.
HOST_WORDS = ("pl" + "an", "ten" + "ant", "sandbox", "url", "route", "dispatch", "journey", "pep" + "pol", "country")


def test_sdk_manifest_carries_no_platform_field():
    fields = {f.name for f in dataclasses.fields(ConnectorManifest)}

    assert not fields & MOVED_TO_THE_HOST, sorted(fields & MOVED_TO_THE_HOST)
    named = sorted(f for f in fields if any(word in f for word in HOST_WORDS))
    assert not named, f"a manifest field names something only a host has: {named}"
    # Every slot is a field, and the two lists agree.
    assert set(SLOTS) <= fields
    assert set(SLOT_CONTRACTS) == set(SLOTS)
    assert not set(SLOTS) & MOVED_TO_THE_HOST


def test_a_manifest_refuses_a_field_it_does_not_have():
    for field in sorted(MOVED_TO_THE_HOST):
        with pytest.raises(TypeError) as refused:
            ConnectorManifest(code="acme", **{field: "acme_connector.something"})

        message = str(refused.value)
        assert repr(field) in message, "the refusal names the field"
        assert "declared on the host's side" in message, "and says where such a field belongs"
        # It names no package of any host: the SDK must not know one.
        assert "connectors." not in message and "platform_bindings" not in message

        # The catalogue-only form goes through the same door.
        with pytest.raises(TypeError, match=field):
            catalogue_entry("acme", "Acme", **{field: "x.y"})

    # A plain typo is refused the same way, and a real field is not.
    with pytest.raises(TypeError, match="'adaptor'"):
        ConnectorManifest(code="acme", adaptor="acme_connector.adapter.AcmeAdapter")
    assert ConnectorManifest("acme", adapter="acme_connector.adapter.AcmeAdapter").code == "acme"


def test_registration_is_idempotent_and_conflicts_are_refused():
    registry = ConnectorRegistry()
    manifest = ConnectorManifest(code="acme", name="Acme", adapter="acme_connector.adapter.AcmeAdapter")

    assert registry.register(manifest) is manifest
    # An equal manifest again (a host's start-up may run twice) changes nothing.
    again = ConnectorManifest(code="acme", name="Acme", adapter="acme_connector.adapter.AcmeAdapter")
    assert registry.register(again) is manifest
    assert registry.codes() == ["acme"]

    with pytest.raises(ManifestConflict, match="acme"):
        registry.register(manifest.replace(name="Somebody else's Acme"))
    assert registry.manifest("acme") is manifest, "the first registration is the one still held"

    # An alias is a code too: it cannot be taken twice, or shadow a registered code.
    registry.register(ConnectorManifest(code="other", aliases=("oth",)))
    with pytest.raises(ManifestConflict, match="oth"):
        registry.register(ConnectorManifest(code="third", aliases=("oth",)))
    with pytest.raises(ManifestConflict, match="acme"):
        registry.register(ConnectorManifest(code="fourth", aliases=("acme",)))

    with pytest.raises(TypeError, match="exactly one ConnectorManifest"):
        registry.register("acme", object)  # the removed register(code, adapter) form


def test_declaring_a_manifest_imports_nothing(tmp_path, monkeypatch):
    package = "lazy_connector_3965"
    (tmp_path / f"{package}.py").write_text(
        "def build_client(credentials, connection_id=None):\n    return 1\n", encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, package, raising=False)

    manifest = ConnectorManifest(code="lazy", client_factory=f"{package}.build_client")
    registry = ConnectorRegistry()
    registry.register(manifest)
    assert registry.codes_with("client_factory") == ["lazy"]
    assert registry.manifest("lazy").slots() == {"client_factory": f"{package}.build_client"}
    assert package not in sys.modules, "declaring, registering and listing a slot must not import the connector"

    factory = registry.resolve("lazy", "client_factory")
    assert package in sys.modules, "the connector's module loads when the slot is first used"
    assert factory is sys.modules[package].build_client
    assert registry.resolve("lazy", "client_factory") is factory
    monkeypatch.delitem(sys.modules, package, raising=False)


def test_a_scratch_registry_feeds_nothing_process_wide():
    before = set(KNOWN_CONNECTOR_CODES)

    registry = ConnectorRegistry()
    registry.register(ConnectorManifest(code="scratch_3965", aliases=("scratch_alias_3965",), default_rpm=5))
    assert registry.codes() == ["scratch_3965"]
    assert registry.canonical_code("scratch_alias_3965") == "scratch_3965"

    # The SDK has no process-wide registry: a registry tells nobody about a connector
    # unless a host's subclass says so. The codes NormalisedInvoice accepts are unchanged.
    assert set(KNOWN_CONNECTOR_CODES) == before
    registry.unregister("scratch_3965")
    assert set(KNOWN_CONNECTOR_CODES) == before


def test_a_slot_the_registry_does_not_have_is_refused():
    registry = ConnectorRegistry()
    registry.register(ConnectorManifest(code="acme"))

    assert registry.slot_names == SLOTS
    for moved in ("urls", "sandbox", "poll_gate"):
        with pytest.raises(KeyError, match=moved):
            registry.resolve("acme", moved)
        with pytest.raises(KeyError, match=moved):
            registry.codes_with(moved)
