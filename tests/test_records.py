"""Record shapes for whole books: reads stay raw, writes take typed records.

The contract knew one document, the sales invoice, in one direction. These cases
hold the rest of the books: six record kinds, a typed shape for each, the two
adapter methods, the capability flags and the gate's checks on them.

Nothing here is a real connector. The in-test connector that writes
(:class:`_Ledgerbook`) keeps its "ERP" in a dict, with the one property that
matters: it can find a record by the external reference it stored with it.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import pickle
import re
from decimal import Decimal

import pytest
from pydantic import BaseModel, ValidationError

from erp_connector_sdk import records
from erp_connector_sdk.adapter import BaseERPAdapter
from erp_connector_sdk.capabilities import BOOKS_NO_LOOKUP, BOOKS_READ, BOOKS_WRITE, FETCH, NORMALISE
from erp_connector_sdk.conformance.gate import ADOPTION, ALL_CHECK_IDS, CHECK_DESCRIPTIONS, GateHost, check_connector
from erp_connector_sdk.records import (
    RECORD_KINDS,
    RECORD_SHAPES,
    REFUSED_MISSING_DEPENDENCY,
    REFUSED_UNSUPPORTED_KIND,
    AccountMatch,
    Address,
    Contact,
    ControlFacts,
    CustomerRecord,
    ItemLedgers,
    ItemRecord,
    LedgerNature,
    LedgerRecord,
    NotTypeable,
    OpeningBalance,
    OpeningStock,
    PartyControl,
    PaymentTerms,
    Posting,
    RawRecord,
    RecordRef,
    Side,
    SupplierRecord,
    TaxCodeRecord,
    TaxRegistration,
    UnsupportedRecordKind,
    VoucherLine,
    VoucherRecord,
    VoucherType,
    WriteKey,
    WriteResult,
    parse_record,
)
from tests.test_conformance import _registry, _Stub

# ── one full example of each shape ────────────────────────

_PARTY = {
    "name": "Northwind Traders",
    "code": "C-0042",
    "tax_registrations": [TaxRegistration(scheme="registration no.", value="100200300400003")],
    "addresses": [
        Address(
            label="billing",
            lines=["12 Harbour Road", "Unit 4"],
            city="Port",
            region="North",
            postal_code="00100",
            country="XX",
        )
    ],
    "contacts": [Contact(name="A. Buyer", role="accounts", email="ap@example.test", phone="+000 555 0100")],
    "currency": "KWD",
    "payment_terms": PaymentTerms(name="Net 30", days=30),
    "opening_balance": OpeningBalance(
        amount=Decimal("1250.500"), side=Side.DEBIT, currency="KWD", as_of=dt.date(2026, 4, 1)
    ),
}

EXAMPLES: dict[str, records.BookRecord] = {
    "customer": CustomerRecord(
        source_ref="cust-42", revision="17", extensions={"x_region_manager": "R. Lee"}, **_PARTY
    ),
    "supplier": SupplierRecord(
        source_ref="supp-7",
        revision="23",
        extensions={"x_rating": 4},
        bank_accounts=[
            records.BankAccount(
                holder="Northwind Traders",
                institution="Example Bank",
                country="XX",
                currency="KWD",
                iban="XX12EXMP00000000001234",
                account_number="000111222333",
                routing_code="EXMPXX00",
                source_ref="bank-7-1",
            )
        ],
        **_PARTY,
    ),
    "item": ItemRecord(
        source_ref="item-9",
        revision="5",
        name="Widget, large",
        code="W-L",
        unit="pcs",
        is_service=False,
        sales_price=Decimal("19.995"),
        purchase_price=Decimal("11.5"),
        currency="KWD",
        default_tax_code="tax-std",
        ledgers=ItemLedgers(sales="led-sales", purchase="led-purchases", inventory="led-stock"),
        opening_stock=OpeningStock(quantity=Decimal("40"), value=Decimal("460.000"), as_of=dt.date(2026, 4, 1)),
        extensions={"x_barcode": "0001112223334", "nested": {"shelf": ["A", 3]}},
    ),
    "ledger": LedgerRecord(
        source_ref="led-sales",
        revision="2",
        name="Sales",
        code="4000",
        parent="grp-income",
        is_group=False,
        nature=LedgerNature.INCOME,
        opening_balance=OpeningBalance(amount=Decimal("0"), side=Side.CREDIT),
        extensions={"x_cost_centre": "CC-1"},
    ),
    "tax_code": TaxCodeRecord(
        source_ref="tax-std",
        revision="1",
        name="Standard",
        rate=Decimal("5"),
        tax_kind="output",
        ledgers=["led-tax-payable"],
        extensions={"x_report_box": "1a"},
    ),
    "voucher": VoucherRecord(
        source_ref="vch-1001",
        revision="88",
        voucher_type=VoucherType.SALES,
        date=dt.date(2026, 11, 11),
        number="S/1001",
        party="cust-42",
        currency="KWD",
        narration="Widgets",
        lines=[
            VoucherLine(
                description="Widget, large",
                item="item-9",
                quantity=Decimal("3"),
                unit="pcs",
                unit_price=Decimal("19.995"),
                amount=Decimal("59.985"),
                tax_code="tax-std",
                tax_amount=Decimal("2.999"),
                extensions={"x_batch": "B7"},
            )
        ],
        postings=[
            Posting(ledger="led-receivable", side=Side.DEBIT, amount=Decimal("62.984")),
            Posting(ledger="led-sales", side=Side.CREDIT, amount=Decimal("59.985")),
            Posting(ledger="led-tax-payable", side=Side.CREDIT, amount=Decimal("2.999"), narration="tax"),
        ],
        extensions={"x_salesperson": "J. Doe"},
        net_amount=Decimal("59.985"),
        tax_amount=Decimal("2.999"),
        gross_amount=Decimal("62.984"),
        # A sales voucher is not paid to a bank account; the field is here so the round trip covers it.
        payee_account=records.BankAccount(institution="Example Bank", iban="XX12EXMP00000000001234"),
        # Nor does a sale settle a bill; here so the round trip covers it (0.13.0).
        settles=[records.Settlement(document="inv-7", reference="S/0999", amount=Decimal("1.5"), extensions={"a": 1})],
    ),
}


def _all_fields(model: type[BaseModel], seen: set[type] | None = None) -> dict[str, type[BaseModel]]:
    """Every field name in *model* and the models nested in it, mapped to the model that owns it."""
    seen = seen if seen is not None else set()
    if model in seen:
        return {}
    seen.add(model)
    out = dict.fromkeys(model.model_fields, model)
    for info in model.model_fields.values():
        for nested in _models_in(info.annotation):
            out.update({k: v for k, v in _all_fields(nested, seen).items() if k not in out})
    return out


def _models_in(annotation: object) -> list[type[BaseModel]]:
    found: list[type[BaseModel]] = []
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        found.append(annotation)
    for arg in getattr(annotation, "__args__", ()) or ():
        found.extend(_models_in(arg))
    return found


# ── the shapes ────────────────────────────────────────────


def test_every_record_shape_round_trips():
    assert set(EXAMPLES) == set(RECORD_KINDS) == set(RECORD_SHAPES), "one example for each of the six kinds"

    for kind, record in EXAMPLES.items():
        shape = RECORD_SHAPES[kind]
        assert type(record) is shape and record.kind == kind

        # The example sets every field of its shape, so the round trip is over all of them.
        unset = sorted(set(shape.model_fields) - record.model_fields_set - {"kind"})
        assert not unset, f"{kind}: the example leaves {unset} at their defaults, so the round trip proves less"

        text = record.model_dump_json()
        back = shape.model_validate_json(text)
        assert back == record, kind
        assert back.extensions == record.extensions and back.extensions, f"{kind}: extensions were carried"
        assert back.source_ref == record.source_ref

        # Through plain JSON and the kind-keyed parser too: what a queue or a file would hold.
        assert parse_record(json.loads(text)) == record, kind
        # Amounts keep their precision as text, never as a float.
        assert "e-" not in text.lower()

    assert EXAMPLES["voucher"].lines[0].extensions == {"x_batch": "B7"}
    assert json.loads(EXAMPLES["item"].model_dump_json())["sales_price"] == "19.995"

    # A field the shape does not know is refused by name, not dropped: it belongs in extensions.
    with pytest.raises(ValidationError, match="favourite_colour"):
        CustomerRecord(source_ref="c-1", name="X", favourite_colour="teal")
    with pytest.raises(ValueError, match="unknown record kind"):
        parse_record({"kind": "budget", "source_ref": "b-1"})
    # Every record says where it came from.
    with pytest.raises(ValidationError):
        LedgerRecord(source_ref="", name="Sales", nature=LedgerNature.INCOME)


def test_an_unbalanced_voucher_is_refused():
    def voucher(currency: str, *postings: tuple[str, str]) -> VoucherRecord:
        return VoucherRecord(
            source_ref="v-1",
            voucher_type=VoucherType.JOURNAL,
            date=dt.date(2026, 11, 11),
            currency=currency,
            postings=[
                Posting(ledger=f"led-{i}", side=Side(side), amount=Decimal(amount))
                for i, (side, amount) in enumerate(postings)
            ],
        )

    # Balanced to the minor unit: accepted. Two places by default, three for a three-decimal currency.
    voucher("USD", ("debit", "100.00"), ("credit", "60.00"), ("credit", "40.00"))
    voucher("KWD", ("debit", "62.984"), ("credit", "59.985"), ("credit", "2.999"))
    voucher("", ("debit", "10"), ("credit", "10.00"))
    # Three thirds against their total: each side is summed exactly, then rounded once.
    voucher("USD", ("debit", "33.333333"), ("debit", "33.333333"), ("debit", "33.333334"), ("credit", "100.00"))

    # Out by one minor unit: refused, and the message says by how much.
    with pytest.raises(ValidationError, match=r"does not balance: debits 100\.00 != credits 99\.99"):
        voucher("USD", ("debit", "100.00"), ("credit", "99.99"))
    # A difference a two-decimal currency cannot see is one a three-decimal currency can.
    voucher("USD", ("debit", "10.001"), ("credit", "10.00"))
    with pytest.raises(ValidationError, match="does not balance"):
        voucher("KWD", ("debit", "10.001"), ("credit", "10.000"))
    # A zero-decimal currency balances in whole units.
    with pytest.raises(ValidationError, match="does not balance"):
        voucher("JPY", ("debit", "1000"), ("credit", "999"))

    # One-sided, single or empty: not a voucher.
    with pytest.raises(ValidationError, match="does not balance"):
        voucher("USD", ("debit", "50"), ("debit", "50"))
    with pytest.raises(ValidationError, match="at least two"):
        voucher("USD", ("debit", "50"))
    with pytest.raises(ValidationError, match="at least two"):
        voucher("USD")
    # A posting is a positive amount on one side; a negative debit is a credit, and says so.
    with pytest.raises(ValidationError):
        Posting(ledger="led-1", side=Side.DEBIT, amount=Decimal("-5"))
    with pytest.raises(ValidationError):
        Posting(ledger="led-1", side=Side.DEBIT, amount=Decimal("0"))


def test_record_shapes_carry_no_jurisdiction_vocabulary():
    """No field, enum value or kind names an invoicing network, a country or a tax regime."""
    # Spelled in pieces so this file does not itself carry the words the release hygiene check refuses.
    networks = "|".join(("pep" + "pol", "pi" + "nt", "u" + "bl"))
    banned = re.compile(
        networks + r"|\bbt\d|einvoic|e_invoic|zatca|\bfta\b|"
        r"\bvat\b|\bgst\b|gstin|\btrn\b|\btin\b|\bpan\b|\bhsn\b|\bsac\b|\bein\b|\babn\b|"
        r"\buae\b|\bksa\b|emirat|saudi|oman|india|bahrain|kuwait|qatar|\beu\b|europe",
        re.IGNORECASE,
    )
    words: dict[str, str] = {}
    for kind, shape in RECORD_SHAPES.items():
        words[kind] = "a record kind"
        for name, owner in _all_fields(shape).items():
            words[name] = f"a field of {owner.__name__}"
    for model in (RawRecord, WriteKey, WriteResult, RecordRef, AccountMatch, PartyControl, ControlFacts):
        for name in model.model_fields:
            words[name] = f"a field of {model.__name__}"
    for enum in (Side, LedgerNature, VoucherType):
        for member in enum:
            words[member.value] = f"a value of {enum.__name__}"
    for flag in (BOOKS_READ, BOOKS_WRITE, BOOKS_NO_LOOKUP):
        words[flag] = "a capability flag"

    assert len(words) > 60, "the sweep found too few names to prove anything"
    named = {word: where for word, where in words.items() if banned.search(word.replace("_", " "))}
    assert not named, f"record shapes name a jurisdiction or a network: {named}"

    # The sweep can fail: these are words it must catch.
    for word in ("vat_number", "gstin", "pep" + "pol_id", "trn", "emirate", "bt25_ref"):
        assert banned.search(word.replace("_", " ")), word

    # A tax registration is a pair as the ERP holds it; a tax code's kind is the ERP's own word.
    assert set(TaxRegistration.model_fields) == {"scheme", "value"}
    assert TaxCodeRecord.model_fields["tax_kind"].annotation is str
    # The module's own prose names none either (its docstring says what it leaves out, in general terms).
    source = (records.__file__ and open(records.__file__, encoding="utf-8").read()) or ""
    assert not re.search(r"pep" r"pol|\bvat\b|\bgst\b|\btrn\b|\buae\b", source, re.IGNORECASE)


# ── the adapter ───────────────────────────────────────────


def test_base_adapter_supports_no_book_kind():
    adapter = _Stub()
    assert BOOKS_READ not in adapter.capabilities and BOOKS_WRITE not in adapter.capabilities
    assert BaseERPAdapter.books_read_kinds == frozenset() == BaseERPAdapter.books_write_kinds

    for kind in (*RECORD_KINDS, "budget"):
        assert not adapter.reads_records(kind) and not adapter.writes_records(kind)
        with pytest.raises(UnsupportedRecordKind) as refused:
            adapter.read_records(kind)
        assert refused.value.kind == kind and refused.value.direction == "read" and "acme" in str(refused.value)

    for kind, record in EXAMPLES.items():
        result = adapter.write_record(record, WriteKey.of("elsewhere", record))
        assert not result.ok and result.reason == REFUSED_UNSUPPORTED_KIND and result.erp_id is None, kind
        assert kind in result.detail and "acme" in result.detail

    # A connector that names a kind without the flag does not read it: the flag and the kind, both.
    class _KindOnly(_Stub):
        books_read_kinds = frozenset({"customer"})

    assert not _KindOnly().reads_records("customer")


class _Ledgerbook(_Stub):
    """An in-test connector that reads and writes books, with lookup by external reference."""

    connector_type = "ledgerbook"
    capabilities = (FETCH, NORMALISE, BOOKS_READ, BOOKS_WRITE)
    books_read_kinds = frozenset({"customer", "ledger"})
    books_write_kinds = frozenset({"customer", "ledger", "voucher"})

    def __init__(self) -> None:
        self.erp: dict[str, dict] = {}  # erp id -> stored row
        self.by_reference: dict[str, str] = {}  # external reference -> erp id
        self.creates = 0

    def read_records(self, kind, *, since=None):
        if not self.reads_records(kind):
            raise UnsupportedRecordKind(self.connector_type, kind, "read")
        for erp_id, row in self.erp.items():
            if row["kind"] == kind:
                yield RawRecord(
                    kind=kind,
                    source_connector=self.connector_type,
                    erp_id=erp_id,
                    data=dict(row["data"]),
                    fetched_at=dt.datetime(2026, 11, 11, tzinfo=dt.UTC),
                )

    def write_record(self, record, key):
        if not self.writes_records(record.kind):
            return WriteResult.refused(REFUSED_UNSUPPORTED_KIND, f"ledgerbook does not write {record.kind!r} records")
        # Found by the reference stored with it: the earlier attempt's id, never a second record.
        existing = self.by_reference.get(key.as_reference())
        if existing is not None:
            return WriteResult.written(existing, created=False)
        if isinstance(record, VoucherRecord):
            held = {(row["kind"], row["source_ref"]) for row in self.erp.values()}
            needs = [RecordRef(kind="ledger", source_ref=p.ledger) for p in record.postings]
            if record.party:
                needs.append(RecordRef(kind="customer", source_ref=record.party))
            missing = [n for n in needs if (n.kind, n.source_ref) not in held]
            if missing:
                return WriteResult.missing_dependency(*missing)
        self.creates += 1
        erp_id = f"LB-{self.creates:04d}"
        self.erp[erp_id] = {
            "kind": record.kind,
            "source_ref": record.source_ref,
            "data": record.model_dump(mode="json"),
        }
        self.by_reference[key.as_reference()] = erp_id
        return WriteResult.written(erp_id)


def test_writing_twice_creates_one_record():
    target = _Ledgerbook()
    customer = EXAMPLES["customer"]
    key = WriteKey.of("source_erp", customer)
    assert key == WriteKey(source_connector="source_erp", kind="customer", source_ref="cust-42")
    assert key.as_reference() == "source_erp:customer:cust-42"

    first = target.write_record(customer, key)
    second = target.write_record(customer, key)
    assert first.ok and first.created and second.ok and not second.created
    assert first.erp_id == second.erp_id == "LB-0001"
    assert target.creates == 1 and len(target.erp) == 1, "one record in the target, however many times it is sent"

    # The key is the whole identity: the same id from another source, or as another kind, is another record.
    other_source = target.write_record(customer, WriteKey.of("another_erp", customer))
    assert other_source.created and other_source.erp_id != first.erp_id
    ledger = LedgerRecord(source_ref="cust-42", name="A ledger that shares the id", nature=LedgerNature.ASSET)
    assert target.write_record(ledger, WriteKey.of("source_erp", ledger)).created
    assert target.creates == 3

    # What was written reads back raw, under its kind, with nothing dropped.
    read = list(target.read_records("customer"))
    assert [r.erp_id for r in read] == ["LB-0001", "LB-0002"] and all(r.kind == "customer" for r in read)
    assert read[0].data["extensions"] == {"x_region_manager": "R. Lee"}
    with pytest.raises(UnsupportedRecordKind):
        list(target.read_records("voucher"))  # written, but this connector does not read vouchers

    # A kind the connector does not write is refused as data, and creates nothing.
    refused = target.write_record(EXAMPLES["item"], WriteKey.of("source_erp", EXAMPLES["item"]))
    assert not refused.ok and refused.reason == REFUSED_UNSUPPORTED_KIND and target.creates == 3


def test_a_missing_dependency_is_a_refusal_that_names_it():
    """The contract does not order writes. A record sent before what it needs is refused, by name."""
    target = _Ledgerbook()
    voucher = VoucherRecord(
        source_ref="v-9",
        voucher_type=VoucherType.RECEIPT,
        date=dt.date(2026, 11, 11),
        party="cust-42",
        postings=[
            Posting(ledger="led-bank", side=Side.DEBIT, amount=Decimal("10")),
            Posting(ledger="led-receivable", side=Side.CREDIT, amount=Decimal("10")),
        ],
    )
    key = WriteKey.of("source_erp", voucher)

    refused = target.write_record(voucher, key)
    assert not refused.ok and refused.reason == REFUSED_MISSING_DEPENDENCY and refused.erp_id is None
    assert {(m.kind, m.source_ref) for m in refused.missing} == {
        ("ledger", "led-bank"),
        ("ledger", "led-receivable"),
        ("customer", "cust-42"),
    }
    assert "led-bank" in refused.detail and target.creates == 0, "a refused write creates nothing"

    # The caller writes what was named, then the same write goes through.
    for needed in refused.missing:
        record = (
            LedgerRecord(source_ref=needed.source_ref, name=needed.source_ref, nature=LedgerNature.ASSET)
            if needed.kind == "ledger"
            else CustomerRecord(source_ref=needed.source_ref, name="Northwind Traders")
        )
        assert target.write_record(record, WriteKey.of("source_erp", record)).ok
    written = target.write_record(voucher, key)
    assert written.ok and written.created
    assert target.write_record(voucher, key).erp_id == written.erp_id

    # A result is one thing or the other.
    with pytest.raises(ValidationError, match="carries the id"):
        WriteResult(ok=True)
    with pytest.raises(ValidationError, match="says why"):
        WriteResult(ok=False)
    with pytest.raises(ValidationError, match="created nothing"):
        WriteResult(ok=False, reason="refused_by_erp", erp_id="X-1")


def test_a_raw_record_is_the_erps_own():
    raw = RawRecord(
        kind="ledger",
        source_connector="ledgerbook",
        erp_id="42",
        data={"NAME": "Sales", "PARENT": "Income", "custom": {"UDF_1": None}},
        fetched_at=dt.datetime(2026, 11, 11, 9, 30, tzinfo=dt.UTC),
    )
    assert RawRecord.model_validate_json(raw.model_dump_json()) == raw
    assert raw.data["custom"] == {"UDF_1": None}, "nothing guessed, nothing dropped"
    with pytest.raises(ValidationError, match="unknown record kind"):
        RawRecord(kind="budget", source_connector="x", erp_id="1", fetched_at=dt.datetime(2026, 1, 1, tzinfo=dt.UTC))


# ── the gate ──────────────────────────────────────────────


def test_books_flags_must_match_the_methods():
    def result(adapter: type, check: str):
        report = check_connector(GateHost(_registry(adapter)), adapter.connector_type)
        return next(r for r in report.results if r.id == check)

    assert {"books_read", "books_write"} <= set(ALL_CHECK_IDS) and {"books_read", "books_write"} <= set(
        CHECK_DESCRIPTIONS
    )

    # Declares none of it: passes both. Declares all of it: passes both.
    for adapter in (_Stub, _Ledgerbook):
        for check in ("books_read", "books_write"):
            r = result(adapter, check)
            assert r.passed and r.level == ADOPTION, (adapter.__name__, check, r.detail)

    class _FlagNoMethod(_Stub):
        connector_type = "flag_no_method"
        capabilities = (FETCH, NORMALISE, BOOKS_WRITE, BOOKS_READ)
        books_write_kinds = frozenset({"customer"})
        books_read_kinds = frozenset({"customer"})

    class _MethodNoFlag(_Stub):
        connector_type = "method_no_flag"

        def read_records(self, kind, *, since=None):
            yield from ()

        def write_record(self, record, key):
            return WriteResult.written("1")

    class _FlagNoKinds(_Ledgerbook):
        connector_type = "flag_no_kinds"
        books_read_kinds = frozenset()
        books_write_kinds = frozenset()

    class _UnknownKind(_Ledgerbook):
        connector_type = "unknown_kind"
        books_read_kinds = frozenset({"customer", "budget"})
        books_write_kinds = frozenset({"payroll"})

    for adapter, read_says, write_says in (
        (_FlagNoMethod, "read_records overridden=False", "write_record overridden=False"),
        (_MethodNoFlag, "BOOKS_READ declared=False", "BOOKS_WRITE declared=False"),
        (_FlagNoKinds, "books_read_kinds=[]", "books_write_kinds=[]"),
        (_UnknownKind, "unknown kinds ['budget']", "unknown kinds ['payroll']"),
    ):
        read, write = result(adapter, "books_read"), result(adapter, "books_write")
        assert not read.passed and read_says in read.detail, (adapter.__name__, read.detail)
        assert not write.passed and write_says in write.detail, (adapter.__name__, write.detail)

    # "Cannot look a record up" is a statement about writes: it needs BOOKS_WRITE.
    class _NoLookupNoWrite(_Stub):
        connector_type = "no_lookup_no_write"
        capabilities = (FETCH, NORMALISE, BOOKS_NO_LOOKUP)

    class _NoLookup(_Ledgerbook):
        connector_type = "no_lookup"
        capabilities = (*_Ledgerbook.capabilities, BOOKS_NO_LOOKUP)

    assert "BOOKS_NO_LOOKUP declared without BOOKS_WRITE" in result(_NoLookupNoWrite, "books_write").detail

    # 0.9.0: a read may name a kind beside the books; a write may not, a document posts nothing.
    class _Receipts(_Ledgerbook):
        connector_type = "receipts"
        books_read_kinds = frozenset({"customer", "sales_receipt"})
        books_write_kinds = frozenset({"customer", "sales_receipt"})

    assert result(_Receipts, "books_read").passed
    assert "unknown kinds ['sales_receipt']" in result(_Receipts, "books_write").detail
    assert result(_NoLookup, "books_write").passed

    # These are adoption checks: a connector that fails one still passes the baseline,
    # and fails outright only once the host says it graduated the check.
    registry = _registry(_FlagNoMethod)
    assert check_connector(GateHost(registry), "flag_no_method").baseline_ok
    ratcheted = GateHost(registry, graduated=lambda: {"flag_no_method": frozenset({"books_write"})})
    assert [r.id for r in check_connector(ratcheted, "flag_no_method").graduated_regressions()] == ["books_write"]


# ── typing: a separate, pure step the reading connector answers ──


def _raw(kind: str = "customer", erp_id: str = "c-1", source: str = "ledgerbook", **data: object) -> RawRecord:
    return RawRecord(
        kind=kind,
        source_connector=source,
        erp_id=erp_id,
        data=data,
        fetched_at=dt.datetime(2026, 11, 11, tzinfo=dt.UTC),
    )


class _ConnectorsOwn(NotTypeable):
    """What a connector keeps: its own class, labelled, with the ``(record, reason)`` it always took."""

    def __init__(self, record: RawRecord, reason: str) -> None:
        super().__init__(record, reason, label="Ledgerbook")


def test_not_typeable_is_a_value_error_with_its_reason():
    raw = _raw(kind="voucher", erp_id="v-7")
    plain = NotTypeable(raw, "it is cancelled")
    assert isinstance(plain, ValueError)
    assert (plain.kind, plain.erp_id, plain.source_connector, plain.reason, plain.label) == (
        "voucher",
        "v-7",
        "ledgerbook",
        "it is cancelled",
        "ledgerbook",
    )
    assert str(plain) == "ledgerbook voucher 'v-7' has no typed form: it is cancelled"

    # A label names the connector as a person knows it; the record still says which connector read it.
    labelled = NotTypeable(raw, "it is cancelled", label="Ledgerbook")
    assert str(labelled) == "Ledgerbook voucher 'v-7' has no typed form: it is cancelled"
    assert labelled.source_connector == "ledgerbook" and labelled.label == "Ledgerbook"
    assert str(_ConnectorsOwn(raw, "it is cancelled")) == str(labelled)


def test_not_typeable_survives_pickling():
    """It crosses a process boundary (a worker pool, a queue) as itself, a connector's subclass included."""
    raw = _raw(kind="ledger", erp_id="l-1")
    for exc in (
        NotTypeable(raw, "it sits under no group"),
        NotTypeable(raw, "it sits under no group", label="Ledgerbook"),
        _ConnectorsOwn(raw, "it sits under no group"),
    ):
        back = pickle.loads(pickle.dumps(exc))  # noqa: S301 — the test's own object
        assert type(back) is type(exc) and str(back) == str(exc) and back.args == exc.args
        assert (back.kind, back.erp_id, back.source_connector, back.reason, back.label) == (
            exc.kind,
            exc.erp_id,
            exc.source_connector,
            exc.reason,
            exc.label,
        )


class _OwnMessage(NotTypeable):
    """A subclass that words its message itself."""

    def __init__(self, record: RawRecord, reason: str) -> None:
        super().__init__(record, reason)
        self.args = (f"cannot type {record.erp_id}: {reason}",)


class _Slotted(NotTypeable):
    __slots__ = ("company",)

    def __init__(self, record: RawRecord, reason: str, company: str) -> None:
        super().__init__(record, reason)
        self.company = company


def test_not_typeable_keeps_a_subclass_s_message_and_slots_wherever_it_is_copied():
    raw = _raw(kind="ledger", erp_id="l-1")
    own, slotted = _OwnMessage(raw, "it sits under no group"), _Slotted(raw, "it sits under no group", "Northwind")
    own.add_note("read on 1 June")
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        for exc in (own, slotted):
            for back in (pickle.loads(pickle.dumps(exc, protocol)), copy.copy(exc), copy.deepcopy(exc)):  # noqa: S301
                assert type(back) is type(exc) and back.args == exc.args and str(back) == str(exc)
                assert (back.kind, back.erp_id, back.reason) == ("ledger", "l-1", "it sits under no group")
    assert pickle.loads(pickle.dumps(own)).args == ("cannot type l-1: it sits under no group",)  # noqa: S301
    assert pickle.loads(pickle.dumps(own)).__notes__ == ["read on 1 June"]  # noqa: S301
    assert pickle.loads(pickle.dumps(slotted)).company == "Northwind"  # noqa: S301


_ASSETS = LedgerRecord(source_ref="grp-assets", name="Assets", is_group=True, nature=LedgerNature.ASSET)
_DEBTORS = LedgerRecord(
    source_ref="grp-debtors", name="Debtors", is_group=True, nature=LedgerNature.ASSET, parent="grp-assets"
)


def test_account_match_takes_exactly_one_way():
    AccountMatch(source_ref="grp-debtors")
    AccountMatch(name="Debtors")
    AccountMatch(extension="ledgerbook", key="account_type", value="receivable")

    with pytest.raises(ValidationError, match="exactly one way"):
        AccountMatch()
    with pytest.raises(ValidationError, match="exactly one way"):
        AccountMatch(source_ref="grp-debtors", name="Debtors")
    with pytest.raises(ValidationError, match="exactly one way"):
        AccountMatch(name="Debtors", extension="ledgerbook", key="account_type", value="receivable")
    for partial in ({"extension": "ledgerbook", "key": "account_type"}, {"key": "account_type", "value": "x"}):
        with pytest.raises(ValidationError, match="all three"):
            AccountMatch(**partial)
    for empty in ({"source_ref": ""}, {"name": ""}, {"extension": "ledgerbook", "key": "", "value": "x"}):
        with pytest.raises(ValidationError):
            AccountMatch(**empty)
    with pytest.raises(ValidationError, match="colour"):
        AccountMatch(name="Debtors", colour="teal")


def test_account_match_matches():
    ledger = LedgerRecord(
        source_ref="l-ar",
        name="Receivables",
        nature=LedgerNature.ASSET,
        extensions={"ledgerbook": {"account_type": "receivable", "number": 3}},
    )
    assert AccountMatch(source_ref="l-ar").matches(ledger) and not AccountMatch(source_ref="l-ap").matches(ledger)
    assert AccountMatch(name="Receivables").matches(ledger) and not AccountMatch(name="receivables").matches(ledger)
    by_type = AccountMatch(extension="ledgerbook", key="account_type", value="receivable")
    assert by_type.matches(ledger)
    assert not AccountMatch(extension="ledgerbook", key="account_type", value="payable").matches(ledger)
    # A missing namespace, a missing key, a namespace that is not a dict: no match, never an error.
    assert not AccountMatch(extension="elsewhere", key="account_type", value="receivable").matches(ledger)
    assert not AccountMatch(extension="ledgerbook", key="kind", value="receivable").matches(ledger)
    assert not by_type.matches(ledger.model_copy(update={"extensions": {"ledgerbook": "receivable"}}))
    # A value is compared as the ledger holds it.
    assert not AccountMatch(extension="ledgerbook", key="number", value="3").matches(ledger)


def test_control_facts_refuse():
    ControlFacts()  # states none
    whole = ControlFacts(
        parties=[PartyControl(party="customer", account=AccountMatch(source_ref="grp-debtors"))],
        built_in=[_ASSETS, _DEBTORS],
    )
    assert ControlFacts.model_validate(json.loads(whole.model_dump_json())) == whole

    with pytest.raises(ValidationError, match="one control account per party kind; customer"):
        ControlFacts(
            parties=[
                PartyControl(party="customer", account=AccountMatch(name="Debtors")),
                PartyControl(party="customer", account=AccountMatch(name="Receivables")),
            ]
        )
    with pytest.raises(ValidationError, match="names 'grp-assets' twice"):
        ControlFacts(built_in=[_ASSETS, _ASSETS])
    with pytest.raises(ValidationError, match="not a built_in account listed before it"):
        ControlFacts(built_in=[_DEBTORS, _ASSETS])  # the parent comes first
    with pytest.raises(ValidationError, match="not a built_in account listed before it"):
        ControlFacts(built_in=[_DEBTORS])
    # An account named by its id is the same in every company only when the ERP creates it.
    with pytest.raises(ValidationError, match="the customer control names 'grp-debtors'"):
        ControlFacts(
            parties=[PartyControl(party="customer", account=AccountMatch(source_ref="grp-debtors"))],
            built_in=[_ASSETS],
        )
    with pytest.raises(ValidationError, match="the opening difference names 'l-opening'"):
        ControlFacts(opening_difference=AccountMatch(source_ref="l-opening"))
    with pytest.raises(ValidationError):
        PartyControl(party="employee", account=AccountMatch(name="Payroll"))
    with pytest.raises(ValidationError):
        ControlFacts(built_in=[EXAMPLES["customer"]])

    # By name or by an extension value, an account need not be built in.
    ControlFacts(
        parties=[
            PartyControl(party="supplier", account=AccountMatch(extension="ledgerbook", key="type", value="payable"))
        ],
        opening_difference=AccountMatch(name="Opening Balance Adjustments"),
    )


def test_control_facts_lookups():
    facts = ControlFacts(
        parties=[
            PartyControl(party="customer", account=AccountMatch(source_ref="grp-debtors")),
            PartyControl(party="supplier", account=AccountMatch(extension="ledgerbook", key="type", value="payable")),
        ],
        built_in=[_ASSETS, _DEBTORS],
        opening_difference=AccountMatch(name="Opening Balance Adjustments"),
    )
    assert facts.control("customer") == AccountMatch(source_ref="grp-debtors")
    supplier = facts.control("supplier")
    assert supplier is not None and supplier.value == "payable"
    assert facts.control("employee") is None and ControlFacts().control("customer") is None
    assert facts.built_in_account("grp-debtors") == _DEBTORS and facts.built_in_account("Debtors") is None
    assert facts.built_in_named("Debtors") == _DEBTORS and facts.built_in_named("grp-debtors") is None


def test_control_facts_cannot_be_changed_in_place():
    """A connector's facts are one object for the whole process: what one caller does to the answer
    must not change it for the next, nor slip an account past the validator."""
    facts = _Typing().control_facts()
    assert facts is _Typing.books_control_facts and isinstance(facts, ControlFacts)
    assert isinstance(facts.parties, tuple) and isinstance(facts.built_in, tuple)
    with pytest.raises(AttributeError):
        facts.built_in.append(LedgerRecord(source_ref="zz", name="ZZ", nature=LedgerNature.ASSET))  # type: ignore[attr-defined]
    with pytest.raises(ValidationError, match="frozen"):
        facts.opening_difference = AccountMatch(name="Suspense")
    with pytest.raises(ValidationError, match="frozen"):
        facts.parties[0].party = "supplier"
    with pytest.raises(ValidationError, match="frozen"):
        facts.parties[0].account.source_ref = "grp-assets"
    assert _Typing.books_control_facts.control("customer") == AccountMatch(source_ref="grp-debtors")
    assert [a.source_ref for a in _Typing.books_control_facts.built_in] == ["grp-assets", "grp-debtors"]
    # Its JSON is what it was with lists: a description reads the same.
    assert json.loads(facts.model_dump_json())["built_in"][1]["parent"] == "grp-assets"
    assert ControlFacts.model_validate(facts.model_dump(mode="json")) == facts


class _Typing(_Ledgerbook):
    connector_type = "typing"
    books_control_facts = ControlFacts(
        parties=[PartyControl(party="customer", account=AccountMatch(source_ref="grp-debtors"))],
        built_in=[_ASSETS, _DEBTORS],
    )

    def typed_record(self, record):
        if record.kind != "customer":
            raise UnsupportedRecordKind(self.connector_type, record.kind, "type")
        if record.data.get("archived"):
            raise NotTypeable(record, "it is archived")
        named = record.data["name"]
        return CustomerRecord(source_ref=record.erp_id, name=named)


def test_the_base_adapter_types_nothing_and_states_no_facts():
    adapter = _Stub()
    raw = _raw(source="acme")
    with pytest.raises(UnsupportedRecordKind) as refused:
        adapter.typed_record(raw)
    assert refused.value.kind == "customer" and refused.value.direction == "type"
    assert str(refused.value) == "acme does not type 'customer' records"
    with pytest.raises(UnsupportedRecordKind):
        list(adapter.typed_records([raw]))
    assert adapter.control_facts() is None and BaseERPAdapter.books_control_facts is None


def test_typed_records_keeps_order_and_yields_what_has_no_typed_form():
    raws = [
        _raw(erp_id="c-1", name="Northwind Traders"),
        _raw(erp_id="c-2", archived=True),
        _raw(erp_id="c-3", name="X"),
    ]
    adapter = _Typing()
    out = list(adapter.typed_records(raws))
    assert [type(o) for o in out] == [CustomerRecord, NotTypeable, CustomerRecord]
    assert out[0].source_ref == "c-1" and out[2].source_ref == "c-3"
    assert out[1].erp_id == "c-2" and out[1].reason == "it is archived"
    with pytest.raises(NotTypeable):
        adapter.typed_record(raws[1])  # one at a time, it is raised
    # A kind the connector does not type is raised, not yielded: no record of it can be typed.
    with pytest.raises(UnsupportedRecordKind):
        list(adapter.typed_records([raws[0], _raw(kind="ledger", erp_id="l-1")]))
    assert adapter.control_facts() is _Typing.books_control_facts


def test_typing_and_control_facts_are_held_to_the_books_flags():
    def result(adapter: type, check: str):
        report = check_connector(GateHost(_registry(adapter)), adapter.connector_type)
        return next(r for r in report.results if r.id == check)

    new = {"books_typed", "books_control_facts"}
    assert new <= set(ALL_CHECK_IDS) and new <= set(CHECK_DESCRIPTIONS)

    class _StatesNone(_Typing):
        connector_type = "states_none"
        books_control_facts = ControlFacts()

    from tests.remote_fakes import LedgerlyAdapter

    # Declares none of it, or all of it (an empty ControlFacts states none, and passes): passes both.
    for adapter in (_Stub, _Typing, _StatesNone, LedgerlyAdapter):
        for check in ("books_read", "books_write", *sorted(new)):
            r = result(adapter, check)
            assert r.passed and r.level == ADOPTION, (adapter.__name__, check, r.detail)

    class _TypesWithoutFlag(_Stub):
        connector_type = "types_without_flag"

        def typed_record(self, record):
            return CustomerRecord(source_ref=record.erp_id, name="X")

    class _WritesWithoutFacts(_Stub):
        connector_type = "writes_without_facts"
        capabilities = (FETCH, NORMALISE, BOOKS_WRITE)
        books_write_kinds = frozenset({"customer"})

        def write_record(self, record, key):
            return WriteResult.written("1")

    class _FactsWithoutBooks(_Stub):
        connector_type = "facts_without_books"
        books_control_facts = ControlFacts()

    class _NotFacts(_Typing):
        connector_type = "not_facts"
        books_control_facts = {"parties": []}

    # _Ledgerbook reads books and was written before typing: it fails both.
    for adapter, check, says in (
        (_Ledgerbook, "books_typed", "typed_record overridden=False"),
        (_TypesWithoutFlag, "books_typed", "BOOKS_READ declared=False but typed_record overridden=True"),
        (_Ledgerbook, "books_control_facts", "declared=True but books_control_facts set=False"),
        (_WritesWithoutFacts, "books_control_facts", "declared=True but books_control_facts set=False"),
        (_FactsWithoutBooks, "books_control_facts", "declared=False but books_control_facts set=True"),
        (_NotFacts, "books_control_facts", "is a dict, not a ControlFacts"),
    ):
        r = result(adapter, check)
        assert not r.passed and says in r.detail, (adapter.__name__, check, r.detail)
    assert result(_WritesWithoutFacts, "books_typed").passed, "typing goes with reading, not writing"


def test_a_books_connector_written_for_0_6_passes_the_baseline():
    """The two new checks are adoption checks: a 0.6 books connector is not broken by them."""
    registry = _registry(_Ledgerbook)
    report = check_connector(GateHost(registry), "ledgerbook")
    assert report.baseline_ok
    assert {"books_typed", "books_control_facts"} <= {r.id for r in report.adoption_failures}
    ratcheted = GateHost(registry, graduated=lambda: {"ledgerbook": frozenset({"books_typed"})})
    assert [r.id for r in check_connector(ratcheted, "ledgerbook").graduated_regressions()] == ["books_typed"]


# ── beside the books (0.9.0) ─────────────────────────────


def _receipt(**changes) -> records.SalesReceiptRecord:
    fields = {
        "source_ref": "order-7",
        "number": "Shop/0007",
        "date": dt.date(2026, 11, 20),
        "party": "cust-42",
        "currency": "EUR",
        "lines": [VoucherLine(description="Espresso", item="item-1", quantity=Decimal(2), unit_price=Decimal("2.40"))],
        "payments": [
            records.ReceiptPayment(method="Cash", amount=Decimal("10"), ledger="ledger-cash"),
            records.ReceiptPayment(method="Cash", amount=Decimal("-5.20"), extensions={"is_change": True}),
        ],
        "total": Decimal("4.80"),
        "tax_total": Decimal("0.80"),
        "session": "session-move-3",
    }
    return records.SalesReceiptRecord(**{**fields, **changes})


def test_a_sales_receipt_is_a_kind_beside_the_books_not_one_of_them():
    assert records.SALES_RECEIPT == "sales_receipt"
    assert records.DOCUMENT_KINDS == ("sales_receipt",)
    assert "sales_receipt" not in RECORD_KINDS and "sales_receipt" not in RECORD_SHAPES, (
        "reading the books counts no sale twice"
    )
    assert records.KNOWN_KINDS == (*RECORD_KINDS, "sales_receipt")
    raw = RawRecord(
        kind="sales_receipt", source_connector="till", erp_id="7", data={}, fetched_at=dt.datetime(2026, 11, 20)
    )
    assert raw.kind == "sales_receipt"
    with pytest.raises(
        ValidationError, match="one of ledger, tax_code, customer, supplier, item, voucher, sales_receipt"
    ):
        RawRecord(kind="budget", source_connector="till", erp_id="7", fetched_at=dt.datetime(2026, 11, 20))
    assert "known kinds" not in str(UnsupportedRecordKind("till", "sales_receipt", "read"))


def test_a_sales_receipt_names_where_its_accounting_is_and_round_trips():
    receipt = _receipt()
    assert (receipt.kind, receipt.session, receipt.invoice, receipt.refund_of) == (
        "sales_receipt",
        "session-move-3",
        None,
        [],
    )
    assert sum(p.amount for p in receipt.payments) == receipt.total, "change is a payment below zero"
    dumped = json.loads(receipt.model_dump_json())
    assert records.parse_typed_record(dumped) == receipt
    assert dumped["total"] == "4.80" and dumped["payments"][1]["amount"] == "-5.20"
    refund = _receipt(source_ref="order-8", total=Decimal("-4.80"), refund_of=["order-7"], invoice=None)
    assert refund.refund_of == ["order-7"]
    invoiced = _receipt(invoice="inv-9")
    assert (invoiced.session, invoiced.invoice) == ("session-move-3", "inv-9")

    # A field the shape does not know is refused by name; a payment needs its method.
    with pytest.raises(ValidationError, match="postings"):
        records.SalesReceiptRecord(**{**receipt.model_dump(), "postings": []})
    with pytest.raises(ValidationError, match="method"):
        records.ReceiptPayment(method="", amount=Decimal(1))


def test_parse_record_builds_the_books_and_parse_typed_record_everything():
    receipt = json.loads(_receipt().model_dump_json())
    with pytest.raises(ValueError, match=r"'sales_receipt' \(a kind beside the books: parse_typed_record builds it\)"):
        parse_record(receipt)
    customer = CustomerRecord(source_ref="c-1", name="Northwind Traders")
    assert records.parse_typed_record(json.loads(customer.model_dump_json())) == customer
    with pytest.raises(ValueError, match="unknown record kind 'budget'; one of .*sales_receipt"):
        records.parse_typed_record({"kind": "budget"})


# ── tombstones (0.9.0) ───────────────────────────────────


def test_a_tombstone_names_a_known_kind_an_id_and_why_it_left_the_books():
    seen = dt.datetime(2026, 12, 4, 9, 0, tzinfo=dt.UTC)
    gone = records.RecordTombstone(kind="voucher", source_ref="txn-9", reason="deleted", seen_at=seen)
    assert records.RecordTombstone.model_validate_json(gone.model_dump_json()) == gone
    assert set(records.TOMBSTONE_REASONS) == {"deleted", "cancelled", "voided", "unposted"}
    assert records.RecordTombstone(kind="sales_receipt", source_ref="7", reason="cancelled", seen_at=seen)
    for bad in (
        {"kind": "invoice"},
        {"source_ref": ""},
        {"reason": "archived"},
        {"extra": 1},
    ):
        with pytest.raises(ValidationError):
            records.RecordTombstone(
                **{"kind": "voucher", "source_ref": "txn-9", "reason": "deleted", "seen_at": seen, **bad}
            )
    with pytest.raises(ValidationError):
        gone.reason = "voided"  # frozen


def test_the_base_adapter_sees_no_tombstone_and_the_flag_travels_with_the_override():
    from erp_connector_sdk.capabilities import BOOKS_TOMBSTONES

    assert _Typing().tombstone_for(_raw(kind="customer", erp_id="c-1")) is None

    def result(adapter: type):
        report = check_connector(GateHost(_registry(adapter)), adapter.connector_type)
        return next(r for r in report.results if r.id == "books_tombstones")

    assert "books_tombstones" in ALL_CHECK_IDS and "books_tombstones" in CHECK_DESCRIPTIONS

    def _gone(self, record):
        seen = dt.datetime(2026, 12, 4, tzinfo=dt.UTC)
        return records.RecordTombstone(kind=record.kind, source_ref=record.erp_id, reason="deleted", seen_at=seen)

    class _Tombstones(_Typing):
        connector_type = "tombstones"
        capabilities = (*_Typing.capabilities, BOOKS_TOMBSTONES)
        tombstone_for = _gone

    class _Undeclared(_Typing):
        connector_type = "undeclared_tombstones"
        tombstone_for = _gone

    class _FlagOnly(_Typing):
        connector_type = "flag_only"
        capabilities = (*_Typing.capabilities, BOOKS_TOMBSTONES)

    class _NoRead(_Stub):
        connector_type = "no_read"
        capabilities = (FETCH, NORMALISE, BOOKS_TOMBSTONES)
        tombstone_for = _gone

    for adapter in (_Stub, _Typing, _Tombstones):
        r = result(adapter)
        assert r.passed and r.level == ADOPTION, (adapter.__name__, r.detail)
    assert _Tombstones().tombstone_for(_raw(kind="customer", erp_id="c-1")).reason == "deleted"
    for adapter, says in (
        (_Undeclared, "declared=False but tombstone_for overridden=True"),
        (_FlagOnly, "declared=True but tombstone_for overridden=False"),
        (_NoRead, "without BOOKS_READ"),
    ):
        r = result(adapter)
        assert not r.passed and says in r.detail, (adapter.__name__, r.detail)
