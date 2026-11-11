"""Money in a normaliser: carried at the ERP's own precision, never at a fixed 2 dp (#3477).

A connector used to round every amount to two places before mapping, so a 3-minor-unit
document (OMR, BHD, KWD: the Baisa / fils) lost its third decimal before the CIM or T2
ever saw it. Precision is applied once, centrally, by ``decimal_format(currency=...)``
(#2902), which knows the document currency. So a normaliser does two things only:

* An amount the ERP **gave** is emitted unrounded: :func:`money_value` (a float, for
  the normalisers whose contract is a float) or :func:`money_text` (a string). Neither
  rounds. ``money_text`` pads a value with fewer than two decimals to two, which is
  lossless and keeps a 2-decimal document's strings exactly as they were.
* An amount the connector **computes** that the ERP never stated (a line tax from
  ``net x rate``, an allowance from a percentage) goes through
  :func:`computed_amount`. The ERP would have rounded it to the currency's minor units
  (ISO 4217, :mod:`erp_connector_sdk.currency`), so this does too; that is three places for OMR and two
  for AED. With no known currency it is left unrounded. Rounding a computed line
  amount once, here, is what keeps a document's totals equal to the sum of its lines.

Sums and differences of ERP amounts are exact in ``Decimal`` and need no rounding, so
every accumulator here is a ``Decimal`` built through :func:`to_decimal`, never a float:
a float sum of 0.1 and 0.2 is 0.30000000000000004, which the old 2-dp rounding hid.

Nothing here names a country. The minor-unit table is a currency fact, not a
jurisdiction one (Standard §9).

#3964 — moved here from ``connectors/normalisation/money.py``, which re-exports the
same functions.
"""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from erp_connector_sdk.currency import currency_minor_units

_TWO_DP_EXPONENT = -2
_CENTS = Decimal("0.01")


def to_decimal(value: Any) -> Decimal:
    """The exact ``Decimal`` of an ERP amount; ``None`` / ``""`` / unparsable is 0.

    A float goes through ``str`` first, so ``12.345`` is ``Decimal("12.345")``, not the
    binary expansion ``12.3449999...``.
    """
    if value is None or value == "":
        return Decimal(0)
    if isinstance(value, Decimal):
        return value if value.is_finite() else Decimal(0)
    if isinstance(value, bool):
        return Decimal(int(value))
    try:
        result = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return Decimal(0)
    return result if result.is_finite() else Decimal(0)


def opt_decimal(value: Any) -> Decimal | None:
    """:func:`to_decimal`, but ``None`` / ``""`` stay ``None``."""
    if value is None or value == "":
        return None
    return to_decimal(value)


def money_text(value: Any) -> str:
    """An amount as text, never rounded; at least two decimals.

    ``10`` is ``"10.00"`` and ``10.5`` is ``"10.50"`` (lossless padding, so a
    2-decimal document reads exactly as it did under a two-place format), while ``12.345``
    stays ``"12.345"``.
    """
    d = to_decimal(value)
    exponent = d.as_tuple().exponent
    if isinstance(exponent, int) and exponent >= _TWO_DP_EXPONENT:
        return format(d.quantize(_CENTS), "f")
    # More than two places: drop only trailing zeros beyond the second, never a digit.
    trimmed = d.normalize()
    t_exp = trimmed.as_tuple().exponent
    if isinstance(t_exp, int) and t_exp >= _TWO_DP_EXPONENT:
        return format(trimmed.quantize(_CENTS), "f")
    return format(trimmed, "f")


def money_value(value: Any) -> float:
    """An amount as a float, never rounded (for normalisers whose contract is a float)."""
    return float(to_decimal(value))


def opt_money_value(value: Any) -> float | None:
    """:func:`money_value`, but a missing amount stays ``None``."""
    return None if value is None or value == "" else money_value(value)


def computed_amount(value: Any, currency: str | None, *, rounding: str = ROUND_HALF_UP) -> Decimal:
    """An amount the connector computed, at the document currency's minor units.

    Only for a value the ERP never stated (``net x rate``, a percentage allowance).
    ``currency`` is the document's ISO 4217 code; when it is unknown the value is
    returned unrounded rather than at a guessed precision.
    """
    d = to_decimal(value)
    code = (currency or "").strip()
    if not code:
        return d
    return d.quantize(Decimal(10) ** -currency_minor_units(code), rounding=rounding)


#: A quantity is not money, so #3477 does not change how one is carried. Three
#: normalisers (Xero, FreshBooks, Wave) have always emitted the line quantity at
#: two places through their money helper; :func:`quantity_value` keeps exactly
#: that, half-even as ``Decimal.quantize`` was, so UAE output stays byte-identical
#: (``jurisdictions/tests/test_parity_ae.py``, ``xero/32_fractional_quantities``:
#: 0.333 units stays 0.33). Whether a quantity should keep its own precision is a
#: separate question, and changing it would change AE documents.
_QUANTITY_STEP = Decimal("0.01")


def quantity_value(value: Any) -> float:
    """A line quantity as these normalisers have always emitted it: two places, half-even."""
    return float(to_decimal(value).quantize(_QUANTITY_STEP, rounding=ROUND_HALF_EVEN))
