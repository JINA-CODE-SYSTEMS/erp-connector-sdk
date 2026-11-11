"""
ISO 4217 currency minor-unit table — single source of truth.

Issue #695.

Most currencies use 2 decimal places (minor units). This module records the
exceptions the platform handles explicitly:

- 3-decimal Gulf currencies: KWD, BHD, OMR
- 0-decimal currencies: JPY, KRW, VND

Both the T2 financial validator (``core/validation/t2_financial.py``) and the
``decimal_format`` normalisation transform (``core/mapping/transforms.py``)
resolve precision/tolerance from this one table, so normalisation never
quantizes a 3-decimal amount down to 2dp *before* validation can see it — which
would silently truncate a KWD line/tax amount's third decimal.

Pure leaf module: stdlib only, no web framework, no pydantic — safe to import from the
dependency-light transforms library.

#3964 — moved here from ``core/currency.py``. A connector that computes an amount
its ERP never stated rounds it to the currency's minor units
(:mod:`erp_connector_sdk.money`), so the table is part of what a connector is
built on. ``core.currency`` re-exports the same objects.
"""

from __future__ import annotations

# ISO 4217 minor-unit overrides for currencies that differ from the 2-decimal default.
CURRENCY_MINOR_UNITS: dict[str, int] = {
    "JPY": 0,
    "KRW": 0,
    "VND": 0,
    "KWD": 3,
    "BHD": 3,
    "OMR": 3,
}

DEFAULT_MINOR_UNITS = 2


def currency_minor_units(currency_code: str | None) -> int:
    """Return the number of decimal places (minor units) for *currency_code*.

    Case-insensitive. Defaults to ``2`` for ``None`` or any code not listed in
    :data:`CURRENCY_MINOR_UNITS` (the ISO 4217 norm).
    """
    code = (currency_code or "").strip().upper()
    return CURRENCY_MINOR_UNITS.get(code, DEFAULT_MINOR_UNITS)
