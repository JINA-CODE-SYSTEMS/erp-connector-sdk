"""
The connector registry: one manifest per connector code.

Issue #30 — PRD F-CF-02; Issue #2671 — the registry holds manifests.

A :class:`ConnectorRegistry` holds one
:class:`~erp_connector_sdk.manifest.ConnectorManifest` per connector code and
resolves its slots lazily. A host makes one and registers each connector's
manifest with it; every surface that needs a connector's code asks the registry
instead of keeping a table of its own.

Usage::

    from erp_connector_sdk.manifest import ConnectorManifest
    from erp_connector_sdk.registry import ConnectorRegistry

    registry = ConnectorRegistry()
    registry.register(
        ConnectorManifest(
            code="acme",
            adapter="acme_connector.adapter.AcmeAdapter",
            normaliser="acme_connector.normaliser.AcmeNormaliser",
        )
    )

    adapter_cls = registry.get_adapter("acme")
    factory = registry.resolve("acme", "client_factory")

Rules (#2671):

* registering the *same* manifest twice is a no-op — a host's start-up may run
  more than once;
* registering a *different* manifest under a code already taken raises
  :class:`ManifestConflict`. It used to log and overwrite, which let one
  connector silently replace another's adapter;
* registration order does not matter: the registry is a map, and every read is
  sorted;
* ``register()`` takes a manifest and nothing else. The old
  ``register(code, adapter)`` signature was removed in #2671 slice 8 and is
  refused with a ``TypeError``.

What a host adds (#3965)
------------------------
This class knows the manifest's slots and nothing about any host. A host that
keeps more declarations per connector subclasses it and fills three hooks:

* :meth:`ConnectorRegistry._declared` — where a slot's value is declared, for a
  slot the host adds to :attr:`ConnectorRegistry.slot_names`;
* :meth:`ConnectorRegistry._registered` / :meth:`ConnectorRegistry._unregistered`
  — what else must learn that a connector arrived or left;
* :meth:`ConnectorRegistry._before_read` — a check the host owes before the
  registry is read.

There is no process-wide registry here: the host owns its instance.

#3965 — this module was ``connectors/base/registry.py``, which now re-exports
these names beside the platform's own registry.
"""

from __future__ import annotations

import contextlib
import importlib
import logging
import threading
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

from erp_connector_sdk.manifest import ERP, SLOTS, TRANSPORT, ConnectorManifest

if TYPE_CHECKING:
    from erp_connector_sdk.adapter import BaseERPAdapter

logger = logging.getLogger(__name__)


class ManifestConflict(ValueError):
    """Two different declarations were registered under one connector code."""


#: Sentinel for "resolved, and the slot is empty".
_EMPTY = object()


def import_dotted(dotted_path: str) -> Any:
    """Import ``'pkg.mod.attr'`` and return ``attr``."""
    module_path, _, attr = dotted_path.rpartition(".")
    if not module_path:
        raise ImportError(f"Invalid dotted path '{dotted_path}' — expected 'module.attr'.")
    module = importlib.import_module(module_path)
    try:
        return getattr(module, attr)
    except AttributeError:
        # A dotted path may name a submodule.
        return importlib.import_module(dotted_path)


class ConnectorRegistry:
    """
    A registry of :class:`ConnectorManifest` objects, keyed by code.

    Slots are dotted-path strings resolved lazily, once, under a lock, so every
    thread that resolves the same slot gets the same object.
    """

    def __init__(self) -> None:
        self._manifests: dict[str, ConnectorManifest] = {}
        self._aliases: dict[str, str] = {}
        self._resolved: dict[tuple[str, str], Any] = {}
        self._instances: dict[tuple[str, str], Any] = {}
        self._overrides: dict[tuple[str, str], Any] = {}
        self._lock = threading.RLock()

    # ── what a host may add ───────────────────────────────

    @property
    def slot_names(self) -> tuple[str, ...]:
        """Every slot this registry resolves: the manifest's, then any a host adds."""
        return SLOTS

    def _declared(self, manifest: ConnectorManifest, slot: str) -> Any:
        """What *manifest*'s connector declares in *slot*, or ``None``."""
        return getattr(manifest, slot)

    def _registered(self, manifest: ConnectorManifest) -> None:
        """Called once a new manifest is held, outside the lock."""

    def _unregistered(self, manifest: ConnectorManifest) -> None:
        """Called once a manifest has been removed, outside the lock."""

    def _before_read(self) -> None:
        """Called at the start of every read."""

    def _check_slot(self, slot: str) -> None:
        if slot not in self.slot_names:
            raise KeyError(f"'{slot}' is not a manifest slot")

    # ── registration ──────────────────────────────────────

    def register(self, manifest: ConnectorManifest, *args: Any, **kwargs: Any) -> ConnectorManifest:
        """Register *manifest*.

        Returns the manifest now held for the code. Anything but a single
        :class:`ConnectorManifest` — the removed ``register(code, adapter)`` form
        included — raises ``TypeError``.
        """
        if args or kwargs or not isinstance(manifest, ConnectorManifest):
            raise TypeError(
                f"register() takes exactly one ConnectorManifest, got {type(manifest).__name__}"
                + (" plus extra arguments" if args or kwargs else "")
                + ". The register(code, adapter) form was removed in #2671; build "
                "ConnectorManifest(code=..., adapter=...) and register that."
            )

        with self._lock:
            existing = self._manifests.get(manifest.code)
            if existing is not None:
                if existing == manifest:
                    return existing
                raise ManifestConflict(
                    f"Connector code '{manifest.code}' is already registered with a different manifest. "
                    "Two sub-apps cannot both own one code; unregister the first explicitly if a test "
                    "means to replace it."
                )
            for alias in manifest.aliases:
                owner = self._aliases.get(alias)
                if alias in self._manifests or (owner is not None and owner != manifest.code):
                    raise ManifestConflict(f"Alias '{alias}' of '{manifest.code}' is already taken.")
            self._manifests[manifest.code] = manifest
            for alias in manifest.aliases:
                self._aliases[alias] = manifest.code
            self._forget(manifest.code)
        self._registered(manifest)
        logger.debug("Registered connector: %s", manifest.code)
        return manifest

    def unregister(self, code: str) -> None:
        """Remove *code*. Intended for tests that register a fake connector."""
        with self._lock:
            manifest = self._manifests.pop(code, None)
            if manifest is None:
                return
            for alias in manifest.aliases:
                self._aliases.pop(alias, None)
            self._forget(code)
        self._unregistered(manifest)

    def _forget(self, code: str) -> None:
        for key in [k for k in self._resolved if k[0] == code]:
            self._resolved.pop(key, None)
        for key in [k for k in self._instances if k[0] == code]:
            self._instances.pop(key, None)

    # ── manifests ─────────────────────────────────────────

    def canonical_code(self, code: str | None) -> str | None:
        """*code* itself if registered, the code an alias names, else ``None``."""
        self._before_read()
        if not code:
            return None
        if code in self._manifests:
            return code
        return self._aliases.get(code)

    def get_manifest(self, code: str | None) -> ConnectorManifest | None:
        """The manifest for *code* (or for the code an alias names), or ``None``."""
        canonical = self.canonical_code(code)
        return self._manifests.get(canonical) if canonical else None

    def manifest(self, code: str) -> ConnectorManifest:
        """The manifest for *code*. Raises ``KeyError`` when there is none."""
        found = self.get_manifest(code)
        if found is None:
            available = ", ".join(sorted(self._manifests)) or "(none)"
            raise KeyError(f"No connector registered for '{code}'. Available: {available}")
        return found

    def manifests(self, *, kind: str | None = None, include_catalogue: bool = False) -> list[ConnectorManifest]:
        """Registered manifests sorted by code; catalogue-only entries only on request."""
        self._before_read()
        out = [
            m
            for m in self._manifests.values()
            if (include_catalogue or not m.catalogue_only) and (kind is None or m.kind == kind)
        ]
        return sorted(out, key=lambda m: m.code)

    def codes(self, *, kind: str | None = None, include_catalogue: bool = False) -> list[str]:
        return [m.code for m in self.manifests(kind=kind, include_catalogue=include_catalogue)]

    def erp_codes(self) -> list[str]:
        return self.codes(kind=ERP)

    def transport_codes(self) -> list[str]:
        return self.codes(kind=TRANSPORT)

    def codes_with(self, slot: str) -> list[str]:
        """Sorted codes whose connector declares *slot* (or a test overrides it)."""
        self._check_slot(slot)
        codes = {m.code for m in self.manifests() if self._declared(m, slot) is not None}
        codes |= {code for (code, s), value in self._overrides.items() if s == slot and value is not _EMPTY}
        codes -= {code for (code, s), value in self._overrides.items() if s == slot and value is _EMPTY}
        return sorted(codes)

    # ── slot resolution ───────────────────────────────────

    def resolve(self, code: str | None, slot: str) -> Any:
        """The object *code*'s connector names in *slot*; ``None`` if absent.

        Unknown codes and empty slots both answer ``None`` — "this connector does not
        do that" — so callers branch on the answer, never on the code.

        The module is imported once (``sys.modules`` holds it); the attribute is read
        on every call, exactly as the hand-kept ``importlib`` tables this replaces
        did, so the object answered is always the module's current one. Every thread
        therefore gets the same object, and a patched module attribute is honoured.
        """
        self._check_slot(slot)
        if self._overrides and code is not None and (code, slot) in self._overrides:
            overridden = self._overrides[(code, slot)]
            return None if overridden is _EMPTY else overridden
        manifest = self.get_manifest(code)
        if manifest is None:
            return None
        value = self._declared(manifest, slot)
        if value is None:
            return None
        if not isinstance(value, str):
            return value
        obj = import_dotted(value)
        if slot == "adapter":
            key = (manifest.code, slot)
            if self._resolved.get(key) is not obj:
                with self._lock:
                    self._resolved[key] = self._validate_adapter(value, obj)
        return obj

    def instance(self, code: str | None, slot: str) -> Any:
        """One shared instance of the class *code*'s *slot* names (stateless normalisers)."""
        if self._overrides and code is not None and (code, slot) in self._overrides:
            overridden = self._overrides[(code, slot)]
            return None if overridden is _EMPTY else overridden
        manifest = self.get_manifest(code)
        if manifest is None:
            return None
        key = (manifest.code, slot)
        found = self._instances.get(key)
        if found is not None:
            return found
        with self._lock:
            found = self._instances.get(key)
            if found is None:
                cls = self.resolve(manifest.code, slot)
                if cls is None:
                    return None
                found = cls()
                self._instances[key] = found
        return found

    def normaliser(self, code: str | None) -> Any:
        """The shared normaliser instance for *code*, or ``None``."""
        return self.instance(code, "normaliser")

    # ── adapters (the original surface) ───────────────────

    def get_adapter(self, connector_type: str) -> type[BaseERPAdapter]:
        """
        Return the adapter **class** for *connector_type*.

        Resolves lazy dotted-path strings on first access.

        Raises
        ------
        KeyError
            If no adapter is registered for *connector_type*.
        """
        self._before_read()
        manifest = self._manifests.get(connector_type)
        if manifest is None or manifest.adapter is None:
            available = ", ".join(self.registered_types) or "(none)"
            raise KeyError(f"No adapter registered for '{connector_type}'. Available: {available}")
        return self.resolve(connector_type, "adapter")

    @property
    def registered_types(self) -> list[str]:
        """Sorted list of every connector code that has an adapter."""
        self._before_read()
        return sorted(code for code, m in self._manifests.items() if m.adapter is not None)

    def is_registered(self, connector_type: str) -> bool:
        self._before_read()
        manifest = self._manifests.get(connector_type)
        return manifest is not None and manifest.adapter is not None

    # ── internals ─────────────────────────────────────────

    @staticmethod
    def _validate_adapter(dotted_path: str, cls: Any) -> type[BaseERPAdapter]:
        """An ``adapter`` slot must name a ``BaseERPAdapter`` subclass."""
        from erp_connector_sdk.adapter import BaseERPAdapter

        if not (isinstance(cls, type) and issubclass(cls, BaseERPAdapter)):
            raise TypeError(f"'{dotted_path}' is not a BaseERPAdapter subclass.")
        return cls

    def clear(self) -> None:
        """Remove all registrations.  Intended for testing only."""
        with self._lock:
            self._manifests.clear()
            self._aliases.clear()
            self._resolved.clear()
            self._instances.clear()
            self._overrides.clear()

    @contextlib.contextmanager
    def override(self, code: str, slot: str, value: Any) -> Iterator[None]:
        """Testing only: make *code*'s *slot* answer *value* for the duration of a ``with``.

        *value* is what callers receive — for ``normaliser`` that is the instance.
        ``None`` makes the slot read as empty. The previous answer is restored on exit,
        so overrides nest.
        """
        self._check_slot(slot)
        key = (code, slot)
        sentinel = object()
        with self._lock:
            previous = self._overrides.get(key, sentinel)
            self._overrides[key] = _EMPTY if value is None else value
        try:
            yield
        finally:
            with self._lock:
                if previous is sentinel:
                    self._overrides.pop(key, None)
                else:
                    self._overrides[key] = previous


__all__ = ["ConnectorRegistry", "ManifestConflict", "import_dotted"]
