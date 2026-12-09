"""Examples of the purchase side's shapes (0.10.0, 0.13.0), as JSON a connector's answer must match.

Each file is one shape, the way the wire carries it, with made-up values:

=================================  ==================================================
``purchase_bill``                  a purchase voucher with its header totals
``payment_with_payee_account``     a payment, and the bank account it was paid to
``payment_settling_two_bills``     a payment that settles two bills (0.13.0): one named
                                   by its id, one by the ERP's own reference
``payment_settling_nothing``       an advance: a payment that settles no bill (0.13.0)
``supplier_with_two_bank_accounts`` a supplier and the two accounts it is paid into
``tombstone``                      a purchase voucher cancelled in the ERP
``totals_reply``                   the answer to ``read_totals``: two suppliers' totals
=================================  ==================================================

:func:`example` builds the SDK's own object from one. A connector's tests compare
what the connector answers with these, field by field, and the SDK's own tests round
them through the wire.
"""

from __future__ import annotations

import json
from importlib import resources
from typing import Any

#: The name of each example, and what it is built into.
EXAMPLES: tuple[str, ...] = (
    "purchase_bill",
    "payment_with_payee_account",
    "payment_settling_two_bills",
    "payment_settling_nothing",
    "supplier_with_two_bank_accounts",
    "tombstone",
    "totals_reply",
)


def example_data(name: str) -> dict[str, Any]:
    """The JSON of the example *name*, as a dict."""
    if name not in EXAMPLES:
        raise LookupError(f"no example {name!r}; one of {', '.join(EXAMPLES)}")
    text = resources.files(__package__).joinpath(f"{name}.json").read_text(encoding="utf-8")
    data: dict[str, Any] = json.loads(text)
    return data


def example(name: str) -> Any:
    """The example *name* built into the SDK's own object: a typed record, a tombstone, or a totals answer."""
    from erp_connector_sdk.records import RecordTombstone, parse_record
    from erp_connector_sdk.wire import ReadTotalsResponse

    data = example_data(name)
    if name == "tombstone":
        return RecordTombstone.model_validate(data)
    if name == "totals_reply":
        return ReadTotalsResponse.model_validate(data)
    return parse_record(data)


__all__ = ["EXAMPLES", "example", "example_data"]
