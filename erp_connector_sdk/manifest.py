"""The connector manifest — one declaration of what a connector is and does (#2671).

A :class:`ConnectorManifest` is the single answer to "what does connector X
support". Each connector declares one, a host registers it
(:mod:`erp_connector_sdk.registry`), and every surface that needs to know
something about a connector reads the registry instead of keeping a table.

What belongs in a manifest (#3965)
----------------------------------
**Only what a connector can say knowing nothing about who hosts it**: no tenant,
no price list, no country, no URL of any platform. Whatever a host needs to know about
a connector beyond that (how it is sold, its routes, its sandbox, its
delivery hooks) is declared on the host's side, in a declaration of the host's
own keyed by the same code. A manifest refuses a field it does not have and says
so (``ConnectorManifest.__new__``), so a host's field cannot drift back in.

Shape
-----
A manifest holds three kinds of field:

* **identity** — ``code`` and ``kind`` (``erp`` for an ERP source held to the
  full Connector Development Standard, ``transport`` for a raw inbound channel
  such as a webhook or a file drop);
* **catalogue fields** — plain values describing the connector to people
  (``name``, ``vendor``, ``api_strategy``…);
* **slots** — *lazy dotted paths* to the connector's own code that implements
  one capability (``adapter``, ``normaliser``, ``client_factory``…). A slot is
  resolved on first use by
  :meth:`erp_connector_sdk.registry.ConnectorRegistry.resolve`, so declaring a
  manifest imports nothing: a connector's modules load only when it is actually
  used. A slot left ``None`` means "this connector does not do that".

Capabilities are deliberately **not** a manifest field. They stay on the
adapter's ``capabilities`` tuple, so each connector declares them exactly once.

The manifest is frozen. Two registrations of the same code must be identical or
the second one raises (:class:`erp_connector_sdk.registry.ManifestConflict`) —
silently overwriting was how one connector could replace another's adapter with
nothing but a debug line to show for it.

#3965 — this module was ``connectors/base/manifest.py``, which now re-exports
these names. The fields that describe a platform, not a connector, left it.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

#: ``kind`` values. An ``erp`` connector is an ERP source held to the full
#: Connector Development Standard; a ``transport`` is a raw inbound channel
#: (webhook, SFTP drop, CSV upload, the on-prem agent relay) that gets the
#: conformance baseline only.
ERP = "erp"
TRANSPORT = "transport"
KINDS = (ERP, TRANSPORT)

#: The lazy dotted-path slots, in declaration order. Every one of them is
#: ``None`` or a dotted path ``"package.module.attr"`` (or, for a manifest built
#: in a test, the object itself). What each must resolve to is pinned by
#: :data:`SLOT_CONTRACTS`. All of them name the connector's own code.
SLOTS: tuple[str, ...] = (
    "adapter",
    "normaliser",
    "client_factory",
    "simulated_client",
    "demo_credentials",
    "cred_schema",
    "bill_writer_factory",
    "deep_link",
    "webhook_receiver",
)

#: Every field a manifest has. Filled in below, once the class exists.
_FIELDS: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ConnectorManifest:
    """What one connector is and does. See the module docstring."""

    # ── identity ──────────────────────────────────────────────────────
    code: str
    kind: str = ERP

    # ── catalogue fields (plain values) ───────────────────────────────
    #: Display name, as a catalogue and a set-up wizard show it.
    name: str = ""
    #: Who makes the ERP.
    vendor: str = ""
    #: The under-the-hood transport and auth strategy names a catalogue publishes.
    api_strategy: str = ""
    auth_strategy: str = ""
    #: ``True`` for a catalogue entry with no code behind it (``sap``,
    #: ``workday`` …): known and listed, never provisioned.
    catalogue_only: bool = False
    #: Other codes that name the same connector on read paths (``qbo`` for
    #: ``quickbooks``). Never registered as codes of their own.
    aliases: tuple[str, ...] = ()
    #: The credential FORM shape: ``oauth`` / ``api_key`` /
    #: ``username_password`` / ``qwc``. Distinct from ``auth_strategy``.
    auth_kind: str | None = None
    #: Default requests-per-minute ceiling the ERP's API allows.
    default_rpm: int | None = None

    # ── lazy dotted-path slots ────────────────────────────────────────
    adapter: Any = None
    normaliser: Any = None
    client_factory: Any = None
    simulated_client: Any = None
    demo_credentials: Any = None
    cred_schema: Any = None
    bill_writer_factory: Any = None
    deep_link: Any = None
    webhook_receiver: Any = None

    def __new__(cls, *args: Any, **kwargs: Any) -> ConnectorManifest:
        # #3965 — a field a manifest does not have is refused in words, not with the
        # dataclass's bare "unexpected keyword argument". It is nearly always a field
        # that describes a host (how it is sold, a route, a sandbox, a delivery hook).
        unknown = sorted(set(kwargs) - _FIELDS)
        if unknown:
            raise TypeError(
                f"ConnectorManifest has no field {', '.join(repr(name) for name in unknown)}. "
                "A manifest declares only what a connector knows about itself: "
                f"{', '.join(sorted(_FIELDS))}. What a host needs to know about a connector "
                "(how it is sold, its routes, its sandbox, its delivery hooks) is declared "
                "on the host's side, in a declaration of the host's own keyed by the same code."
            )
        return super().__new__(cls)

    def __post_init__(self) -> None:
        if not self.code or self.code != self.code.strip().lower():
            raise ValueError(f"manifest code must be a non-empty lower-case slug, got {self.code!r}")
        if self.kind not in KINDS:
            raise ValueError(f"manifest {self.code!r}: kind must be one of {KINDS}, got {self.kind!r}")
        if self.catalogue_only and self.adapter is not None:
            raise ValueError(f"manifest {self.code!r}: a catalogue-only entry cannot declare an adapter")
        for slot in SLOTS:
            value = getattr(self, slot)
            if isinstance(value, str) and "." not in value:
                raise ValueError(f"manifest {self.code!r}: slot {slot!r} must be a dotted path, got {value!r}")

    def slots(self) -> dict[str, Any]:
        """The declared (non-``None``) slots, in :data:`SLOTS` order."""
        return {s: getattr(self, s) for s in SLOTS if getattr(self, s) is not None}

    def replace(self, **changes: Any) -> ConnectorManifest:
        """A copy with *changes* applied (frozen dataclasses cannot be mutated)."""
        return dataclasses.replace(self, **changes)


_FIELDS = frozenset(f.name for f in dataclasses.fields(ConnectorManifest))


def catalogue_entry(code: str, name: str, vendor: str = "", **fields: Any) -> ConnectorManifest:
    """A catalogue-only manifest: listed, never provisioned, no code behind it."""
    return ConnectorManifest(code=code, kind=ERP, name=name, vendor=vendor, catalogue_only=True, **fields)


# ── what each slot must resolve to ─────────────────────────────────────


def _is_adapter_class(obj: Any) -> bool:
    from erp_connector_sdk.adapter import BaseERPAdapter

    return isinstance(obj, type) and issubclass(obj, BaseERPAdapter)


def _is_normaliser_class(obj: Any) -> bool:
    from erp_connector_sdk.normaliser import BaseNormaliser

    return isinstance(obj, type) and issubclass(obj, BaseNormaliser)


def _is_webhook_receiver(obj: Any) -> bool:
    # By shape, not by class (#3965): the receiver class is still a host's (its
    # ``verify`` takes the host's connection record), so the SDK cannot name it.
    handshake = getattr(obj, "handshake", None)
    return (
        callable(getattr(obj, "verify", None))
        and callable(getattr(obj, "parse", None))
        and (handshake is None or callable(handshake))
    )


def _is_mapping(obj: Any) -> bool:
    return isinstance(obj, dict)


def _is_callable(obj: Any) -> bool:
    return callable(obj)


def _is_class(obj: Any) -> bool:
    return isinstance(obj, type)


#: Slot → (predicate, plain-language description of what it must be).
SLOT_CONTRACTS: dict[str, tuple[Callable[[Any], bool], str]] = {
    "adapter": (_is_adapter_class, "a BaseERPAdapter subclass"),
    "normaliser": (_is_normaliser_class, "a BaseNormaliser subclass"),
    "client_factory": (_is_callable, "a callable factory(credentials, tenant_connector_id=None)"),
    "simulated_client": (_is_class, "a class"),
    "demo_credentials": (_is_mapping, "a dict of demo credentials"),
    "cred_schema": (_is_mapping, "a credential-schema dict"),
    "bill_writer_factory": (_is_callable, "a callable building a bill writer"),
    "deep_link": (_is_callable, "a callable link(erp_bill_id, erp_base_url, record_kind) -> str | None"),
    "webhook_receiver": (_is_webhook_receiver, "a webhook receiver: an object with callable verify and parse"),
}

assert set(SLOT_CONTRACTS) == set(SLOTS), "every slot needs a contract"  # noqa: S101 - import-time invariant


__all__ = [
    "ERP",
    "KINDS",
    "SLOTS",
    "SLOT_CONTRACTS",
    "TRANSPORT",
    "ConnectorManifest",
    "catalogue_entry",
]
