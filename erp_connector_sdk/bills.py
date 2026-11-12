"""Writing a received purchase document into an ERP (#3976).

Every other part of the contract reads from an ERP. This is the one that writes
a document the business *received*: a supplier's invoice or credit note, booked
into the buyer's ERP as a vendor bill (or, where the ERP has no draft bill, as a
purchase order the accountant later bills).

THE RULE: a writer is handed a :class:`PurchaseVoucher` that is already
**resolved**, and does no resolving of its own.

* ``party`` is the ERP's own id for the vendor. Finding that vendor, or deciding
  to create one, is the caller's work; the writer only lists what exists
  (:meth:`BaseBillWriter.list_vendors`) and creates what it is told to.
* Each line's ``tax_code`` is the ERP's own code for that line, looked up by the
  caller in the table the writer names (:attr:`BaseBillWriter.tax_code_table`).
  An empty string says the caller looked and has none: the line is booked
  without one, for the accountant to apply. ``None`` says nobody looked, and a
  voucher in that state is refused before any ERP call
  (:class:`UnresolvedVoucher`).

Why this is not a ``VoucherRecord``
-----------------------------------
:class:`~erp_connector_sdk.records.VoucherRecord` is a *posted* transaction and
carries balanced ledger postings. A received bill is not posted yet: the ERP
makes the postings when it books it. A purchase voucher is the same document
one step earlier, in the same words (``party``, ``number``, ``date``,
``lines``, ``tax_code``), built from the same parts.

Nothing here names a country, a tax regime or the network a document arrived
by. The id a document was received under is its ``source_ref``.
"""

from __future__ import annotations

import abc
import datetime as _dt
import functools
import uuid
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from erp_connector_sdk.currency import currency_minor_units
from erp_connector_sdk.records import Address

#: What :meth:`BaseBillWriter.read_bill_state` may report about a bill this
#: writer booked earlier. ``"confirmed"``: the buyer's accountant posted or
#: approved it. ``"cancelled"``: it was deleted, voided or rejected before it was
#: ever posted. Anything the writer cannot tell is ``None``, never a guess.
BillState = Literal["confirmed", "cancelled"]


class BillWriteError(RuntimeError):
    """A purchase document could not be written to the ERP (terminal unless noted)."""


class DuplicateBillError(BillWriteError):
    """The ERP already holds a document with this number from this vendor."""


class UnresolvedVoucher(BillWriteError):
    """A writer was handed a voucher with no vendor, or with a line nobody looked a tax code up for."""


class VoucherDoesNotReconcile(ValueError):
    """A voucher's tax bands do not add up to its tax amount, to the currency's minor unit."""


# ── what a writer is handed ──────────────────────────────


class PurchaseDocument(str, Enum):  # noqa: UP042 — str-mixin, like the SDK's other enums: it dumps as its value
    """What the supplier sent."""

    INVOICE = "invoice"
    CREDIT_NOTE = "credit_note"
    DEBIT_NOTE = "debit_note"


class _Part(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PurchaseLine(_Part):
    """One line of what was bought."""

    number: int | None = None
    description: str = ""
    quantity: Decimal
    unit: str = ""
    unit_price: Decimal
    amount: Decimal = Field(..., description="The line's net amount, before tax")
    tax_category: str = Field(default="", description="The category the document itself states for this line")
    tax_rate: Decimal | None = Field(default=None, description="Percent: 5 means five percent")
    tax_amount: Decimal | None = None
    tax_code: str | None = Field(
        default=None,
        description="The ERP's own tax code for this line. Empty: looked up, none known. None: nobody looked",
    )
    extensions: dict[str, Any] = Field(default_factory=dict)


class TaxBand(_Part):
    """One category and rate's share of the document's tax."""

    category: str = ""
    rate: Decimal | None = None
    taxable_amount: Decimal | None = None
    tax_amount: Decimal | None = None


class PurchaseVoucher(BaseModel):
    """A received purchase document, resolved for one ERP and ready to be booked."""

    model_config = ConfigDict(extra="forbid")

    document: PurchaseDocument = PurchaseDocument.INVOICE
    source_ref: str = Field(default="", description="The id the document was received under")
    clearance_ref: str = Field(default="", description="The id a tax authority cleared it under, where one did")

    party: str | None = Field(default=None, description="The ERP's own id for the vendor. None: not resolved")
    party_name: str = ""
    party_tax_id: str = ""
    party_address: Address | None = None
    buyer_name: str = ""

    number: str = Field(default="", description="The supplier's own number for the document")
    date: _dt.date
    due_date: _dt.date | None = None
    currency: str = ""
    exchange_rate: Decimal | None = None
    narration: str | None = None
    corrects: str | None = Field(default=None, description="The number of the document this one corrects")
    reason_code: str | None = Field(default=None, description="Why a credit note was raised, as the document states")
    order_ref: str | None = Field(default=None, description="The buyer's purchase order the supplier quoted")

    payment_terms: str | None = None
    payment_ref: str | None = Field(default=None, description="The reference the supplier asks to be paid under")
    payee_account: str | None = None
    payee_name: str | None = None
    payee_institution: str | None = None

    delivery_ref: str | None = None
    delivery_name: str | None = None
    delivery_date: _dt.date | None = None
    delivery_address: Address | None = None

    lines: list[PurchaseLine] = Field(default_factory=list)

    net_amount: Decimal = Field(..., description="Before tax, after document-level allowances and charges")
    tax_amount: Decimal = Decimal(0)
    gross_amount: Decimal = Field(..., description="Net plus tax: the whole liability")
    payable_amount: Decimal = Field(..., description="What is still to be paid")
    allowance_total: Decimal = Field(default=Decimal(0), description="Document-level allowances, as one amount")
    charge_total: Decimal = Field(default=Decimal(0), description="Document-level charges, as one amount")
    tax_bands: list[TaxBand] = Field(default_factory=list)

    extensions: dict[str, Any] = Field(
        default_factory=dict, description="Fields the shape does not know: carried, never dropped"
    )

    def unresolved(self) -> list[str]:
        """What still has to be resolved before a writer may take this voucher. Empty when nothing."""
        missing = []
        if not self.party:
            missing.append("party")
        missing.extend(f"lines[{index}].tax_code" for index, line in enumerate(self.lines) if line.tax_code is None)
        return missing

    def tolerance(self) -> Decimal:
        """One minor unit of the voucher's currency: how far two of its totals may differ."""
        return Decimal(1).scaleb(-currency_minor_units(self.currency or None))

    def reconciled_tax_total(self) -> Decimal:
        """The sum of the tax bands, refused when it is not the voucher's tax amount.

        What a writer books as the document's tax when its ERP wants one total.
        Raises :class:`VoucherDoesNotReconcile` when the two differ by more than
        one minor unit of the currency, so a document whose total would drift
        from what the supplier is owed is never booked.
        """
        banded = sum((band.tax_amount or Decimal(0) for band in self.tax_bands), Decimal(0))
        tolerance = self.tolerance()
        if abs(banded - self.tax_amount) > tolerance:
            raise VoucherDoesNotReconcile(
                f"inbound tax does not reconcile: the tax bands add up to {banded}, the document's "
                f"tax amount is {self.tax_amount} (tolerance {tolerance} for {self.currency}); "
                f"refusing to book a document whose total would drift from what is owed."
            )
        return banded


def require_resolved(voucher: object) -> PurchaseVoucher:
    """*voucher*, or a refusal: a writer takes a resolved :class:`PurchaseVoucher` and nothing else."""
    if not isinstance(voucher, PurchaseVoucher):
        raise UnresolvedVoucher(
            f"a bill writer takes a resolved PurchaseVoucher, not {type(voucher).__name__}: resolve the document first."
        )
    missing = voucher.unresolved()
    if missing:
        raise UnresolvedVoucher(
            f"voucher {voucher.number or voucher.source_ref!r} is not resolved: {', '.join(missing)}. "
            "A writer books what it is handed and looks nothing up."
        )
    return voucher


# ── what a writer answers ────────────────────────────────

#: What a received document lands in the ERP as. A writer that sets
#: ``writes_po_placeholder`` lands an invoice as a purchase order; a credit note
#: lands as a vendor credit; anything else is a bill. A caller records which, so
#: that a link to the record opens the right screen: an id opened as the wrong
#: kind is "not found".
RECORD_PURCHASE_ORDER = "po-placeholder"
RECORD_BILL = "bill"
RECORD_VENDOR_CREDIT = "vendorcredit"
RECORD_KINDS: tuple[str, ...] = (RECORD_PURCHASE_ORDER, RECORD_BILL, RECORD_VENDOR_CREDIT)


@dataclass(frozen=True)
class ExistingVendor:
    """One vendor already in the ERP, as far as finding the right one needs."""

    vendor_ref: str
    name: str
    tax_id: str = ""
    postal_code: str = ""


@dataclass(frozen=True)
class POPlaceholderEnqueue:
    """What :meth:`BaseBillWriter.enqueue_po_placeholder` answers. Exactly one field is set.

    * ``request_id``: a fresh purchase order was queued for the ERP's own agent
      to pick up. The caller waits for the agent's answer.
    * ``existing_po_id``: a purchase order for this vendor and document number
      was already there, so nothing was queued. This is the guard against a
      second purchase order.
    """

    request_id: str = ""
    existing_po_id: str = ""


# ── the writer ───────────────────────────────────────────

#: The entry points that book a voucher. Each is guarded on every subclass.
_VOUCHER_ENTRY_POINTS = (
    "write_bill",
    "write_credit_note",
    "write_po_placeholder",
    "enqueue_bill",
    "enqueue_po_placeholder",
)


def _guarded(method: Any) -> Any:
    @functools.wraps(method)
    def entry(self: Any, *args: Any, **kwargs: Any) -> Any:
        if "voucher" in kwargs:
            require_resolved(kwargs["voucher"])
        elif args:
            require_resolved(args[0])
        else:
            raise UnresolvedVoucher(f"{type(self).__name__}.{method.__name__} was called with no voucher.")
        return method(self, *args, **kwargs)

    entry.__guards_voucher__ = True  # type: ignore[attr-defined]
    return entry


class BaseBillWriter(abc.ABC):
    """What a connector implements to book received purchase documents into its ERP.

    A writer owns three things and nothing else: listing the ERP's vendors,
    creating one, and building and sending the document. Which vendor a
    document belongs to, which tax code a line takes, when to write and what
    to do with the answer are the caller's.

    Every method that books a voucher refuses one that is not resolved before
    the writer's own code runs. A subclass cannot forget the check: it is put
    in front of the method when the subclass is defined.
    """

    #: The connector this writer belongs to, by its code.
    connector_type: str = ""

    #: The name of the caller's table that turns a line's tax category into this
    #: ERP's own tax code. Empty: this writer takes no tax code from the caller
    #: (it has its own settings for that, or the ERP works the tax out itself).
    tax_code_table: str = ""

    #: Whether the write completes later. ``False``: :meth:`write_bill` sends the
    #: document and returns the ERP's id for it. ``True``: the ERP is reached
    #: through an agent that drains a queue on its own schedule, so the caller
    #: uses :meth:`enqueue_bill` and learns the id when the agent answers.
    is_async: bool = False

    #: Whether :meth:`write_credit_note` is implemented. A synchronous writer
    #: that leaves this ``False`` is never asked to book a credit note. (An
    #: asynchronous writer picks the ERP document from the voucher's own
    #: ``document`` inside :meth:`enqueue_bill`.)
    supports_inbound_credit_note: bool = False

    #: Whether a received invoice is first written as a purchase order, not a
    #: bill. For an ERP whose bills are final the moment they are written and
    #: has no draft: the purchase order is the reversible placeholder, and the
    #: accountant turning it into their own bill is the acceptance.
    writes_po_placeholder: bool = False

    #: Whether :meth:`attach_source_document` is implemented.
    supports_source_attachment: bool = False

    #: Whether :meth:`read_bill_state` is implemented. Read off the class, so a
    #: writer without it is never built or signed in just to say it cannot tell.
    reads_bill_state: bool = False

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        for name in _VOUCHER_ENTRY_POINTS:
            method = cls.__dict__.get(name)
            if callable(method) and not getattr(method, "__guards_voucher__", False):
                setattr(cls, name, _guarded(method))

    # ── vendors ──────────────────────────────────────────

    @abc.abstractmethod
    def list_vendors(self) -> list[ExistingVendor]:
        """The vendors already in the ERP."""
        raise NotImplementedError

    @abc.abstractmethod
    def create_vendor(
        self,
        *,
        name: str,
        tax_id: str = "",
        postal_code: str = "",
        address: Address | None = None,
    ) -> str:
        """Create a vendor in the ERP and return the ERP's id for it.

        *address* is the supplier's whole postal address. A writer whose ERP
        holds only a postal code may ignore it and read *postal_code*.
        """
        raise NotImplementedError

    def backfill_vendor_address(self, *, vendor_ref: str, address: Address | None) -> bool:
        """Fill in the address of a vendor that has none. Never overwrite one that is there.

        The accountant may have curated the vendor, so only an empty address is
        filled. Returns ``True`` when an address was written. The default
        writes nothing.
        """
        return False

    # ── writing ──────────────────────────────────────────

    @abc.abstractmethod
    def write_bill(self, *, voucher: PurchaseVoucher) -> str:
        """Build and send the vendor bill; return the ERP's id for it.

        Raises :class:`DuplicateBillError` when the ERP already holds the
        document, and :class:`BillWriteError` for any other failure that a
        second attempt would not fix. An asynchronous writer implements
        :meth:`enqueue_bill` instead and is never asked to do this.
        """
        raise NotImplementedError

    def write_credit_note(self, *, voucher: PurchaseVoucher) -> str:
        """Build and send a supplier's credit note; return the ERP's id for it.

        A credit note reduces what the buyer owes, so it is its own kind of
        document in the ERP, never a bill with the sign flipped. The default
        refuses loudly: a writer that has not wired credit notes must not book
        one as a bill.
        """
        raise BillWriteError(
            f"{type(self).__name__} does not support inbound credit notes yet "
            f"(document_type=credit_note routes to write_credit_note, unimplemented)."
        )

    def write_po_placeholder(self, *, voucher: PurchaseVoucher) -> str:
        """Create the purchase order that stands in for a received invoice; return its id.

        For a writer that sets :attr:`writes_po_placeholder`. When a purchase
        order for this vendor and document number is already there, its id is
        returned and no second one is created.
        """
        raise NotImplementedError(
            f"{type(self).__name__} does not implement PO-first placeholder writes "
            f"(set writes_po_placeholder=True and override write_po_placeholder)."
        )

    def reserve_request_id(self) -> str:
        """A fresh id for a queued write, with no side effect.

        The caller stores it before the document is queued and hands the same
        id to :meth:`enqueue_bill`, so a queued document always has a record
        that names it, even when the process dies in between.
        """
        return uuid.uuid4().hex

    def enqueue_bill(self, *, voucher: PurchaseVoucher, inbound_record_id: str, request_id: str = "") -> str:
        """Queue the document for the ERP's own agent, and return the id it was queued under.

        For an asynchronous writer. *request_id* is the id from
        :meth:`reserve_request_id`, already stored by the caller: the writer
        queues under that id so the two always agree. It does not wait for the
        agent and returns no bill id; that exists only once the agent answers.
        """
        raise NotImplementedError(f"{type(self).__name__} is synchronous (is_async=False); use write_bill().")

    def enqueue_po_placeholder(
        self, *, voucher: PurchaseVoucher, inbound_record_id: str, request_id: str = ""
    ) -> POPlaceholderEnqueue:
        """Queue the purchase order that stands in for a received invoice, or reuse one that is there.

        For a writer that is asynchronous and sets :attr:`writes_po_placeholder`.
        """
        raise NotImplementedError(
            f"{type(self).__name__} does not implement async PO-first placeholder enqueue "
            f"(set is_async=True + writes_po_placeholder=True and override enqueue_po_placeholder)."
        )

    # ── after the write ──────────────────────────────────

    def attach_source_document(self, erp_bill_id: str, *, source_document: str, source_ref: str = "") -> None:
        """Attach the document as it was received to the bill just written.

        *source_document* is base64. The bill is already booked when this is
        called, so a failure here must never fail the bill. The default does
        nothing.
        """
        return None

    def read_bill_state(self, erp_bill_id: str) -> BillState | None:
        """Read back the bill this writer booked and say what the accountant has done with it.

        Three rules every implementation holds to:

        1. **The state the write itself leaves behind is never "confirmed".**
           Writing a bill is not an accountant's acceptance.
        2. **A status the writer does not recognise is ``None``**, never a guess.
        3. **A transport or sign-in failure raises.** It is never reported as
           ``"cancelled"``: "the ERP could not be reached" and "the bill is
           gone" are different facts.

        The default cannot tell and makes no ERP call.
        """
        return None


__all__ = [
    "RECORD_BILL",
    "RECORD_KINDS",
    "RECORD_PURCHASE_ORDER",
    "RECORD_VENDOR_CREDIT",
    "BaseBillWriter",
    "BillState",
    "BillWriteError",
    "DuplicateBillError",
    "ExistingVendor",
    "POPlaceholderEnqueue",
    "PurchaseDocument",
    "PurchaseLine",
    "PurchaseVoucher",
    "TaxBand",
    "UnresolvedVoucher",
    "VoucherDoesNotReconcile",
    "require_resolved",
]
