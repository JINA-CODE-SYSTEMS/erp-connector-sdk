"""
Pydantic support types for the connector framework.

These types are used throughout ``BaseERPAdapter`` and by the hosts that call it.
They are *in-memory* value objects, not database models. A host that tracks a
connection's health in its database keeps its own enum for that; it coexists
with ``HealthStatus`` here.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field

# ── HealthStatus ──────────────────────────────────


class HealthStatusEnum(str, Enum):  # noqa: UP042 — str-mixin kept; StrEnum would change str()
    """Health-check result values."""

    HEALTHY = "healthy"
    DEGRADED = "degraded"
    DISCONNECTED = "disconnected"


class HealthStatus(BaseModel):
    """Result of a ``BaseERPAdapter.health_check()`` call."""

    status: HealthStatusEnum
    latency_ms: int = Field(..., ge=0, description="Round-trip latency of the health-check call")
    message: str = Field(default="", description="Human-readable status message")
    checked_at: datetime
    details: dict[str, Any] = Field(
        default_factory=dict,
        description="ERP-specific details (API version, rate-limit remaining, …)",
    )


# ── StatusPayload ─────────────────────────────────


class StatusPayload(BaseModel):
    """Delivery / submission status written back to the ERP."""

    status_code: str = Field(..., description="Machine-readable status (submitted, approved, rejected)")
    status_label: str = Field(default="", description="Human-readable label")
    status_detail: str = Field(default="", description="Additional detail from whoever received the document")
    # The field's name predates 0.4.0 and is kept: hosts and connectors set and read it.
    asp_reference_id: str = Field(default="", description="The receiving service's reference for the document")
    timestamp: datetime
    #: Where a person reads more about the status, when the host has a page for it (0.10.0). A
    #: connector writes it where its ERP has room, and an older connector ignores it.
    link: str = Field(default="", description="Where a person reads more, when the host has a page for it")


# ── ErrorPayload ──────────────────────────────────


class ErrorType(str, Enum):  # noqa: UP042 — str-mixin kept; StrEnum would change str(), which writers print
    """The error types an ERP write-back can carry.

    It must hold every error type a host stores: a host builds an
    ``ErrorPayload`` from a stored report's type, and a value missing here makes
    that payload unbuildable, so the report could never reach the ERP. The
    values are a host's stored values, so two of them keep the names the first
    host gave them.
    """

    VALIDATION_ERROR = "validation_error"
    MAPPING_ERROR = "mapping_error"
    MISSING_FIELD = "missing_field"
    ASP_REJECTION = "asp_rejection"
    PLAN_LIMIT = "plan_limit"
    SYSTEM_ERROR = "system_error"
    UNRECOGNISED_STATUS = "unrecognised_status"


class ErrorPayload(BaseModel):
    """Error details written back to the ERP."""

    error_type: ErrorType
    error_code: str = Field(default="", description="Machine-readable error code")
    error_message: str = Field(default="", description="Human-readable message")
    affected_fields: list[str] = Field(default_factory=list, description="Fields affected")
    suggested_resolution: str = Field(default="", description="Actionable fix guidance for ERP user")
    severity: str = Field(default="D5", description="Severity level D1 (critical) – D5 (info)")


# ── FieldMetadata ─────────────────────────────────
# Defined before EntityMetadata because it references FieldMetadata.


class FieldMetadata(BaseModel):
    """Schema descriptor for a single ERP entity field."""

    field_name: str
    caption: str = ""
    data_type: str = Field(
        default="string",
        description="string, decimal, integer, date, datetime, boolean, enum",
    )
    max_length: int | None = Field(default=None, description="Max length for string fields")
    is_required: bool = False
    is_extension: bool = False
    extension_publisher: str = ""
    enum_values: list[str] = Field(default_factory=list)


# ── EntityMetadata ────────────────────────────────


class EntityMetadata(BaseModel):
    """Descriptor for an ERP entity / table exposed via the connector."""

    entity_name: str = Field(..., description="ERP entity / table name (e.g. salesInvoiceHeaders)")
    entity_id: str = Field(default="", description="ERP-internal entity identifier (e.g. BC table 112)")
    display_name: str = ""
    standard_fields: list[FieldMetadata] = Field(default_factory=list)
    extension_fields: list[FieldMetadata] = Field(default_factory=list)
    record_count: int | None = Field(default=None, description="Approximate number of records")
    api_endpoint: str = ""
