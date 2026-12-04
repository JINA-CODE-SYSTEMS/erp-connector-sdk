"""Record shapes for whole books: what a connector reads and writes beyond the sales invoice.

A product that moves a business's books from one ERP to another needs the rest
of the books (the parties, the items, the chart of accounts, the tax codes and
every posted transaction) and a way to write them.

THE RULE: reads stay raw. Typing is a separate, pure step that the connector
which read a record answers on request
(:meth:`~erp_connector_sdk.adapter.BaseERPAdapter.typed_record`): it turns its
own raw record into a typed one, or says it has none (:class:`NotTypeable`). A
read never types. Writes take typed records.

* A **read** returns the ERP's own record, as a :class:`RawRecord`: a structured
  dump under a known kind, nothing guessed, custom fields kept.
* **Typing** is asked for separately, of the connector that read the record, and
  does no I/O: a caller may type a record it stored long after the read.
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

Beside the books (0.9.0), one more kind, which posts nothing:

=================  ======================================  ===========================
``sales_receipt``  a sale rung up at a till or a counter   :class:`SalesReceiptRecord`
=================  ======================================  ===========================

It names the voucher that holds its accounting (the session's entry, or its own
invoice), so it is in :data:`DOCUMENT_KINDS` and :data:`KNOWN_KINDS`, never in
:data:`RECORD_KINDS`: a caller that reads those has the whole books and counts
no sale twice. It is typed like any kind and never written.

Every typed record carries a ``source_ref`` (the id it had in the ERP it came
from) and an ``extensions`` dict, so a field the shape does not know is carried,
not dropped.

How one record names another
----------------------------
By the other record's ``source_ref``. A voucher's ``party``, an item's
``default_tax_code``, a ledger's ``parent`` and every ``ledger`` on a posting
hold the ``source_ref`` of a record of the kind the field says. The connector
writing a record resolves the reference to its own ERP's id; when the record it
points at is not there yet it refuses with :meth:`WriteResult.missing_dependency`,
naming it. The contract does not order writes. The caller does.

How an ERP keeps its books
--------------------------
:class:`ControlFacts` says, once per connector, what is the same in every company
it connects to: the account each party kind's balance sits on
(:class:`PartyControl`), the accounts the ERP is created with (``built_in``) and
where it puts what an opening-balance set does not cover. Each account is named by
an :class:`AccountMatch`, which finds it among a company's typed ledgers.

Writes are keyed
----------------
:meth:`~erp_connector_sdk.adapter.BaseERPAdapter.write_record` receives a
:class:`WriteKey` (source connector, kind, ``source_ref``). A write can be sent
twice: a run that dies after the ERP accepted a record but before the result was
stored sends it again. A connector that can look a record up by an external
reference must return the existing id rather than create a second record
(``created=False``). One that cannot declares ``BOOKS_NO_LOOKUP``, and the caller
then owns de-duplication.

No country's tax vocabulary
---------------------------
A tax registration is a ``(scheme, value)`` pair as the ERP holds it; a tax
code's kind is the ERP's own word for it. Nothing here names a country, a tax
regime or an invoicing network: the shapes serve any product built on the
connectors. The SDK's own tests hold that.

VERSION 0. The shapes are being settled against two real ERPs. A field
found missing there is added; ``extensions`` carries it until then.
"""

from __future__ import annotations

import datetime as _dt
from collections.abc import Iterator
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
SALES_RECEIPT = "sales_receipt"

#: The six record kinds, in the order a writer usually needs them: a voucher
#: names parties, items, ledgers and tax codes; an item names ledgers and a tax
#: code; a tax code names ledgers. It is a reading order, not a rule.
RECORD_KINDS: tuple[str, ...] = (LEDGER, TAX_CODE, CUSTOMER, SUPPLIER, ITEM, VOUCHER)

#: Kinds beside the books (0.9.0): a document a connector reads and types that posts nothing
#: itself. Its accounting is in a voucher it names, so it is not one of :data:`RECORD_KINDS`: a
#: caller that reads those has the whole books, and counts no sale twice.
DOCUMENT_KINDS: tuple[str, ...] = (SALES_RECEIPT,)

#: Every kind a raw record can be: the books, and the documents beside them.
KNOWN_KINDS: tuple[str, ...] = RECORD_KINDS + DOCUMENT_KINDS


class UnsupportedRecordKind(LookupError):
    """A connector was asked to read a kind it does not declare, or a kind nobody knows."""

    def __init__(self, connector: str, kind: str, direction: str) -> None:
        self.connector, self.kind, self.direction = connector, kind, direction
        known = "" if kind in KNOWN_KINDS else f" (known kinds: {', '.join(KNOWN_KINDS)})"
        super().__init__(f"{connector or 'connector'} does not {direction} {kind!r} records{known}")


class NotTypeable(ValueError):  # noqa: N818 — a signal with a reason, like PollSkipped
    """A raw record its connector read has no typed form. ``reason`` says why, in words a person reads.

    Raised by ``typed_record`` for a kind the connector types: a cancelled or draft
    transaction, a record another connector read, data not in the connector's shape.
    A kind the connector does not type at all is :class:`UnsupportedRecordKind` instead.
    *label* names the connector in the message; the record's ``source_connector`` when not given.
    """

    def __init__(self, record: RawRecord, reason: str, *, label: str = "") -> None:
        self.kind, self.erp_id = record.kind, record.erp_id
        self.source_connector = record.source_connector
        self.reason = reason
        self.label = label or record.source_connector
        super().__init__(_not_typeable_message(self.label, self.kind, self.erp_id, reason))

    def __reduce__(self) -> tuple[Any, ...]:
        # Rebuilt without calling __init__, so a subclass whose own __init__ takes other arguments survives
        # too. Its args (a message of its own included) and the values in its __slots__ travel as they are;
        # kind, erp_id and the rest are in __dict__, the state pickle restores.
        slots = {
            name: getattr(self, name)
            for name in _slot_names(type(self))
            if name not in ("__dict__", "__weakref__") and hasattr(self, name)
        }
        return (_rebuild_not_typeable, (type(self), self.args, slots), self.__dict__)


def _not_typeable_message(label: str, kind: str, erp_id: str, reason: str) -> str:
    return f"{label} {kind} {erp_id!r} has no typed form: {reason}"


def _slot_names(cls: type) -> Iterator[str]:
    for klass in cls.__mro__:
        declared = klass.__dict__.get("__slots__", ())
        yield from (declared,) if isinstance(declared, str) else declared


def _rebuild_not_typeable(cls: type[NotTypeable], args: tuple[Any, ...], slots: dict[str, Any]) -> NotTypeable:
    exc = cls.__new__(cls)
    ValueError.__init__(exc, *args)
    for name, value in slots.items():
        setattr(exc, name, value)
    return exc


# ── what a read returns ──────────────────────────────────


class RawRecord(BaseModel):
    """One record exactly as the ERP holds it. Nothing guessed, nothing dropped."""

    model_config = ConfigDict(extra="forbid")

    kind: str = Field(..., description="One of KNOWN_KINDS: RECORD_KINDS, or a kind beside the books")
    source_connector: str = Field(..., description="The connector that read it")
    erp_id: str = Field(..., description="The record's id in that ERP")
    data: dict[str, Any] = Field(default_factory=dict, description="The ERP's own record")
    fetched_at: _dt.datetime = Field(..., description="UTC timestamp when it was read")

    @model_validator(mode="after")
    def _known_kind(self) -> RawRecord:
        if self.kind not in KNOWN_KINDS:
            raise ValueError(f"unknown record kind {self.kind!r}; one of {', '.join(KNOWN_KINDS)}")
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


# ── how an ERP keeps its books ───────────────────────────


class _Fact(BaseModel):
    # Frozen: a connector's facts are one object, shared by every adapter and every host in the process.
    model_config = ConfigDict(extra="forbid", frozen=True)


class AccountMatch(_Fact):
    """How to find one account among a company's typed ledgers. Exactly one way is set:
    ``source_ref``; ``name``; or ``extension`` + ``key`` + ``value``
    (``ledger.extensions[extension][key] == value``)."""

    source_ref: str | None = Field(default=None, min_length=1, description="The account's ``source_ref``")
    name: str | None = Field(default=None, min_length=1, description="The account's name")
    extension: str | None = Field(default=None, min_length=1, description="A namespace in the ledger's extensions")
    key: str | None = Field(default=None, min_length=1, description="A key in that namespace")
    value: str | None = Field(default=None, min_length=1, description="The value the key holds")

    @model_validator(mode="after")
    def _one_way(self) -> AccountMatch:
        triple = (self.extension, self.key, self.value)
        if any(part is not None for part in triple) and not all(part is not None for part in triple):
            raise ValueError("an extension match takes extension, key and value, all three")
        ways = sum(way is not None for way in (self.source_ref, self.name, self.extension))
        if ways != 1:
            raise ValueError(
                f"an account match takes exactly one way (source_ref; name; extension, key and value), not {ways}"
            )
        return self

    def matches(self, ledger: LedgerRecord) -> bool:
        """Whether *ledger* is the account this names."""
        if self.source_ref is not None:
            return ledger.source_ref == self.source_ref
        if self.name is not None:
            return ledger.name == self.name
        namespace = ledger.extensions.get(self.extension or "")
        return isinstance(namespace, dict) and namespace.get(self.key) == self.value


class PartyControl(_Fact):
    """The account a party kind's balance sits on. If it matches a group (``is_group``), each party is a
    ledger of its own filed under that group; otherwise the parties' balances post to that one account."""

    party: Literal["customer", "supplier"] = Field(..., description="CUSTOMER or SUPPLIER")
    account: AccountMatch


class ControlFacts(_Fact):
    """How a connector's ERP keeps books, the same for every company it connects to. Static: no I/O.

    * ``parties``: the control account of each party kind, at most one each.
    * ``built_in``: the accounts the ERP is created with, each exactly as this connector
      types it, a parent before its children. Written with ``write_record``, each one is
      matched and never created.
    * ``opening_difference``: where the ERP puts what an opening-balance set does not
      cover. ``None``: it keeps no such account.

    An account named by ``source_ref`` is the same in every company only when the ERP
    creates it, so such a match names a ``built_in`` account.

    The facts are frozen and their collections are tuples: one object is shared by the
    whole process. A ``built_in`` account is a record like any other; copy it
    (``model_copy``) before changing it.
    """

    parties: tuple[PartyControl, ...] = ()
    built_in: tuple[LedgerRecord, ...] = ()
    opening_difference: AccountMatch | None = None

    @model_validator(mode="after")
    def _consistent(self) -> ControlFacts:
        parties = [pc.party for pc in self.parties]
        doubled = sorted({p for p in parties if parties.count(p) > 1})
        if doubled:
            raise ValueError(f"one control account per party kind; {', '.join(doubled)} has more")
        seen: set[str] = set()
        for account in self.built_in:
            if account.source_ref in seen:
                raise ValueError(f"built_in names {account.source_ref!r} twice")
            if account.parent is not None and account.parent not in seen:
                raise ValueError(
                    f"built_in account {account.source_ref!r} sits under {account.parent!r}, "
                    "which is not a built_in account listed before it"
                )
            seen.add(account.source_ref)
        matches = [(f"the {pc.party} control", pc.account) for pc in self.parties]
        if self.opening_difference is not None:
            matches.append(("the opening difference", self.opening_difference))
        for what, match in matches:
            if match.source_ref is not None and match.source_ref not in seen:
                raise ValueError(f"{what} names {match.source_ref!r}, which is not a built_in account")
        return self

    def control(self, party: str) -> AccountMatch | None:
        """The account *party* (CUSTOMER or SUPPLIER) balances sit on; ``None`` when none is stated."""
        return next((pc.account for pc in self.parties if pc.party == party), None)

    def built_in_account(self, source_ref: str) -> LedgerRecord | None:
        """The built-in account whose ``source_ref`` is *source_ref*."""
        return next((a for a in self.built_in if a.source_ref == source_ref), None)

    def built_in_named(self, name: str) -> LedgerRecord | None:
        """The first built-in account named *name*."""
        return next((a for a in self.built_in if a.name == name), None)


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


# ── beside the books ─────────────────────────────────────


class ReceiptPayment(_Part):
    """One payment tendered against a receipt, as the ERP recorded it."""

    method: str = Field(..., min_length=1, description="The ERP's own name for how it was paid")
    amount: Decimal = Field(..., description="Negative for money handed back: change, or a refund paid out")
    ledger: str | None = Field(
        default=None, description="``source_ref`` of the ledger the method posts to, when the ERP names one"
    )
    at: _dt.datetime | None = None
    extensions: dict[str, Any] = Field(default_factory=dict)


class SalesReceiptRecord(_Record):
    """A sale rung up at a till or a counter: what was sold and how it was paid. It posts nothing.

    Its accounting is in a voucher, and it names which: ``invoice`` when it was invoiced
    (that voucher is the sale), otherwise ``session``, the voucher the ERP posted for the
    whole till session or day. A caller counting sales counts vouchers, or receipts, and
    never both for the same sale. ``refund_of`` names the receipts a refund gives back.
    """

    kind: Literal["sales_receipt"] = "sales_receipt"
    number: str = ""
    date: _dt.date
    party: str | None = Field(default=None, description="``source_ref`` of a customer record; none for a walk-in sale")
    currency: str = ""
    lines: list[VoucherLine] = Field(default_factory=list)
    payments: list[ReceiptPayment] = Field(default_factory=list)
    total: Decimal | None = Field(default=None, description="Tax included, as the ERP states it; below 0 for a refund")
    tax_total: Decimal | None = None
    refund_of: list[str] = Field(default_factory=list, description="``source_ref`` of each receipt this one refunds")
    session: str | None = Field(
        default=None, description="``source_ref`` of the voucher the ERP posted for the session the sale was in"
    )
    invoice: str | None = Field(default=None, description="``source_ref`` of the voucher it was invoiced as")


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


#: A document beside the books, of :data:`DOCUMENT_KINDS` (0.9.0).
DocumentRecord = SalesReceiptRecord

#: Any record a connector types: one of the books, or a document beside them.
TypedRecord = BookRecord | DocumentRecord

#: kind -> its typed shape, for the kinds beside the books.
DOCUMENT_SHAPES: dict[str, type[_Record]] = {SALES_RECEIPT: SalesReceiptRecord}


#: Why a record left the books: the ERP deleted it, cancelled it or voided it, or it was posted
#: and is not now (a journal entry reset to draft: it posts nothing until it is posted again).
TombstoneReason = Literal["deleted", "cancelled", "voided", "unposted"]
TOMBSTONE_REASONS: tuple[str, ...] = ("deleted", "cancelled", "voided", "unposted")


class RecordTombstone(BaseModel):
    """A record the ERP no longer holds as part of its books (0.9.0).

    A connector that declares ``BOOKS_TOMBSTONES`` answers one from ``tombstone_for`` for a
    raw record it read that is deleted, cancelled, voided or unposted, so a host that stored
    the record learns it is gone without reading a ``NotTypeable``'s sentence. ``seen_at`` is
    when the connector saw it gone (UTC): the moment of its read, not of the deletion, which
    few ERPs keep.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: str = Field(..., description="One of KNOWN_KINDS")
    source_ref: str = Field(..., min_length=1, description="The record's id in the ERP: its RawRecord's erp_id")
    reason: TombstoneReason
    seen_at: _dt.datetime

    @model_validator(mode="after")
    def _known_kind(self) -> RecordTombstone:
        if self.kind not in KNOWN_KINDS:
            raise ValueError(f"unknown record kind {self.kind!r}; one of {', '.join(KNOWN_KINDS)}")
        return self


def parse_record(data: dict[str, Any]) -> BookRecord:
    """Build the typed record of the books *data* describes, picked by its ``kind``.

    A kind beside the books is refused here, by name: :func:`parse_typed_record` builds those too.
    """
    kind = data.get("kind") if isinstance(data, dict) else None
    shape = RECORD_SHAPES.get(kind) if isinstance(kind, str) else None
    if shape is None:
        beside = " (a kind beside the books: parse_typed_record builds it)" if kind in DOCUMENT_KINDS else ""
        raise ValueError(f"unknown record kind {kind!r}{beside}; one of {', '.join(RECORD_KINDS)}")
    return shape.model_validate(data)  # type: ignore[return-value]


def parse_typed_record(data: dict[str, Any]) -> TypedRecord:
    """Build any typed record *data* describes, of the books or beside them, picked by its ``kind``."""
    kind = data.get("kind") if isinstance(data, dict) else None
    shape = DOCUMENT_SHAPES.get(kind) if isinstance(kind, str) else None
    if shape is None:
        if kind not in KNOWN_KINDS:
            raise ValueError(f"unknown record kind {kind!r}; one of {', '.join(KNOWN_KINDS)}")
        return parse_record(data)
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
    "DOCUMENT_KINDS",
    "DOCUMENT_SHAPES",
    "ITEM",
    "KNOWN_KINDS",
    "LEDGER",
    "RECORDS_VERSION",
    "RECORD_KINDS",
    "RECORD_SHAPES",
    "REFUSED_BY_ERP",
    "REFUSED_MISSING_DEPENDENCY",
    "REFUSED_UNSUPPORTED_KIND",
    "SALES_RECEIPT",
    "TOMBSTONE_REASONS",
    "SUPPLIER",
    "TAX_CODE",
    "VOUCHER",
    "AccountMatch",
    "Address",
    "BookRecord",
    "Contact",
    "ControlFacts",
    "CustomerRecord",
    "DocumentRecord",
    "ItemLedgers",
    "ItemRecord",
    "LedgerNature",
    "LedgerRecord",
    "NotTypeable",
    "OpeningBalance",
    "OpeningStock",
    "parse_record",
    "parse_typed_record",
    "PartyControl",
    "PaymentTerms",
    "Posting",
    "RawRecord",
    "ReceiptPayment",
    "RecordRef",
    "RecordTombstone",
    "SalesReceiptRecord",
    "Side",
    "SupplierRecord",
    "TaxCodeRecord",
    "TaxRegistration",
    "TombstoneReason",
    "TypedRecord",
    "UnsupportedRecordKind",
    "VoucherLine",
    "VoucherRecord",
    "VoucherType",
    "WriteKey",
    "WriteResult",
]
