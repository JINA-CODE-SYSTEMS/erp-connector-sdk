"""Review flags: how a connector says "I could not derive this; a person must look".

Connector Standard rule 6: data that cannot be mapped or derived is *flagged,
never guessed*. A connector writes its flags into
``NormalisedInvoice.extensions`` under keys of its own, and declares them where
the knowledge lives, on its normaliser class:

* ``REVIEW_FLAGS`` - ``{extensions key: ReviewFlag}``, keyed by the key the
  connector writes. Each flag carries a plain-language line and a fix.
* ``EXTENSION_DATA_KEYS`` - the keys that are data, not flags.

HOW A HOST FINDS A CONNECTOR'S DECLARATION WITHOUT IMPORTING IT
───────────────────────────────────────────────────────────────
``BaseNormaliser.__init_subclass__`` calls :func:`register_declarations` with
the class, keyed by its ``CONNECTOR_CODE``. A host reads the declaration back
with :func:`declaration_for`, duck-typed, and never imports a connector. By the
time anything reads flags off a ``NormalisedInvoice``, the class that produced
it has been imported, so its declaration is registered by construction.

This module holds the vocabulary and the registry only. What is done with a
raised flag (which flags a host adds of its own, how they are shown) is the
host's business and lives with the host.

#3964 - moved here from ``core/cim/review_flags.py`` (#3146), which keeps the
review surface's half and re-exports these names.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class FlagLine:
    """A plain-language line and the fix that goes with it."""

    message: str
    resolution: str


@dataclass(frozen=True)
class ReviewFlag:
    """One connector-declared flag on ``NormalisedInvoice.extensions``.

    ``message`` says what did not happen, in plain language; ``resolution`` is
    what the ERP user can do about it. ``values`` gives a value-specific line for
    a flag whose value is a code (MYOB's contact-gap reasons), used as that
    document's detail. ``restates`` names a flag this one says again on the same
    documents; it is then folded into that flag's row, with this flag's own text
    as the document's detail, instead of counting one fact twice.
    """

    message: str
    resolution: str
    values: Mapping[str, FlagLine] = field(default_factory=dict)
    restates: str | None = None


# ── registration ─────────────────────────────────────────

#: ``CONNECTOR_CODE`` → the normaliser class that declares its flags. One dict for
#: the process, whichever import path a caller used.
_DECLARATIONS: dict[str, Any] = {}


def register_declarations(normaliser_cls: Any) -> None:
    """Record a normaliser class's flag declarations under its ``CONNECTOR_CODE``.

    Called from ``BaseNormaliser.__init_subclass__``. Only a connector's own
    ``connectors.<erp>.normaliser`` module registers, so a test that subclasses
    a real normaliser cannot replace that connector's declaration.
    """
    code = getattr(normaliser_cls, "CONNECTOR_CODE", None)
    module = str(getattr(normaliser_cls, "__module__", "") or "")
    if not isinstance(code, str) or not code:
        return
    if not (module.startswith("connectors.") and module.endswith(".normaliser")):
        return
    if ".tests." in module:
        return
    _DECLARATIONS[code] = normaliser_cls


def registered_connector_codes() -> list[str]:
    return sorted(_DECLARATIONS)


def declaration_for(connector_code: str | None) -> Any | None:
    """The normaliser class registered for ``connector_code``, or ``None``.

    The reader's half of the registry. A host reads ``REVIEW_FLAGS`` and
    ``EXTENSION_DATA_KEYS`` off what this returns, duck-typed.
    """
    return _DECLARATIONS.get(connector_code or "")


__all__ = [
    "FlagLine",
    "ReviewFlag",
    "declaration_for",
    "register_declarations",
    "registered_connector_codes",
]
