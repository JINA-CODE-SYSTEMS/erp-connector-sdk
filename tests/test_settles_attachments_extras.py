"""0.13.0: what a payment settles, files attached to a record, the fields a host keeps.

Every value here is made up.
"""

from __future__ import annotations

import base64
from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from erp_connector_sdk.adapter import authenticate_connection, with_host_extras
from erp_connector_sdk.agent_protocol import ADDED_IN, CommandType
from erp_connector_sdk.attachments import (
    MAX_ATTACHMENT_BYTES,
    Attachment,
    AttachmentContent,
    AttachmentTooLarge,
    allowed_bytes,
    check_size,
    read_bounded,
)
from erp_connector_sdk.capabilities import RECORD_ATTACHMENTS
from erp_connector_sdk.conformance.examples import example, example_data
from erp_connector_sdk.host import install_record_extras, record_extras, reset_record_extras
from erp_connector_sdk.records import (
    HOST_EXTENSIONS_KEY,
    SUPPLIER,
    VOUCHER,
    RawRecord,
    Settlement,
    SupplierRecord,
    UnsupportedRecordKind,
    VoucherRecord,
    WriteKey,
    parse_record,
)
from erp_connector_sdk.remote import RemoteAdapter, remote_adapter_class, result_or_raise
from erp_connector_sdk.serve import CommandAnswerer, describe_adapter
from erp_connector_sdk.wire import CommandResult, dump
from tests.test_purchase_side import AT, BuylyAdapter, _gate

# ── what a payment settles ──────────────────────────


def test_a_payment_names_both_bills_it_settles_and_what_it_applied_to_each():
    paid = example("payment_settling_two_bills")
    assert isinstance(paid, VoucherRecord) and paid.voucher_type == "payment"
    assert [(s.document, s.reference, s.amount) for s in paid.settles] == [
        ("bill-88017", "", Decimal("438.00")),
        (None, "INV-88042", Decimal("212.00")),
    ]
    assert sum(s.amount for s in paid.settles) == paid.gross_amount
    assert parse_record(dump(paid)) == paid, "round trips through the wire"


def test_a_payment_that_settles_nothing_says_so_and_sends_no_field():
    advance = example("payment_settling_nothing")
    assert advance.settles == []
    assert "settles" not in dump(advance), "left out at its default, so an older peer reads it"
    assert "settles" not in example_data("payment_settling_nothing")


def test_a_settlement_names_its_document_and_never_a_negative_amount():
    with pytest.raises(ValidationError, match="names the document"):
        Settlement(amount=Decimal("1"))
    with pytest.raises(ValidationError):
        Settlement(document="bill-1", amount=Decimal("-5"))
    assert Settlement(reference="B/7").amount is None, "an ERP that states no amount"


def test_a_1_3_peer_gets_no_settles_and_no_error():
    paid = example("payment_settling_two_bills")
    to_1_3 = dump(paid, peer="1.3")
    assert "settles" not in to_1_3
    assert to_1_3["payee_account" if "payee_account" in to_1_3 else "gross_amount"], "the 1.3 fields still go"
    assert "revision" in to_1_3 and "revision" not in dump(paid, peer="1.2")
    assert "settles" in dump(paid, peer="1.4") and "settles" in dump(paid)
    assert paid.fields_lost_to("1.3") == ["settles"] and paid.fields_lost_to("1.4") == []


class _Settling(BuylyAdapter):
    connector_type = "settling"

    def typed_record(self, record):
        return example("payment_settling_two_bills").model_copy(update={"source_ref": record.erp_id})


def _loopback(far, *, speaks: str = "1.4"):
    answerer = CommandAnswerer()
    newer = {str(c) for c in ADDED_IN["1.4"]}

    def commander(agent_id, command, payload, timeout):
        if speaks == "1.3" and str(command) in newer:
            return result_or_raise(command, CommandResult.unsupported(str(command)))
        if speaks == "1.3":
            payload = {**payload, "caller_protocol": "1.3"}
        answer = answerer.answer(
            far, command, payload, caller="loopback", description=lambda: describe_adapter(far.connector_type, far)
        )
        if speaks == "1.3" and str(command) == "describe_connector":
            answer = CommandResult.succeeded({**answer.result, "protocol": "1.3"})
        return result_or_raise(command, answer)

    return commander


def _remote(far, *, speaks: str = "1.4") -> RemoteAdapter:
    adapter = remote_adapter_class(far.connector_type, commander=_loopback(far, speaks=speaks))()
    adapter.authenticate({}, connection_id="far-1")
    return adapter


def test_typed_on_the_far_side_a_payment_comes_back_with_its_settlements():
    far = _Settling()
    remote = _remote(far)
    typed = remote.typed_record(
        RawRecord(kind=VOUCHER, source_connector="settling", erp_id="pay-1", data={}, fetched_at=AT)
    )
    assert [s.document or s.reference for s in typed.settles] == ["bill-88017", "INV-88042"]


def test_a_1_3_caller_reading_from_a_0_11_far_side_gets_no_settles_and_no_error():
    far = _Settling()
    answer = CommandAnswerer().answer(
        far,
        "type_records",
        {
            "records": [
                dump(RawRecord(kind=VOUCHER, source_connector="settling", erp_id="pay-1", data={}, fetched_at=AT))
            ]
        },
        caller="c",
    )
    assert answer.error is None
    result = answer.result["results"][0]["record"]
    assert "revision" not in result and "settles" not in result, "stating nothing with a 1.2 command: read as 1.2"
    stated = CommandAnswerer().answer(
        far,
        "type_records",
        {
            "records": [
                dump(RawRecord(kind=VOUCHER, source_connector="settling", erp_id="pay-1", data={}, fetched_at=AT))
            ],
            "caller_protocol": "1.3",
        },
        caller="c",
    )
    record = stated.result["results"][0]["record"]
    assert "settles" not in record and record["revision"], "a 1.3 caller gets its own fields and nothing newer"


def test_a_write_carrying_settles_is_refused_by_name_to_a_1_3_far_side():
    far = _Settling()
    remote = _remote(far, speaks="1.3")
    paid = example("payment_settling_two_bills")
    result = remote.write_record(paid, WriteKey.of("src", paid))
    assert not result.ok and "older than 1.4" in result.detail and "settles" in result.detail


# ── files attached to a record ──────────────────────

PDF = b"%PDF-1.7 made-up bill " + bytes(range(256))


class _Filing(BuylyAdapter):
    connector_type = "filing"
    capabilities = (*BuylyAdapter.capabilities, RECORD_ATTACHMENTS)
    attachment_kinds = frozenset({VOUCHER})

    def __init__(self) -> None:
        super().__init__()
        self.files = {
            ("bill-1", "att-1"): (
                Attachment(
                    attachment_id="att-1",
                    kind=VOUCHER,
                    source_ref="bill-1",
                    file_name="bill-1.pdf",
                    content_type="application/pdf",
                    size=len(PDF),
                ),
                PDF,
            ),
            ("bill-1", "att-big"): (
                Attachment(
                    attachment_id="att-big", kind=VOUCHER, source_ref="bill-1", file_name="scan.tiff", size=None
                ),
                b"x" * 2048,
            ),
        }

    def list_attachments(self, kind, source_ref):
        return [a for (ref, _), (a, _) in self.files.items() if ref == source_ref]

    def read_attachment(self, kind, source_ref, attachment_id, *, max_bytes=None):
        attachment, body = self.files[(source_ref, attachment_id)]
        check_size(attachment, max_bytes)
        chunks = (body[i : i + 100] for i in range(0, len(body), 100))
        return AttachmentContent(attachment=attachment, content=read_bounded(chunks, attachment_id, max_bytes))


def test_a_connector_lists_and_reads_an_attachment_through_the_wire():
    far = _Filing()
    remote = _remote(far)
    assert remote.lists_attachments(VOUCHER) and not remote.lists_attachments(SUPPLIER)
    listed = remote.list_attachments(VOUCHER, "bill-1")
    assert [a.file_name for a in listed] == ["bill-1.pdf", "scan.tiff"]
    assert remote.list_attachments(VOUCHER, "bill-2") == []
    content = remote.read_attachment(VOUCHER, "bill-1", "att-1")
    assert content.content == PDF and content.attachment == listed[0]
    assert f"<{len(PDF)} bytes>" in repr(content) and "PDF" not in repr(content)


def test_the_bytes_travel_as_base64_and_are_read_back_strictly():
    attachment = Attachment(attachment_id="a", kind=VOUCHER, source_ref="b")
    sent = dump(AttachmentContent(attachment=attachment, content=PDF))
    assert sent["content"] == base64.b64encode(PDF).decode("ascii")
    assert AttachmentContent.model_validate(sent).content == PDF
    with pytest.raises(ValidationError, match="base64"):
        AttachmentContent.model_validate({**sent, "content": "not base64!"})
    with pytest.raises(ValidationError, match="unknown record kind"):
        Attachment(attachment_id="a", kind="invoice", source_ref="b")


def test_a_file_over_the_limit_is_refused_with_a_reason_and_never_cut():
    far = _Filing()
    with pytest.raises(AttachmentTooLarge, match="over the limit of 100 bytes") as stated:
        far.read_attachment(VOUCHER, "bill-1", "att-1", max_bytes=100)
    assert stated.value.size == len(PDF), "refused on the size the ERP stated, before a byte was read"
    with pytest.raises(AttachmentTooLarge, match="over the limit"):
        far.read_attachment(VOUCHER, "bill-1", "att-big", max_bytes=1000)  # no size stated: stopped while reading
    remote = _remote(far)
    with pytest.raises(AttachmentTooLarge, match="over the limit of 1000 bytes"):
        remote.read_attachment(VOUCHER, "bill-1", "att-big", max_bytes=1000)
    answer = CommandAnswerer().answer(
        far,
        "read_attachment",
        {"kind": VOUCHER, "source_ref": "bill-1", "attachment_id": "att-big", "max_bytes": 1000},
        caller="c",
    )
    assert answer.error is not None and answer.error.code == "attachment_too_large" and not answer.result


def test_no_caller_gets_more_than_the_ceiling():
    assert allowed_bytes(None) == MAX_ATTACHMENT_BYTES == allowed_bytes(10 * MAX_ATTACHMENT_BYTES)
    assert allowed_bytes(10) == 10
    with pytest.raises(ValueError, match="at least one byte"):
        allowed_bytes(0)
    # Base64 of the ceiling, and a command around it, fits the 8 MiB body the agent and the service take.
    assert len(base64.b64encode(b"\0" * MAX_ATTACHMENT_BYTES)) + 64 * 1024 < 8 * 1024 * 1024


def test_a_far_side_that_sends_more_than_it_was_allowed_is_refused_here():
    class Greedy(_Filing):
        connector_type = "greedy"

        def read_attachment(self, kind, source_ref, attachment_id, *, max_bytes=None):
            attachment, body = self.files[(source_ref, "att-big")]
            return AttachmentContent(attachment=attachment, content=body)  # ignores the limit

    answer = CommandAnswerer().answer(
        Greedy(),
        "read_attachment",
        {"kind": VOUCHER, "source_ref": "bill-1", "attachment_id": "att-big", "max_bytes": 100},
        caller="c",
    )
    assert answer.error is not None and answer.error.code == "attachment_too_large"


def test_a_kind_not_declared_and_a_far_side_older_than_1_4_are_unsupported():
    far = _Filing()
    answer = CommandAnswerer().answer(far, "list_attachments", {"kind": SUPPLIER, "source_ref": "s"}, caller="c")
    assert answer.error is not None and answer.error.code == "unsupported_record_kind"
    with pytest.raises(UnsupportedRecordKind):
        _remote(far).list_attachments(SUPPLIER, "supp-7")
    with pytest.raises(UnsupportedRecordKind, match="older than protocol 1.4"):
        _remote(far, speaks="1.3").read_attachment(VOUCHER, "bill-1", "att-1")
    base = BuylyAdapter()
    assert not base.lists_attachments(VOUCHER)
    with pytest.raises(UnsupportedRecordKind):
        base.list_attachments(VOUCHER, "bill-1")
    with pytest.raises(UnsupportedRecordKind):
        base.read_attachment(VOUCHER, "bill-1", "att-1")


def test_the_gate_holds_the_flag_the_methods_and_the_kinds_together():
    assert _gate(_Filing)["record_attachments"][0]
    assert _gate(BuylyAdapter)["record_attachments"][0], "none of them: passes"

    class FlagOnly(BuylyAdapter):
        connector_type = "flagonly"
        capabilities = (*BuylyAdapter.capabilities, RECORD_ATTACHMENTS)
        attachment_kinds = frozenset({VOUCHER})

    class ListsOnly(_Filing):
        connector_type = "listsonly"
        read_attachment = BuylyAdapter.read_attachment

    for broken in (FlagOnly, ListsOnly):
        passed, detail = _gate(broken)["record_attachments"]
        assert not passed and "RECORD_ATTACHMENTS" in detail, broken
    assert describe_adapter("filing", _Filing).attachment_kinds == [VOUCHER]
    assert [c.value for c in ADDED_IN["1.4"]] == [CommandType.LIST_ATTACHMENTS, CommandType.READ_ATTACHMENT]


# ── the fields a host keeps ──────────────────────────


class _Parties(BuylyAdapter):
    connector_type = "parties"

    def authenticate(self, credentials, connection_id=None):
        return None

    def typed_record(self, record):
        return SupplierRecord(
            source_ref=record.erp_id,
            name="Northwind Traders",
            revision="12",
            extensions={"parties": {"fields": {"cf_region": "North"}}},
        )


@pytest.fixture
def host_keeps():
    asked: list[tuple[str, str, str, str]] = []

    def extras(connection_id, kind, source_ref, revision):
        asked.append((connection_id, kind, source_ref, revision))
        return {"record_status": "checked"} if source_ref == "supp-7" else None

    install_record_extras(extras)
    yield asked
    reset_record_extras()


RAW = RawRecord(kind=SUPPLIER, source_connector="parties", erp_id="supp-7", data={}, fetched_at=AT)


def test_with_no_host_records_are_unchanged():
    reset_record_extras()
    adapter = _Parties()
    authenticate_connection(adapter, {}, SimpleNamespace(pk=41))
    assert HOST_EXTENSIONS_KEY not in adapter.typed_record(RAW).extensions
    assert record_extras("41", SUPPLIER, "supp-7") == {}


def test_a_typed_supplier_carries_the_host_s_values_and_the_erp_s_own_are_untouched(host_keeps):
    adapter = _Parties()
    assert HOST_EXTENSIONS_KEY not in adapter.typed_record(RAW).extensions, "no connection known: nothing asked"
    authenticate_connection(adapter, {}, SimpleNamespace(pk=41))
    typed = adapter.typed_record(RAW)
    assert typed.extensions == {
        "parties": {"fields": {"cf_region": "North"}},
        HOST_EXTENSIONS_KEY: {"record_status": "checked"},
    }
    assert host_keeps == [("41", SUPPLIER, "supp-7", "12")], "asked once, with the record's revision"
    other = adapter.typed_record(
        RawRecord(kind=SUPPLIER, source_connector="parties", erp_id="supp-8", data={}, fetched_at=AT)
    )
    assert HOST_EXTENSIONS_KEY not in other.extensions
    assert [type(t).__name__ for t in adapter.typed_records([RAW])] == ["SupplierRecord"]
    assert next(iter(adapter.typed_records([RAW]))).extensions[HOST_EXTENSIONS_KEY] == {"record_status": "checked"}


def test_a_connector_s_own_host_key_is_never_overwritten(host_keeps):
    class Own(_Parties):
        connector_type = "own"

        def typed_record(self, record):
            return SupplierRecord(
                source_ref=record.erp_id, name="Northwind Traders", extensions={HOST_EXTENSIONS_KEY: "erp's"}
            )

    adapter = Own()
    authenticate_connection(adapter, {}, SimpleNamespace(pk=41))
    assert adapter.typed_record(RAW).extensions == {HOST_EXTENSIONS_KEY: "erp's"}


def test_through_a_remote_adapter_the_values_are_this_side_s(host_keeps):
    remote = _remote(_Parties())
    authenticate_connection(remote, {}, SimpleNamespace(pk="host-9"))
    typed = remote.typed_record(RAW)
    assert typed.extensions[HOST_EXTENSIONS_KEY] == {"record_status": "checked"}
    assert host_keeps[-1][0] == "host-9"


def test_a_host_whose_store_fails_loses_no_record(caplog):
    def broken(*_):
        raise RuntimeError("the host's database is down")

    install_record_extras(broken)
    try:
        record = SupplierRecord(source_ref="supp-7", name="Northwind Traders")
        assert with_host_extras(record, "41") is record
        assert "record_extras" in caplog.text
    finally:
        reset_record_extras()
