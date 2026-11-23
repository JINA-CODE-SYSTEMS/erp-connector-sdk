"""
Config-driven normalisation engine.

Every ERP connector contains a ``normaliser.py``.
Rather than many hand-written functions, each normaliser subclasses
``BaseNormaliser`` and declares a ``FIELD_MAP`` dict that describes
*where* data lives in the raw ERP JSON.  The engine does the rest.

Usage::

    from erp_connector_sdk.normaliser import BaseNormaliser

    class AcmeNormaliser(BaseNormaliser):
        CONNECTOR_CODE = "acme"
        FIELD_MAP = {
            "erp_document_id": "id",
            "header": {"number": "number", "issue_date": "date"},
            "lines_path": "lines",
            "line": {"description": "text", "amount": "amount"},
        }

    raw = {"id": "7", "number": "A-7", "date": "2026-06-01", "lines": [{"text": "Hours", "amount": "10.00"}]}
    normalised = AcmeNormaliser().normalise(raw)
    # → NormalisedInvoice: header {"number": "A-7", ...}, one line

Every ERP normaliser subclasses ``BaseNormaliser``, so it is part of the
connector contract.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, ClassVar

from erp_connector_sdk.invoice import NormalisedInvoice
from erp_connector_sdk.review_flags import ReviewFlag, register_declarations

# ════════════════════════════════════════════════════════════
# Path resolver
# ════════════════════════════════════════════════════════════


def resolve_path(data: Any, path: str, default: Any = None) -> Any:
    """
    Extract a value from a nested dict/list using a dot-separated path.

    Supports:
    - Dict keys:   ``"customer.displayName"``
    - List index:   ``"currency_id.1"``  → ``data["currency_id"][1]``
    - Nested mix:   ``"partner_id_data.country_id.1"``

    Returns *default* when any segment cannot be resolved.
    """
    if not path or data is None:
        return default

    current = data
    for part in path.split("."):
        if current is None:
            return default
        if isinstance(current, dict):
            current = current.get(part)
        elif isinstance(current, (list, tuple)):
            try:
                current = current[int(part)]
            except (ValueError, IndexError):
                return default
        else:
            return default

    return current if current is not None else default


# ════════════════════════════════════════════════════════════
# Block extractor
# ════════════════════════════════════════════════════════════


def extract_block(
    raw: dict,
    mapping: dict[str, Any],
    *,
    root: dict | None = None,
) -> dict[str, Any]:
    """
    Build a normalised dict from *raw* using *mapping*.

    Each entry in *mapping* is::

        "normalised_key": "dot.path.in.raw"                        # simple path
        "normalised_key": {"nested_key": "dot.path"}               # nested block
        "normalised_key": {"path": "dot.path", "default": "val"}   # path + default

    When a mapping value is a dict containing a
    ``"path"`` key, it is treated as a **field descriptor** with optional
    ``"default"`` fallback.  All other dicts are recursed as sub-blocks.

    When *root* is supplied, paths that start from the document root
    (e.g. ``"customer.email"``) are resolved against *root*, while
    relative paths resolve against *raw* (useful inside line loops).
    """
    result: dict[str, Any] = {}
    source = root if root is not None else raw

    for norm_key, raw_path in mapping.items():
        if isinstance(raw_path, dict) and "path" in raw_path:
            # A field descriptor: {"path": "...", "default": "..."}
            value = resolve_path(raw, raw_path["path"])
            if value is None and root is not None:
                value = resolve_path(root, raw_path["path"])
            if value is None:
                value = raw_path.get("default")
            result[norm_key] = value
        elif isinstance(raw_path, dict):
            # Nested sub-block (e.g. address)
            result[norm_key] = extract_block(raw, raw_path, root=source)
        else:
            # Try from the current scope first, fall back to root
            value = resolve_path(raw, raw_path)
            if value is None and root is not None:
                value = resolve_path(root, raw_path)
            result[norm_key] = value

    return result


# ════════════════════════════════════════════════════════════
# Base normaliser
# ════════════════════════════════════════════════════════════


class BaseNormaliser(ABC):
    """
    Config-driven normaliser base class.

    Subclass once per ERP.  Set ``CONNECTOR_CODE`` and ``FIELD_MAP``,
    and optionally override hook methods for ERPs with unusual structures.

    ``FIELD_MAP`` structure::

        {
            "erp_document_id":   "id",                # path to doc ID
            "erp_document_type": "status",             # path (or override hook)
            "header":            {"normKey": "raw.path", ...},
            "lines_path":        "salesInvoiceLines",  # where the list lives
            "line":              {"normKey": "raw.path", ...},
            "customer":          {"normKey": "raw.path", ...},
            "vendor":            {"normKey": "raw.path", ...},
            "vat_entries_path":  "vatEntries",
            "vat_entry":         {"normKey": "raw.path", ...},
            "payment_terms":     {"normKey": "raw.path", ...},
            "extensions":        {"normKey": "raw.path", ...},
            "raw_metadata":      {"normKey": "raw.path", ...},
        }
    """

    @property
    @abstractmethod
    def CONNECTOR_CODE(self) -> str:  # noqa: N802
        """Connector type code (e.g. ``'business_central'``)."""
        ...

    @property
    @abstractmethod
    def FIELD_MAP(self) -> dict[str, Any]:  # noqa: N802
        """Field mapping configuration for this ERP."""
        ...

    #: Top-level keys that identify this ERP's raw payload, for a host that is
    #: handed a pasted payload and must guess whose it is. Empty = never detected.
    PAYLOAD_MARKERS: tuple[str, ...] = ()
    #: The normaliser such a host falls back to when no marker matches. At most
    #: one normaliser sets it.
    PAYLOAD_DEFAULT: bool = False

    def adapt_sandbox_payload(self, raw: dict) -> dict:
        """Accept a looser, hand-pasted shape of this ERP's payload. Default: as is."""
        return raw

    # ── Main entry ────────────────────────────────────────

    def preprocess(self, raw: dict) -> dict:
        """Optional preprocessing hook — called before normalisation.

        Override in subclasses to unwrap envelopes, bridge field names,
        or expand relational IDs into nested dicts.
        """
        return raw

    def normalise(self, raw: dict) -> NormalisedInvoice:
        """Transform raw ERP JSON into a ``NormalisedInvoice``."""
        # Snapshot the untouched raw record BEFORE preprocess so adapter-side
        # hooks (resolve_company_context, for multi-company instances) read the same native
        # ERP field names the sandbox preview passes — preprocess can rename or
        # reassign top-level keys (e.g. the Odoo partner/company swap), so a
        # post-preprocess capture would corrupt the owning-company signal. Shallow
        # copy is enough: the company keys we surface are all top-level scalars.
        raw_source = dict(raw)
        raw = self.preprocess(raw)
        fm = self.FIELD_MAP

        # Lines
        lines_path = fm.get("lines_path", "")
        line_map = fm.get("line", {})
        raw_lines = resolve_path(raw, lines_path, []) if lines_path else []
        lines = [self.normalise_line(ln, line_map, raw) for ln in raw_lines]

        # VAT entries
        vat_path = fm.get("vat_entries_path", "")
        vat_map = fm.get("vat_entry", {})
        raw_vat = resolve_path(raw, vat_path, []) if vat_path else []
        vat_entries = [extract_block(ve, vat_map, root=raw) for ve in raw_vat]

        # Declared extensions + a sweep of undeclared custom-prefixed keys
        # (e.g. Odoo x_*/l10n_*) so the auto-mapper can see fields the
        # closed-world FIELD_MAP would otherwise silently drop.
        extensions = extract_block(raw, fm.get("extensions", {}))
        extensions.update(self._sweep_custom_extensions(raw, raw_lines))

        return NormalisedInvoice(
            source_connector=self.CONNECTOR_CODE,
            erp_document_id=str(resolve_path(raw, fm.get("erp_document_id", ""), "")),
            erp_document_type=self.resolve_document_type(raw),
            fetched_at=self.resolve_fetched_at(raw),
            header=extract_block(raw, fm.get("header", {})),
            lines=lines,
            customer=extract_block(raw, fm.get("customer", {})),
            vendor=extract_block(raw, fm.get("vendor", {})),
            vat_entries=vat_entries,
            company_info=extract_block(raw, fm.get("company_info", {})),
            currency=extract_block(raw, fm.get("currency", {})),
            payment_terms=extract_block(raw, fm.get("payment_terms", {})),
            extensions=extensions,
            related_documents=self.resolve_related_documents(raw),
            raw_metadata=extract_block(raw, fm.get("raw_metadata", {})),
            raw_source=raw_source,
        )

    #: Prefixes of an ERP's custom / localisation fields, set per connector
    #: (e.g. Odoo ``("x_", "l10n_")``, SAP B1 ``("U_",)``). One half of the
    #: custom-field contract (the other is the adapter's
    #: ``discover_extension_fields``):
    #:   - EMPTY (default) → blind sweep DISABLED; the connector hand-declares
    #:     every extension it wants in its FIELD_MAP.
    #:   - SET → undeclared keys with these prefixes are swept into ``extensions``.
    #: Generic-by-discovery: a vendor prefix ONLY, never a jurisdiction concept
    #: (no country-specific prefix hard-coded, no country branch). These prefixes MUST
    #: be the same universe the client widens its fetch to, or discovered values
    #: are fetched-but-not-swept (or swept-but-never-fetched).
    CUSTOM_FIELD_PREFIXES: tuple[str, ...] = ()

    #: Machine-readable answer to "can this ERP carry a user-defined custom
    #: field at all?", for a host's mapping-review screen.
    #:
    #: ``None`` (default) ⇒ derive it from ``CUSTOM_FIELD_PREFIXES``: a connector
    #: that declares prefixes can sweep custom fields, one that declares none
    #: cannot. Override with an explicit ``True`` when the connector supports
    #: custom fields by a route the prefix sweep doesn't model — Business
    #: Central classifies them by OData *namespace*, Deskera and Focus read a
    #: user-defined dimension/column list — otherwise those ERPs would read as
    #: "no custom-field support" and the screen would offer the wrong advice.
    #:
    #: Why this matters: ``CAPABILITIES.md`` already requires a custom-field
    #: *strategy*, but as prose. Without a machine-readable flag the review
    #: screen shows a declare-family gap identically for an ERP that could carry
    #: the value and one that never can — presenting the second customer a gap
    #: they have no way to close. With it, the screen can say "your ERP can't
    #: carry this — declare it as a constant instead".
    SUPPORTS_CUSTOM_FIELDS: bool | None = None

    #: The ``extensions`` keys this connector writes so that a PERSON
    #: sees them (flagged, never guessed), keyed by the key it
    #: already writes. Each carries a plain-language line and a fix; the mapping
    #: review lists them per flag, naming the documents. Copy for an
    #: ERP-specific flag lives here, in the connector; a flag the host stamps
    #: itself is declared by the host, not here.
    REVIEW_FLAGS: ClassVar[Mapping[str, ReviewFlag]] = {}

    #: The OPTIONAL rule-vocabulary facts this connector's
    #: normalised invoice can carry, by rule field name: ``item_classification``
    #: (a line commodity code, ``itemClassificationCode`` or an ``hs:`` item
    #: code) and ``buyer_reference`` (the buyer's own reference,
    #: ``header.buyerReference``). A host's rules screen shows a field this set
    #: lacks as disabled — "Your ERP doesn't send this" — rather than letting a
    #: user write a rule that can never match. Every other rule field is
    #: universal and needs no declaration.
    #:
    #: Coverage when the set was introduced (2026-10-03):
    #:
    #: =================  ===========================================  ===============================
    #: connector          item_classification (scheme)                 buyer_reference
    #: =================  ===========================================  ===============================
    #: business_central   Tariff No. (HS) — needs an extension          customerPurchaseOrderReference
    #: odoo               product hs_code / intrastat_code_id (HS)      ref (Customer Reference)
    #: oracle             hsCode / itemDff1 DFF (HS)                    — (no field)
    #: xero               — (no field)                                  Reference, markers removed
    #: quickbooks (+QBD)  — (no field)                                  customer Notes "BuyerRef: …"
    #: zoho_books         — (not mapped)                                reference_number
    #: netsuite           — (not mapped)                                otherRefNum
    #: csv_upload         — (no column)                                 buyer_reference column
    #: every other ERP    not declared (shown disabled)                 not declared (shown disabled)
    #: =================  ===========================================  ===============================
    RULE_FACTS: ClassVar[frozenset[str]] = frozenset()

    #: The ``extensions`` keys this connector writes that are DATA (an ERP id, a
    #: status, an auto-mapper sweep), not flags. Every non-dotted key a connector
    #: emits is one or the other, and a host can test that none is neither.
    EXTENSION_DATA_KEYS: ClassVar[frozenset[str]] = frozenset()

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        # A host reads a connector's flag declarations by its code, without
        # importing the connector.
        register_declarations(cls)

    @classmethod
    def supports_custom_fields(cls) -> bool:
        """Whether this connector can carry a user-defined custom field."""
        if cls.SUPPORTS_CUSTOM_FIELDS is not None:
            return cls.SUPPORTS_CUSTOM_FIELDS
        return bool(cls.CUSTOM_FIELD_PREFIXES)

    def _sweep_custom_extensions(self, raw: dict, raw_lines: list) -> dict[str, Any]:
        """Surface undeclared custom-prefixed keys into ``extensions``.

        Header keys land as ``header.<key>``, line keys as ``lines[i].<key>`` —
        a flat dotted-key shape a mapping step can resolve from a nested source
        path.

        This is **discovery surfacing only**: it makes a customer's custom
        fields *visible* to an auto-mapper. It does NOT itself populate a
        canonical field — to do that the connector or the host DECLARES a
        mapping (a FIELD_MAP ``extensions`` entry, or the host's own mapping
        configuration) whose source resolves the swept key.

        Invariant: the sweep keys ONLY on ERP-vendor prefixes
        (``CUSTOM_FIELD_PREFIXES``), never on a jurisdiction concept. What a
        swept field *means* (e.g. that it carries a country-specific flag) is
        assigned downstream, never here. Only fires when the connector declares
        ``CUSTOM_FIELD_PREFIXES``.
        """
        prefixes = self.CUSTOM_FIELD_PREFIXES
        if not prefixes:
            return {}
        swept: dict[str, Any] = {}
        for key, val in raw.items():
            if isinstance(key, str) and key.startswith(prefixes) and val is not None:
                swept[f"header.{key}"] = val
        for i, line in enumerate(raw_lines or []):
            if not isinstance(line, dict):
                continue
            for key, val in line.items():
                if isinstance(key, str) and key.startswith(prefixes) and val is not None:
                    swept[f"lines[{i}].{key}"] = val
        return swept

    # ── Hooks (override in subclass when needed) ──────────

    def normalise_line(
        self,
        line: dict,
        line_map: dict,
        root: dict,
    ) -> dict[str, Any]:
        """Extract one line item.  Override for custom line logic."""
        return extract_block(line, line_map, root=root)

    def resolve_document_type(self, raw: dict) -> str:
        """Resolve ERP document type.  Override for non-trivial mappings."""
        path = self.FIELD_MAP.get("erp_document_type", "")
        value = resolve_path(raw, path)
        return str(value) if value else "invoice"

    def resolve_fetched_at(self, raw: dict) -> datetime:
        """Return fetch timestamp.  Override to pull from raw data."""
        return datetime.now(UTC)

    def resolve_related_documents(self, raw: dict) -> list[dict[str, Any]]:
        """Linked documents (preceding invoice / PO / delivery note).

        A *list* of linked-document dicts can't be expressed as a FIELD_MAP
        ``extract_block`` (which yields a single dict), so a FIELD_MAP-driven
        ``preprocess`` hook stashes the list under the ``_related_documents``
        key and it lands on the canonical ``NormalisedInvoice.related_documents``
        (where a reference to an earlier invoice, e.g. the one a credit note
        corrects, belongs; the hand-built Xero normaliser does the same). Default: whatever ``preprocess`` stashed, else none.
        """
        docs = raw.get("_related_documents")
        return docs if isinstance(docs, list) else []
