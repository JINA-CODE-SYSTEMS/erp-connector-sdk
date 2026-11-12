"""Record shapes for whole books: what a connector reads and writes beyond the sales invoice (#3970).

A product that moves a business's books from one ERP to another needs the rest
of the books (the parties, the items, the chart of accounts, the tax codes and
every posted transaction) and a way to write them.

THE RULE: reads stay raw, writes take typed records.

* A **read** returns the ERP's own record, as a :class:`RawRecord`: a structured
  dump under a known kind, nothing guessed, custom fields kept. Turning it into
  anything else is not the connector's job.
* A **write** takes a **typed record**, because a connector cannot be handed
  another ERP's raw dict and be expected to understand it.

Six kinds, one typed shape each (:data:`RECORD_SHAPES`):

=============  ==========================================  ========================
Kind           What it is                                  Shape
=============  ==========================================  ========================
``customer``   a party the business sells to               :class:`CustomerRecord`
``supplier``   a party the business buys from              :class:`SupplierRecord`
``item``       a product or service                        :class:`ItemRecord`
``ledger``     an account in the chart of accounts         :class:`LedgerRecord`
``tax_code``   a tax rate as the ERP names it              :class:`TaxCodeRecord`
``voucher``    any posted transaction                      :class:`VoucherRecord`
=============  ==========================================  ========================

Every typed record carries a ``source_ref`` (the id it had in the ERP it came
from) and an ``extensions`` dict, so a field the shape does not know is carried,
not dropped.

How one record names another
----------------------------
By the other record's ``source_ref``. A voucher's ``party``, an item's
``default_tax_code``, a ledger's ``parent`` and every ``ledger`` on a posting
hold the ``source_ref`` of a record of the kind the field says. The connector
writing a record resolves the reference to its own ERP's id; when the record it
points at is not there yet it refuses with :meth:`WriteResult.missing`, naming
it. The contract does not order writes. The caller does.

Writes are keyed
----------------
:meth:`~erp_connector_sdk.adapter.BaseERPAdapter.write_record` receives a
:class:`WriteKey` (source connector, kind, ``source_ref``). A write can be sent
twice: a run that dies after the ERP accepted a record but before the result was
stored sends it again. A connector that can look a record up by an external
reference must return the existing id rather than create a second record
(``created=False``). One that cannot declares ``BOOKS_NO_LOOKUP``, and the caller
then owns de-duplication.

No tax-jurisdiction vocabulary
------------------------------
A tax registration is a ``(scheme, value)`` pair as the ERP holds it; a tax
code's kind is the ERP's own word for it. Nothing here names a country, a tax
regime or an invoicing network: the shapes serve any product built on the
connectors. ``tests/test_records.py`` holds that.

VERSION 0. The shapes are settled against two real ERPs in #3991 and #3992. A
field found missing there is added; ``extensions`` carries it until then.
"""

from __future__ import annotations

import datetime as _dt
from decimal import Decimal
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from erp_connector_sdk.currency import currency_minor_units

#: The shapes' version. Bumped when a field is added or its meaning changes.
RECORDS_VERSION = 0

CUSTOMER = "customer"
SUPPLIER = "supplier"
ITEM = "item"
LEDGER = "ledger"
TAX_CODE = "tax_code"
VOUCHER = "voucher"

#: The six record kinds, in the order a writer usually needs them: a voucher
#: names parties, items, ledgers and tax codes; an item names ledgers and a tax
#: code; a tax code names ledgers. It is a reading order, not a rule.
RECORD_KINDS: tuple[str, ...] = (LEDGER, TAX_CODE, CUSTOMER, SUPPLIER, ITEM, VOUCHER)


class UnsupportedRecordKind(LookupError):
    """A connector was asked to read a kind it does not declare, or a kind nobody knows."""

    def __init__(self, connector: str, kind: str, direction: str) -> None:
        self.connector, self.kind, self.direction = connector, kind, direction
        known = "" if kind in RECORD_KINDS else f" (known kinds: {', '.join(RECORD_KINDS)})"
        super().__init__(f"{connector or 'connector'} does not {direction} {kind!r} records{known}")


# ── what a read returns ──────────────────────────────────


class RawRecord(BaseModel):
    """One record exactly as the ERP holds it. Nothing guessed, nothing dropped."""

    model_config = ConfigDict(extra="forbid")

    kind: str = Field(..., description="One of RECORD_KINDS")
    source_connector: str = Field(..., description="The connector that read it")
    erp_id: str = Field(..., description="The record's id in that ERP")
    data: dict[str, Any] = Field(default_factory=dict, description="The ERP's own record")
    fetched_at: _dt.datetime = Field(..., description="UTC timestamp when it was read")

    @model_validator(mode="after")
    def _known_kind(self) -> RawRecord:
        if self.kind not in RECORD_KINDS:
            raise ValueError(f"unknown record kind {self.kind!r}; one of {', '.join(RECORD_KINDS)}")
        return self


# ── parts shared by the typed shapes ─────────────────────


class _Part(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TaxRegistration(_Part):
    """A registration number as the ERP holds it: which scheme, and the value. Neither is interpreted."""

    scheme: str = Field(..., description="The ERP's own name for the kind of registration")
    value: str


class Address(_Part):
    """A postal address. ``country`` is whatever the ERP holds: a code or a name."""

    label: str = Field(default="", description="The ERP's name for this address: billing, shipping, registered")
    lines: list[str] = Field(default_factory=list)
    city: str = ""
    region: str = ""
    postal_code: str = ""
    country: str = ""

    def line(self, position: int) -> str:
        """The street line at *position*, counted from one. Empty when the address has no such line."""
        return self.lines[position - 1] if 0 < position <= len(self.lines) else ""


class Contact(_Part):
    name: str = ""
    role: str = ""
    email: str = ""
    phone: str = ""


class PaymentTerms(_Part):
    """Terms as the ERP names them, and the number of days when it states one."""

    name: str = ""
    days: int | None = Field(default=None, ge=0)


class Side(str, Enum):  # noqa: UP042 — str-mixin, like the SDK's other enums: it dumps as its value
    """Which side of the books an amount sits on."""

    DEBIT = "debit"
    CREDIT = "credit"


class OpeningBalance(_Part):
    """What a party or a ledger carried in when the books were opened."""

    amount: Decimal = Field(..., ge=0)
    side: Side
    currency: str = ""
    as_of: _dt.date | None = None


class OpeningStock(_Part):
    """What an item held when the books were opened: how many, and what they were worth."""

    quantity: Decimal
    value: Decimal | None = None
    as_of: _dt.date | None = None


class ItemLedgers(_Part):
    """The ledgers an item posts to, each by that ledger's ``source_ref``."""

    sales: str | None = None
    purchase: str | None = None
    inventory: str | None = None


# ── the six typed shapes ─────────────────────────────────


class _Record(BaseModel):
    """What every typed record carries."""

    model_config = ConfigDict(extra="forbid")

    source_ref: str = Field(..., min_length=1, description="The id this record had in the ERP it came from")
    extensions: dict[str, Any] = Field(
        default_factory=dict, description="Fields the shape does not know: carried, never dropped"
    )


class _Party(_Record):
    name: str = Field(..., min_length=1)
    code: str = ""
    tax_registrations: list[TaxRegistration] = Field(default_factory=list)
    addresses: list[Address] = Field(default_factory=list)
    contacts: list[Contact] = Field(default_factory=list)
    currency: str = ""
    payment_terms: PaymentTerms | None = None
    opening_balance: OpeningBalance | None = None


class CustomerRecord(_Party):
    """A party the business sells to."""

    kind: Literal["customer"] = "customer"


class SupplierRecord(_Party):
    """A party the business buys from."""

    kind: Literal["supplier"] = "supplier"


class ItemRecord(_Record):
    """A product or service."""

    kind: Literal["item"] = "item"
    name: str = Field(..., min_length=1)
    code: str = ""
    unit: str = ""
    is_service: bool = False
    sales_price: Decimal | None = None
    purchase_price: Decimal | None = None
    currency: str = ""
    default_tax_code: str | None = Field(default=None, description="``source_ref`` of a tax_code record")
    ledgers: ItemLedgers = Field(default_factory=ItemLedgers)
    opening_stock: OpeningStock | None = None


class LedgerNature(str, Enum):  # noqa: UP042 — str-mixin: it dumps as its value
    ASSET = "asset"
    LIABILITY = "liability"
    INCOME = "income"
    EXPENSE = "expense"
    EQUITY = "equity"


class LedgerRecord(_Record):
    """An account in the chart of accounts."""

    kind: Literal["ledger"] = "ledger"
    name: str = Field(..., min_length=1)
    code: str = ""
    parent: str | None = Field(default=None, description="``source_ref`` of the ledger or group this one sits under")
    is_group: bool = False
    nature: LedgerNature
    opening_balance: OpeningBalance | None = None


class TaxCodeRecord(_Record):
    """A tax rate as the ERP names it."""

    kind: Literal["tax_code"] = "tax_code"
    name: str = Field(..., min_length=1)
    rate: Decimal = Field(..., description="Percent: 5 means five percent")
    tax_kind: str = Field(default="", description="The ERP's own word for the kind of tax. Not interpreted")
    ledgers: list[str] = Field(default_factory=list, description="``source_ref`` of each ledger it posts to")


class VoucherType(str, Enum):  # noqa: UP042 — str-mixin: it dumps as its value
    SALES = "sales"
    PURCHASE = "purchase"
    PAYMENT = "payment"
    RECEIPT = "receipt"
    JOURNAL = "journal"
    CONTRA = "contra"
    CREDIT_NOTE = "credit_note"
    DEBIT_NOTE = "debit_note"


class VoucherLine(_Part):
    """One line of what was sold, bought or charged. Lines describe; postings account."""

    description: str = ""
    item: str | None = Field(default=None, description="``source_ref`` of an item record")
    quantity: Decimal | None = None
    unit: str = ""
    unit_price: Decimal | None = None
    amount: Decimal | None = None
    tax_code: str | None = Field(default=None, description="``source_ref`` of a tax_code record")
    tax_amount: Decimal | None = None
    extensions: dict[str, Any] = Field(default_factory=dict)


class Posting(_Part):
    """One ledger entry of a voucher: an amount on one side of one ledger."""

    ledger: str = Field(..., min_length=1, description="``source_ref`` of a ledger record")
    side: Side
    amount: Decimal = Field(..., gt=0)
    narration: str = ""


class VoucherRecord(_Record):
    """Any posted transaction. Its ledger postings balance, to the currency's minor unit."""

    kind: Literal["voucher"] = "voucher"
    voucher_type: VoucherType
    date: _dt.date
    number: str = ""
    party: str | None = Field(default=None, description="``source_ref`` of a customer or supplier record")
    currency: str = ""
    narration: str = ""
    lines: list[VoucherLine] = Field(default_factory=list)
    postings: list[Posting] = Field(..., description="At least two, and debits equal credits")

    @model_validator(mode="after")
    def _postings_balance(self) -> VoucherRecord:
        """Refused here, at construction, so no connector is ever handed an unbalanced voucher.

        Compared at the currency's minor unit (two places when the currency is
        not stated): each side is summed exactly and then rounded once, so three
        postings of a third each balance against their total.
        """
        if len(self.postings) < 2:
            raise ValueError("a voucher needs at least two ledger postings: one debit and one credit")
        unit = Decimal(1).scaleb(-currency_minor_units(self.currency or None))
        debit = sum((p.amount for p in self.postings if p.side is Side.DEBIT), Decimal(0)).quantize(unit)
        credit = sum((p.amount for p in self.postings if p.side is Side.CREDIT), Decimal(0)).quantize(unit)
        if debit != credit:
            raise ValueError(
                f"voucher {self.number or self.source_ref!r} does not balance: debits {debit} != credits {credit}"
            )
        return self


#: Any one of the six typed records.
BookRecord = CustomerRecord | SupplierRecord | ItemRecord | LedgerRecord | TaxCodeRecord | VoucherRecord

#: kind -> its typed shape.
RECORD_SHAPES: dict[str, type[_Record]] = {
    CUSTOMER: CustomerRecord,
    SUPPLIER: SupplierRecord,
    ITEM: ItemRecord,
    LEDGER: LedgerRecord,
    TAX_CODE: TaxCodeRecord,
    VOUCHER: VoucherRecord,
}


def parse_record(data: dict[str, Any]) -> BookRecord:
    """Build the typed record *data* describes, picked by its ``kind``."""
    kind = data.get("kind") if isinstance(data, dict) else None
    shape = RECORD_SHAPES.get(kind) if isinstance(kind, str) else None
    if shape is None:
        raise ValueError(f"unknown record kind {kind!r}; one of {', '.join(RECORD_KINDS)}")
    return shape.model_validate(data)  # type: ignore[return-value]


# ── writing ──────────────────────────────────────────────


class WriteKey(BaseModel):
    """What makes a write the same write: where the record came from, its kind, its id there."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_connector: str = Field(..., min_length=1)
    kind: str
    source_ref: str = Field(..., min_length=1)

    @classmethod
    def of(cls, source_connector: str, record: BookRecord) -> WriteKey:
        return cls(source_connector=source_connector, kind=record.kind, source_ref=record.source_ref)

    def as_reference(self) -> str:
        """One string a connector can store in its ERP's external-reference field and look up later."""
        return f"{self.source_connector}:{self.kind}:{self.source_ref}"


class RecordRef(_Part):
    """A record named by kind and ``source_ref``: what a refusal points at."""

    kind: str
    source_ref: str


#: Why a write was refused. ``missing_dependency`` and ``unsupported_kind`` are for
#: the caller to act on (write the dependency first; do not ask again); the rest
#: is the ERP's or the connector's own reason, in ``detail``.
REFUSED_UNSUPPORTED_KIND = "unsupported_kind"
REFUSED_MISSING_DEPENDENCY = "missing_dependency"
REFUSED_BY_ERP = "refused_by_erp"


class WriteResult(BaseModel):
    """What a write answered: the id the target ERP gave the record, or why it was refused."""

    model_config = ConfigDict(extra="forbid")

    ok: bool
    erp_id: str | None = Field(default=None, description="The record's id in the target ERP")
    created: bool = Field(default=False, description="False when the record was already there and its id was returned")
    reason: str | None = Field(default=None, description="One of the REFUSED_* codes when not ok")
    detail: str = ""
    missing: list[RecordRef] = Field(default_factory=list, description="The records this one needs first")

    @model_validator(mode="after")
    def _consistent(self) -> WriteResult:
        if self.ok and not self.erp_id:
            raise ValueError("a write that succeeded carries the id the ERP gave the record")
        if not self.ok and not self.reason:
            raise ValueError("a refused write says why")
        if not self.ok and (self.erp_id or self.created):
            raise ValueError("a refused write created nothing and has no id")
        return self

    @classmethod
    def written(cls, erp_id: str, *, created: bool = True) -> WriteResult:
        """The record is in the ERP under *erp_id*. ``created=False``: it already was."""
        return cls(ok=True, erp_id=erp_id, created=created)

    @classmethod
    def refused(cls, reason: str, detail: str = "") -> WriteResult:
        return cls(ok=False, reason=reason, detail=detail)

    @classmethod
    def missing_dependency(cls, *needs: RecordRef, detail: str = "") -> WriteResult:
        """Refused because a record this one names is not in the ERP yet. The caller writes it first."""
        named = ", ".join(f"{n.kind} {n.source_ref!r}" for n in needs)
        return cls(
            ok=False, reason=REFUSED_MISSING_DEPENDENCY, detail=detail or f"needs {named} first", missing=list(needs)
        )


__all__ = [
    "CUSTOMER",
    "ITEM",
    "LEDGER",
    "RECORDS_VERSION",
    "RECORD_KINDS",
    "RECORD_SHAPES",
    "REFUSED_BY_ERP",
    "REFUSED_MISSING_DEPENDENCY",
    "REFUSED_UNSUPPORTED_KIND",
    "SUPPLIER",
    "TAX_CODE",
    "VOUCHER",
    "Address",
    "BookRecord",
    "Contact",
    "CustomerRecord",
    "ItemLedgers",
    "ItemRecord",
    "LedgerNature",
    "LedgerRecord",
    "OpeningBalance",
    "OpeningStock",
    "PaymentTerms",
    "Posting",
    "RawRecord",
    "RecordRef",
    "Side",
    "SupplierRecord",
    "TaxCodeRecord",
    "TaxRegistration",
    "UnsupportedRecordKind",
    "VoucherLine",
    "VoucherRecord",
    "VoucherType",
    "WriteKey",
    "WriteResult",
    "parse_record",
]
