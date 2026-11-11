"""#3964 — the base normaliser, the review-flag vocabulary and the money helpers live in the SDK.

Every ERP normaliser subclasses ``BaseNormaliser``, declares its ``ReviewFlag``s and
carries money through the helpers, so all three are connector contract. They came
from ``connectors/normalisation`` and ``core``; the old paths re-export for one
release. What must stay true:

* **Nothing forked.** Each moved name is one object under both paths, and the
  review-flag declaration registry is one registry whichever path registered.
* **The split of the review-flag module holds.** The connector's vocabulary is
  here; the flag the engine stamps itself and the building of review rows stayed
  in ``core``. The SDK declares no flag of its own.
* **The money helpers answer as they did.**

The cases that import the old paths are about this repository, not about the SDK.
They stay behind when the package is extracted (#3988).
"""

from __future__ import annotations

import ast
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path

from erp_connector_sdk import currency as sdk_currency
from erp_connector_sdk import money as sdk_money

MARKER_NAMES = (
    "REVERSE_CHARGE_MARKER_RE",
    "SELF_BILLING_MARKER_RE",
    "find_positive_marker",
    "has_marker",
    "has_positive_marker",
    "resolve_declared_flag",
)


# ── nothing forked ────────────────────────────────────────


def _probe_normaliser(code: str, **declared):
    """A stand-in for a connector's normaliser class: just what the registry reads."""
    return type(
        "ProbeNormaliser",
        (),
        {"CONNECTOR_CODE": code, "__module__": f"connectors.{code}.normaliser", **declared},
    )


_ORDER = r"""
import importlib, json, sys

first, second = sys.argv[1], sys.argv[2]
a = importlib.import_module(first)
b = importlib.import_module(second)
probe = type("P", (), {"CONNECTOR_CODE": "probe_order_3964", "__module__": "connectors.probe_order_3964.normaliser"})
a.register_declarations(probe)
print(json.dumps({
    "one_flag_class": a.ReviewFlag is b.ReviewFlag,
    "seen_by_the_other": b.registered_connector_codes() == ["probe_order_3964"],
    "same_class_back": b.declaration_for("probe_order_3964") is probe,
    "defined_in": a.ReviewFlag.__module__,
}))
"""


# ── the split of the review-flag module ───────────────────


def _imports_of(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
        elif isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
    return found


# ── the money helpers ─────────────────────────────────────


def test_money_helpers_answer_as_before():
    # Minor units: zero, two and three decimals, and the default for an unknown code.
    assert sdk_currency.currency_minor_units("JPY") == 0
    assert sdk_currency.currency_minor_units("aed") == 2
    assert sdk_currency.currency_minor_units(" omr ") == 3
    assert sdk_currency.currency_minor_units(None) == 2

    # A computed amount is rounded once, to the document currency's minor units, half up.
    assert sdk_money.computed_amount("10.5555", "JPY") == Decimal("11")
    assert sdk_money.computed_amount("10.5555", "AED") == Decimal("10.56")
    assert sdk_money.computed_amount("10.5555", "OMR") == Decimal("10.556")
    assert sdk_money.computed_amount("0.125", "AED") == Decimal("0.13")
    assert sdk_money.computed_amount("0.125", "AED", rounding=ROUND_HALF_EVEN) == Decimal("0.12")
    assert sdk_money.computed_amount("0.0005", "OMR") == Decimal("0.001")
    assert sdk_money.computed_amount("0.5", "JPY") == Decimal("1")
    # With no known currency nothing is guessed: the value is left as it was.
    assert sdk_money.computed_amount("10.5555", None) == Decimal("10.5555")
    assert sdk_money.computed_amount("10.5555", "  ") == Decimal("10.5555")

    # An amount the ERP gave is never rounded.
    assert sdk_money.money_text(Decimal("12.345")) == "12.345"
    assert sdk_money.money_text(12.345) == "12.345"
    assert sdk_money.money_text(10) == "10.00"
    assert sdk_money.money_text("10.5") == "10.50"
    assert sdk_money.money_text(Decimal("5.0000")) == "5.00"
    assert sdk_money.money_text(None) == "0.00"
    assert sdk_money.money_value("12.345") == 12.345
    assert sdk_money.opt_money_value("") is None
    assert sdk_money.opt_decimal(None) is None
    assert sdk_money.to_decimal("not a number") == Decimal(0)
    assert sdk_money.to_decimal(True) == Decimal(1)
    # A quantity is not money: two places, half even, as it always was.
    assert sdk_money.quantity_value("0.333") == 0.33
    assert sdk_money.quantity_value("0.125") == 0.12
