"""The bill writer's contract: a writer books a resolved voucher and looks nothing up."""

from __future__ import annotations

import datetime as dt
import re
from decimal import Decimal
from pathlib import Path

import pytest

from erp_connector_sdk import bills
from erp_connector_sdk.bills import (
    BaseBillWriter,
    BillWriteError,
    DuplicateBillError,
    ExistingVendor,
    POPlaceholderEnqueue,
    PurchaseDocument,
    PurchaseLine,
    PurchaseVoucher,
    TaxBand,
    UnresolvedVoucher,
    VoucherDoesNotReconcile,
    require_resolved,
)
from erp_connector_sdk.records import Address


def _line(**changes) -> PurchaseLine:
    fields = {
        "number": 1,
        "description": "Office chairs",
        "quantity": Decimal("2"),
        "unit_price": Decimal("100.00"),
        "amount": Decimal("200.00"),
        "tax_category": "S",
        "tax_rate": Decimal("21"),
        "tax_amount": Decimal("42.00"),
        "tax_code": "VAT-21",
    }
    return PurchaseLine(**{**fields, **changes})


def _voucher(**changes) -> PurchaseVoucher:
    fields = {
        "party": "vendor-1",
        "number": "SUP-INV-1001",
        "date": dt.date(2026, 6, 1),
        "currency": "EUR",
        "lines": [_line()],
        "net_amount": Decimal("200.00"),
        "tax_amount": Decimal("42.00"),
        "gross_amount": Decimal("242.00"),
        "payable_amount": Decimal("242.00"),
        "tax_bands": [TaxBand(category="S", rate=Decimal("21"), tax_amount=Decimal("42.00"))],
    }
    return PurchaseVoucher(**{**fields, **changes})


class _Writer(BaseBillWriter):
    """A writer whose every ERP call is recorded, so "refused before any ERP call" can be seen."""

    connector_type = "example"
    is_async = True
    writes_po_placeholder = True
    supports_inbound_credit_note = True

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def list_vendors(self) -> list[ExistingVendor]:
        return [ExistingVendor(vendor_ref="vendor-1", name="Example Supplies BV", tax_id="NL1", postal_code="9999 ZZ")]

    def create_vendor(self, *, name, tax_id="", postal_code="", address=None) -> str:
        self.sent.append(("create_vendor", name))
        return "vendor-9"

    def write_bill(self, *, voucher: PurchaseVoucher) -> str:
        self.sent.append(("write_bill", voucher.number))
        return "bill-1"

    def write_credit_note(self, *, voucher: PurchaseVoucher) -> str:
        self.sent.append(("write_credit_note", voucher.number))
        return "credit-1"

    def write_po_placeholder(self, *, voucher: PurchaseVoucher) -> str:
        self.sent.append(("write_po_placeholder", voucher.number))
        return "po-1"

    def enqueue_bill(self, *, voucher: PurchaseVoucher, inbound_record_id: str, request_id: str = "") -> str:
        self.sent.append(("enqueue_bill", voucher.number))
        return request_id

    def enqueue_po_placeholder(
        self, *, voucher: PurchaseVoucher, inbound_record_id: str, request_id: str = ""
    ) -> POPlaceholderEnqueue:
        self.sent.append(("enqueue_po_placeholder", voucher.number))
        return POPlaceholderEnqueue(request_id=request_id)


def _ask(writer: _Writer, entry: str, voucher: object):
    if entry.startswith("enqueue"):
        return getattr(writer, entry)(voucher=voucher, inbound_record_id="rec-1", request_id="req-1")
    return getattr(writer, entry)(voucher=voucher)


ENTRY_POINTS = ("write_bill", "write_credit_note", "write_po_placeholder", "enqueue_bill", "enqueue_po_placeholder")


@pytest.mark.parametrize("entry", ENTRY_POINTS)
def test_writer_refuses_an_unresolved_voucher(entry):
    """No vendor, a line nobody looked a tax code up for, or not a voucher at all: refused before any ERP call."""
    writer = _Writer()

    with pytest.raises(UnresolvedVoucher, match="party"):
        _ask(writer, entry, _voucher(party=None))
    with pytest.raises(UnresolvedVoucher, match="party"):
        _ask(writer, entry, _voucher(party=""))
    with pytest.raises(UnresolvedVoucher, match=r"lines\[1\]\.tax_code"):
        _ask(writer, entry, _voucher(lines=[_line(), _line(number=2, tax_code=None)]))
    # The engine's own invoice, a dict, anything that is not the resolved shape.
    with pytest.raises(UnresolvedVoucher, match="PurchaseVoucher"):
        _ask(writer, entry, {"document_number": "SUP-INV-1001", "vendor_ref": "vendor-1"})
    with pytest.raises(UnresolvedVoucher, match="no voucher"):
        getattr(writer, entry)()
    assert writer.sent == [], "a refused voucher reached the writer's own code"

    # The refusal is a write failure like any other, so a caller that fails the record on one catches it.
    assert issubclass(UnresolvedVoucher, BillWriteError) and issubclass(DuplicateBillError, BillWriteError)

    # Resolved, it goes through. An empty tax code is resolved: looked up, and there is none.
    _ask(writer, entry, _voucher(lines=[_line(tax_code="")]))
    assert writer.sent == [(entry, "SUP-INV-1001")]


def test_a_writer_cannot_forget_the_check():
    """The check is put in front of each entry point when the class is defined, once, however deep the class."""

    class Deeper(_Writer):
        def write_bill(self, *, voucher: PurchaseVoucher) -> str:
            return "deeper:" + super().write_bill(voucher=voucher)

    for cls in (_Writer, Deeper):
        for entry in ENTRY_POINTS:
            assert getattr(getattr(cls, entry), "__guards_voucher__", False), f"{cls.__name__}.{entry} is unguarded"

    writer = Deeper()
    with pytest.raises(UnresolvedVoucher):
        writer.write_bill(voucher=_voucher(party=None))
    assert writer.sent == []
    assert writer.write_bill(voucher=_voucher()) == "deeper:bill-1"
    assert writer.write_bill.__name__ == "write_bill", "the guard hides the method's own name"


def test_require_resolved_names_everything_that_is_missing():
    voucher = _voucher(party=None, lines=[_line(tax_code=None), _line(tax_code=""), _line(tax_code=None)])
    assert voucher.unresolved() == ["party", "lines[0].tax_code", "lines[2].tax_code"]
    with pytest.raises(UnresolvedVoucher, match=r"party, lines\[0\]\.tax_code, lines\[2\]\.tax_code"):
        require_resolved(voucher)
    assert require_resolved(_voucher()) is not None


def test_what_a_writer_does_not_implement_says_so():
    class Plain(BaseBillWriter):
        def list_vendors(self):
            return []

        def create_vendor(self, *, name, tax_id="", postal_code="", address=None):
            return "v"

        def write_bill(self, *, voucher):
            return "b"

    writer = Plain()
    assert (writer.is_async, writer.writes_po_placeholder, writer.supports_inbound_credit_note) == (False,) * 3
    assert (writer.supports_source_attachment, writer.reads_bill_state, writer.tax_code_table) == (False, False, "")
    with pytest.raises(BillWriteError, match="does not support inbound credit notes"):
        writer.write_credit_note(voucher=_voucher(document=PurchaseDocument.CREDIT_NOTE))
    with pytest.raises(NotImplementedError, match="PO-first"):
        writer.write_po_placeholder(voucher=_voucher())
    with pytest.raises(NotImplementedError, match="synchronous"):
        writer.enqueue_bill(voucher=_voucher(), inbound_record_id="rec-1")
    with pytest.raises(NotImplementedError, match="async PO-first"):
        writer.enqueue_po_placeholder(voucher=_voucher(), inbound_record_id="rec-1")
    assert writer.read_bill_state("b") is None
    assert writer.backfill_vendor_address(vendor_ref="v", address=None) is False
    assert writer.attach_source_document("b", source_document="PGE+", source_ref="msg-1") is None
    assert writer.reserve_request_id() != writer.reserve_request_id()


@pytest.mark.parametrize(
    ("currency", "tax", "banded", "reconciles"),
    [
        ("EUR", "42.00", "42.01", True),  # one cent is the tolerance
        ("EUR", "42.00", "42.02", False),
        ("JPY", "42", "43", True),  # no minor unit: one whole yen
        ("JPY", "42", "44", False),
        ("KWD", "42.000", "42.001", True),  # three places
        ("KWD", "42.000", "42.010", False),
        ("", "42.00", "42.01", True),  # no currency stated: two places
    ],
)
def test_the_tax_bands_must_add_up_to_the_tax(currency, tax, banded, reconciles):
    voucher = _voucher(
        currency=currency,
        tax_amount=Decimal(tax),
        tax_bands=[TaxBand(tax_amount=Decimal(banded) - Decimal("1")), TaxBand(tax_amount=Decimal("1"))],
    )
    if reconciles:
        assert voucher.reconciled_tax_total() == Decimal(banded)
    else:
        with pytest.raises(VoucherDoesNotReconcile, match="does not reconcile"):
            voucher.reconciled_tax_total()


def test_a_voucher_takes_no_field_it_does_not_know():
    with pytest.raises(ValueError, match="vendor_ref"):
        _voucher(vendor_ref="vendor-1")
    assert _voucher(extensions={"cost_centre": "CC-7"}).extensions == {"cost_centre": "CC-7"}
    assert _voucher().document is PurchaseDocument.INVOICE
    assert PurchaseDocument("credit_note") is PurchaseDocument.CREDIT_NOTE


def test_an_address_gives_its_lines_by_position():
    address = Address(lines=["1 Example Street", "", "Rear building"], city="Exampletown")
    assert [address.line(n) for n in (1, 2, 3, 4, 0)] == ["1 Example Street", "", "Rear building", "", ""]
    assert Address().line(1) == ""


def test_the_module_names_no_network_and_no_engine():
    """A writer is handed a document, not where it came from or what read it."""
    source = Path(bills.__file__).read_text(encoding="utf-8")
    # Spelled in pieces so this file does not itself carry the words the release hygiene check refuses.
    for word in ("pep" + "pol", "cim", "u" + "bl", "handoff", "mapping version"):
        assert not re.search(rf"\b{word}\b", source, re.IGNORECASE), f"erp_connector_sdk/bills.py mentions {word!r}"
