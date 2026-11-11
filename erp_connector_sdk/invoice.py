"""
NormalisedInvoice — intermediate connector output format.

Issue #15: NormalisedInvoice schema.
PRD §7.5.

The NormalisedInvoice is the intermediate representation every connector
produces. It carries **raw ERP data** in a standardised shape — it is
**not yet CIM**. The Mapping Resolution Engine later transforms
NormalisedInvoice → CIM.

Key differences from CIM (PRD §7.5):
  • Preserves ERP field names — it's a structured dump, not a semantic mapping.
  • One ERP field may map to zero or many CIM fields (the mapping engine decides).
  • Extension fields are first-class citizens, not afterthoughts.
  • No validation is applied at this stage — that happens after CIM construction.

All dict/list fields default to empty per acceptance criteria.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, field_validator

# ── Known connector codes ──────────────────────────────────
# source_connector is validated against this set (AC-4).
#
# #2671 — the set is no longer typed here. It is FED: every connector manifest
# registered with ``connectors.base.registry`` (from each sub-app's
# ``AppConfig.ready()``, catalogue-only entries included) adds its code and its
# aliases through :func:`register_connector_codes`. This module stays free of
# the web framework and of ``connectors`` — it only holds what it is told — so the list of
# connectors has one home, and adding an ERP no longer means editing the kernel.
#
# The object is mutated in place and never rebound, so a module that imported
# the name keeps seeing the current set.

KNOWN_CONNECTOR_CODES: set[str] = set()
"""Every connector code the running process has registered (#2671)."""


def register_connector_codes(*codes: str) -> None:
    """Add *codes* to :data:`KNOWN_CONNECTOR_CODES`. Called by the connector registry."""
    KNOWN_CONNECTOR_CODES.update(code.strip().lower() for code in codes if code and code.strip())


def unregister_connector_codes(*codes: str) -> None:
    """Remove *codes* again — for a test that registers a connector only for its own duration."""
    KNOWN_CONNECTOR_CODES.difference_update(codes)


# ── NormalisedInvoice ──────────────────────────────────────


class NormalisedInvoice(BaseModel):
    """
    Intermediate connector output format.

    Issue #15 — PRD §7.5.
    Every ERP connector normalises raw API responses into this structure.
    The Mapping Resolution Engine then transforms NormalisedInvoice → CIM.

    All dict/list fields default to empty (AC-2).
    ``extensions`` is keyed by ``entity.field`` path (AC-3).
    ``source_connector`` is validated against known connector codes (AC-4).
    """

    # ── Identity / provenance ─────────────────────────────
    source_connector: str = Field(
        ...,
        min_length=1,
        description=(
            "Connector type code that produced this document "
            "(e.g. 'business_central'). Validated against known connector IDs."
        ),
    )

    erp_document_id: str = Field(
        ...,
        min_length=1,
        description="Native document ID in the ERP system",
    )

    erp_document_type: str = Field(
        ...,
        min_length=1,
        description="Document type from the ERP: invoice, credit_note, debit_note",
    )

    fetched_at: datetime = Field(
        ...,
        description="UTC timestamp when the data was fetched from the ERP",
    )

    # ── Raw entity buckets ────────────────────────────────
    header: dict[str, Any] = Field(
        default_factory=dict,
        description=("Raw header fields (standard + extensions). Key = ERP field path, value = raw value."),
    )

    lines: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Raw line items, each as a key-value dict",
    )

    customer: dict[str, Any] = Field(
        default_factory=dict,
        description="Raw customer / buyer entity fields",
    )

    vendor: dict[str, Any] = Field(
        default_factory=dict,
        description="Raw vendor / seller entity fields (usually from company info)",
    )

    vat_entries: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Raw VAT / tax entries associated with this document",
    )

    company_info: dict[str, Any] = Field(
        default_factory=dict,
        description="Raw company information fields",
    )

    currency: dict[str, Any] = Field(
        default_factory=dict,
        description="Currency details from ERP",
    )

    payment_terms: dict[str, Any] = Field(
        default_factory=dict,
        description="Payment terms entity from ERP",
    )

    # ── Extensions ────────────────────────────────────────
    extensions: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "All extension / custom fields discovered on any entity, "
            "keyed by 'entity.field' path (e.g. 'header.x_custom_field')."
        ),
    )

    # ── Attachments & related ─────────────────────────────
    attachments: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Raw attachment metadata from ERP (if available)",
    )

    related_documents: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Linked documents (PO, delivery note, preceding invoice)",
    )

    # ── ERP-specific metadata ─────────────────────────────
    raw_metadata: dict[str, Any] = Field(
        default_factory=dict,
        description=("ERP-specific metadata (e.g. BC '@odata.etag', Oracle 'links')"),
    )

    # ── Raw source record (adapter-side hooks) ────────────
    raw_source: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "The raw ERP record as fetched, BEFORE normalisation/preprocess — "
            "retained so adapter-side hooks that must read native ERP field names "
            "(notably resolve_company_context for F-MC-01/#252) get the same shape "
            "the sandbox preview passes, keeping sandbox == live. Populated centrally "
            "by BaseNormaliser.normalise; empty for hand-built NormalisedInvoices."
        ),
    )

    # ── Validators ────────────────────────────────────────

    @field_validator("source_connector")
    @classmethod
    def validate_source_connector(cls, v: str) -> str:
        """
        AC-4: Validate source_connector against known connector IDs.

        Accepts the canonical lowercase code (e.g. ``business_central``).
        Raises ``ValueError`` if the code is not in ``KNOWN_CONNECTOR_CODES`` (the
        codes the connector registry has fed in).
        """
        normalised = v.strip().lower()
        if not normalised:
            raise ValueError("source_connector is empty.")
        # #2671 — a process with no connector registry at all (the edge agent runs
        # this schema with no web framework) has nothing to check the code against; the
        # platform validates it again on receipt, where the registry is loaded.
        if KNOWN_CONNECTOR_CODES and normalised not in KNOWN_CONNECTOR_CODES:
            raise ValueError(f"Unknown connector code '{normalised}'. Must be one of: {sorted(KNOWN_CONNECTOR_CODES)}")
        return normalised

    @field_validator("erp_document_type")
    @classmethod
    def validate_erp_document_type(cls, v: str) -> str:
        """Normalise document type to lowercase."""
        return v.strip().lower()

    model_config = {
        "str_strip_whitespace": True,
        "json_schema_extra": {
            "title": "NormalisedInvoice",
            "description": (
                "Intermediate connector output format (PRD §7.5). Raw ERP data in a standardised shape — not yet CIM."
            ),
        },
    }
