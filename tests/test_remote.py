"""A host reaches a connector that runs somewhere else with the SDK alone.

The far side here is ``tests.remote_fakes``: a made-up connector served through the
SDK's own command answerer behind a fake HTTP runner. The host side is what an
application writes: a registry, a remote manifest per advertised code, the HTTPS
commander, ``authenticate_connection`` and the adapter's calls.
"""

from __future__ import annotations

import json
import subprocess
import sys
import sysconfig
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from erp_connector_sdk import host
from erp_connector_sdk.adapter import PollSkipped, authenticate_connection
from erp_connector_sdk.agent_protocol import (
    CONNECTION_FIELD,
    PROTOCOL_HEADER,
    PROTOCOL_VERSION,
    AgentCommandFailed,
    AgentCommandUnsupported,
    AgentDispatchError,
    AgentOfflineError,
    CommandType,
)
from erp_connector_sdk.bills import DuplicateBillError, PurchaseVoucher
from erp_connector_sdk.capabilities import BOOKS_READ, BOOKS_WRITE, FETCH
from erp_connector_sdk.invoice import NormalisedInvoice
from erp_connector_sdk.manifest import ConnectorManifest
from erp_connector_sdk.records import (
    REFUSED_MISSING_DEPENDENCY,
    REFUSED_UNSUPPORTED_KIND,
    ControlFacts,
    CustomerRecord,
    ItemRecord,
    LedgerNature,
    LedgerRecord,
    NotTypeable,
    RawRecord,
    UnsupportedRecordKind,
    WriteKey,
)
from erp_connector_sdk.registry import ConnectorRegistry
from erp_connector_sdk.remote import (
    HttpsCommander,
    RemoteAdapter,
    advertised_connectors,
    register_remote_connectors,
    remote_adapter_class,
    result_or_raise,
)
from erp_connector_sdk.serve import CommandAnswerer, describe_adapter
from erp_connector_sdk.types import HealthStatusEnum, StatusPayload
from erp_connector_sdk.wire import DescribeResponse
from tests.remote_fakes import TOKEN, FakeRunner, LedgerlyAdapter

REPO_ROOT = Path(__file__).resolve().parents[1]


def _host(base_url: str, runner: FakeRunner):
    """What an application does: one commander, the far side's connectors registered, one adapter."""
    commander = HttpsCommander(base_url, TOKEN, session=runner)
    registry = ConnectorRegistry()
    register_remote_connectors(registry, advertised_connectors(commander=commander), commander=commander)
    adapter = registry.get_adapter("ledgerly")()
    authenticate_connection(adapter, {}, SimpleNamespace(pk="host-connection-1"))
    return registry, adapter


@pytest.mark.parametrize("base_url", ["https://gateway.example.test", "https://agent-1.client.internal:8443"])
def test_a_host_polls_invoices_from_a_far_side_with_the_sdk_alone(base_url):
    runner = FakeRunner()
    registry, adapter = _host(base_url, runner)

    assert registry.codes() == ["ledgerly"]
    assert isinstance(adapter, RemoteAdapter) and adapter.connector_type == "ledgerly"
    assert adapter.health_check().status == HealthStatusEnum.HEALTHY

    invoices = adapter.fetch_invoices_since(datetime(2026, 6, 1, tzinfo=UTC))
    assert all(isinstance(i, NormalisedInvoice) for i in invoices)
    assert [i.erp_document_id for i in invoices] == ["inv-1001", "inv-1002", "inv-1003"]
    assert invoices[0].header["total"] == "121.005"
    # Finality is the far side connector's to judge.
    assert [adapter.is_dispatchable(i) for i in invoices] == [True, False, False]
    assert [adapter.is_cancelled(i) for i in invoices] == [False, False, True]
    adapter.commit_sync_position()
    assert runner.adapter.committed == 1

    # Every request went to this base URL, said its protocol version and carried the bearer credential.
    assert {r["url"] for r in runner.requests} == {f"{base_url}/v1/commands"}
    assert {r["headers"][PROTOCOL_HEADER] for r in runner.requests} == {PROTOCOL_VERSION}
    # No ERP credential crosses; the far side's connection is the host's id unless configured otherwise.
    assert {r["json"]["payload"][CONNECTION_FIELD] for r in runner.requests} - {""} == {"host-connection-1"}


def test_supports_answers_what_the_far_side_declares():
    runner = FakeRunner()
    _, adapter = _host("https://gateway.example.test", runner)
    # supports() sends nothing (a host asks it often): before the far side is asked, the 1.0 set answers.
    sent = len(runner.requests)
    assert adapter.supports(FETCH) and not adapter.supports(BOOKS_READ)
    assert len(runner.requests) == sent
    assert adapter.describe() is not None
    assert adapter.supports(FETCH) and adapter.supports(BOOKS_READ) and adapter.supports(BOOKS_WRITE)
    assert adapter.reads_records("customer") and not adapter.reads_records("item")
    assert adapter.writes_records("ledger") and not adapter.writes_records("voucher")
    assert [v.id for v in adapter.supported_versions] == ["api_v2"]
    # Asked once, however many questions follow.
    adapter.supports(FETCH)
    described = [r for r in runner.requests if r["json"]["command_type"] == "describe_connector"]
    assert len(described) == 2  # the host's discovery, and this adapter once


def test_every_call_arrives_as_the_same_call_on_the_far_side():
    runner = FakeRunner()
    _, adapter = _host("https://gateway.example.test", runner)
    far = runner.adapter
    since = datetime(2026, 6, 1, tzinfo=UTC)

    adapter.health_check()
    assert adapter.detect_version() is None
    adapter.fetch_invoice("inv-5")
    adapter.fetch_invoices_bulk(["inv-5", "inv-6"])
    adapter.sample_invoices(1)
    adapter.normalise({"id": "8"})
    adapter.discover_entities()
    assert [f.field_name for f in adapter.discover_extension_fields("invoice")] == ["cf_route"]
    assert adapter.write_status("inv-5", StatusPayload(status_code="submitted", timestamp=since)) is True
    assert [c[0] for c in far.calls] == [
        "health_check",
        "detect_version",
        "fetch_invoice",
        "fetch_invoices_bulk",
        "fetch_invoice",
        "fetch_invoice",
        "sample_invoices",
        "normalise",
        "discover_entities",
        "discover_extension_fields",
        "write_status",
    ]
    assert far.calls[2][1] == ("inv-5",) and far.calls[3][1] == (["inv-5", "inv-6"],)
    assert far.calls[-1][1] == ("inv-5", "submitted")


def test_a_skipped_poll_is_raised_again_as_itself():
    runner = FakeRunner()
    _, adapter = _host("https://gateway.example.test", runner)
    runner.adapter.skip_next_poll = True
    with pytest.raises(PollSkipped) as skipped:
        adapter.fetch_invoices_since(datetime(2026, 6, 1, tzinfo=UTC))
    assert skipped.value.reason == "another poller holds the lock"


def test_whole_books_read_in_pages_and_write_with_refusals():
    runner = FakeRunner()
    runner.adapter.customers = 23
    _, adapter = _host("https://gateway.example.test", runner)
    adapter.page_size = 10  # three pages

    records = list(adapter.read_records("customer"))
    assert [r.erp_id for r in records] == [f"c-{i}" for i in range(23)]
    assert records[0].data["balance"] == "10.125"
    assert sum(1 for r in runner.requests if r["json"]["command_type"] == "read_records") == 3
    with pytest.raises(UnsupportedRecordKind):
        adapter.read_records("item")

    customer = CustomerRecord(source_ref="c-1", name="Northwind Traders")
    key = WriteKey.of("tally", customer)
    first, again = adapter.write_record(customer, key), adapter.write_record(customer, key)
    assert first.ok and first.created and again.ok and not again.created and again.erp_id == first.erp_id

    child = LedgerRecord(source_ref="l-2", name="Debtors East", parent="l-1", nature=LedgerNature.ASSET)
    refused = adapter.write_record(child, WriteKey.of("tally", child))
    assert not refused.ok and refused.reason == REFUSED_MISSING_DEPENDENCY
    assert [m.source_ref for m in refused.missing] == ["l-1"]

    item = ItemRecord(source_ref="i-1", name="Widget")
    assert adapter.write_record(item, WriteKey.of("tally", item)).reason == REFUSED_UNSUPPORTED_KIND


def test_bills_are_written_through_the_far_sides_writer():
    _, adapter = _host("https://gateway.example.test", FakeRunner())
    writer = adapter.bill_writer()
    assert writer.tax_code_table == "ledgerly_tax_codes" and writer.supports_inbound_credit_note
    assert [v.name for v in writer.list_vendors()] == ["Example Supplies BV"]
    voucher = PurchaseVoucher(
        party="v-1",
        number="S-77",
        date=date(2026, 6, 1),
        currency="BHD",
        net_amount=Decimal("1.125"),
        gross_amount=Decimal("1.125"),
        payable_amount=Decimal("1.125"),
    )
    bill_id = writer.write_bill(voucher=voucher)
    assert writer.read_bill_state(bill_id) == "confirmed"
    with pytest.raises(DuplicateBillError):
        writer.write_bill(voucher=voucher)


def test_an_unreachable_far_side_is_offline_and_a_refused_token_is_said():
    runner = FakeRunner()
    _, adapter = _host("https://gateway.example.test", runner)
    runner.online = False
    assert adapter.health_check().status == HealthStatusEnum.DISCONNECTED
    with pytest.raises(AgentOfflineError):
        adapter.fetch_invoice("inv-1")

    runner.online = True
    wrong = HttpsCommander("https://gateway.example.test", "not-the-token", session=runner)
    with pytest.raises(AgentCommandFailed) as refused:
        wrong("", CommandType.HEALTH_CHECK, {}, 5)
    assert refused.value.code == "unauthorised"
    assert "not-the-token" not in repr(wrong) and "not-the-token" not in str(refused.value)


def test_a_far_side_older_than_1_1_still_answers_what_it_knows(monkeypatch):
    """A 1.0 agent answers a new command ``failed`` with ``unknown_command``; the adapter falls back."""

    def old_agent(agent_id, command, payload, timeout):
        if command not in {c.value for c in list(CommandType)[:8]}:
            raise AgentCommandFailed("unknown_command", f"No handler for {command}")
        if command == "discover_entities" and "entity" in payload:
            return {"extension_fields": [{"field_name": "x_route", "data_type": "string"}]}
        return {"invoices": []}

    monkeypatch.setattr(host, "_agent_commander", old_agent)
    monkeypatch.setattr(host, "_agent_advertiser", lambda agent_id, connector: ["STATUS_WB", "POLL"])
    adapter = RemoteAdapter()
    adapter.authenticate({"agent_id": "a-1", "remote_connector_type": "tally", CONNECTION_FIELD: "tc-1"})
    assert adapter.detect_version() is None
    assert [f.field_name for f in adapter.discover_extension_fields("invoice")] == ["x_route"]
    adapter.commit_sync_position()  # a 1.0 agent committed on its own; nothing to ask
    assert adapter.supports("STATUS_WB") and not adapter.supports("BOOKS_READ")
    assert adapter.is_dispatchable(_an_invoice()) is True
    assert not adapter.reads_records("customer")
    with pytest.raises(UnsupportedRecordKind):
        adapter.read_records("customer")


def _an_invoice() -> NormalisedInvoice:
    from tests.remote_fakes import invoice

    return invoice(1)


def test_an_alias_resolves_to_its_connectors_adapter():
    registry = ConnectorRegistry()
    registry.register(
        ConnectorManifest(code="ledgerly", aliases=("ledgerly_books",), adapter="tests.remote_fakes.LedgerlyAdapter")
    )
    assert registry.get_adapter("ledgerly_books") is registry.get_adapter("ledgerly")
    assert registry.is_registered("ledgerly_books")


_FRESH_PROBE = """
import json, sys
from importlib.util import find_spec
sys.path.insert(0, sys.argv[1])
assert find_spec("connectors") is None, "a connectors package is importable here"
from types import SimpleNamespace
from datetime import UTC, datetime
from erp_connector_sdk.adapter import authenticate_connection
from erp_connector_sdk.registry import ConnectorRegistry
from erp_connector_sdk.remote import HttpsCommander, advertised_connectors, register_remote_connectors
from remote_fakes import TOKEN, FakeRunner
runner = FakeRunner()
commander = HttpsCommander(sys.argv[2], TOKEN, session=runner)
registry = ConnectorRegistry()
register_remote_connectors(registry, advertised_connectors(commander=commander), commander=commander)
adapter = registry.get_adapter("ledgerly")()
authenticate_connection(adapter, {}, SimpleNamespace(pk="c-1"))
health = adapter.health_check()
invoices = adapter.fetch_invoices_since(datetime(2026, 6, 1, tzinfo=UTC))
print(json.dumps({"health": health.status.value, "invoices": [i.erp_document_id for i in invoices],
                  "types": sorted({type(i).__name__ for i in invoices}),
                  "urls": sorted({r["url"] for r in runner.requests})}))
"""


@pytest.mark.parametrize("base_url", ["https://gateway.example.test", "https://agent-1.client.internal"])
def test_a_fresh_environment_with_only_the_sdk_reaches_a_remote_connector(tmp_path: Path, base_url: str):
    """The SDK's own wheel-less tree on the path, its dependencies lent, nothing of any connector package."""
    venv = tmp_path / "venv"
    assert subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=False).returncode == 0  # noqa: S603
    python = venv / "bin" / "python"
    site = Path(
        subprocess.run(  # noqa: S603
            [str(python), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    )
    lent = Path(sysconfig.get_paths()["purelib"])
    (site / "lent.pth").write_text(f"{lent}\n{REPO_ROOT}\n", encoding="utf-8")
    probe = subprocess.run(  # noqa: S603
        [str(python), "-I", "-c", _FRESH_PROBE, str(REPO_ROOT / "tests"), base_url],
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
    )
    assert probe.returncode == 0, probe.stderr[-3000:]
    result = json.loads(probe.stdout.strip().splitlines()[-1])
    assert result == {
        "health": "healthy",
        "invoices": ["inv-1001", "inv-1002", "inv-1003"],
        "types": ["NormalisedInvoice"],
        "urls": [f"{base_url}/v1/commands"],
    }


def test_what_a_port_written_to_the_1_0_contract_raises_is_understood(monkeypatch):
    """A host port that raises plain AgentDispatchError, with the agent's code in its text."""
    from erp_connector_sdk.agent_protocol import AgentDispatchError

    def old_port(agent_id, command, payload, timeout):
        if command in ("commit_sync_position", "detect_version"):
            raise AgentDispatchError(f"agent answered failed: unknown_command: No handler for {command}")
        if command == "fetch_invoices_since":
            raise AgentCommandFailed("poll_skipped", "backing off")
        return {}

    monkeypatch.setattr(host, "_agent_commander", old_port)
    adapter = RemoteAdapter()
    adapter.authenticate({"agent_id": "a-1", "remote_connector_type": "tally"})
    adapter.commit_sync_position()
    assert adapter.detect_version() is None
    with pytest.raises(PollSkipped, match="backing off"):
        adapter.fetch_invoices_since(datetime(2026, 6, 1, tzinfo=UTC))


def test_an_unanswered_describe_is_not_read_as_reads_nothing(monkeypatch):
    def offline(agent_id, command, payload, timeout):
        raise AgentOfflineError("the agent is not there")

    monkeypatch.setattr(host, "_agent_commander", offline)
    adapter = RemoteAdapter()
    adapter.authenticate({"agent_id": "a-1", "remote_connector_type": "tally"})
    with pytest.raises(AgentOfflineError):
        adapter.reads_records("customer")
    with pytest.raises(AgentOfflineError):
        adapter.writes_records("customer")


def test_every_transport_failure_is_one_of_the_ports_errors():
    import requests

    from erp_connector_sdk.agent_protocol import AgentDispatchError

    class Failing:
        def __init__(self, exc):
            self.exc = exc

        def post(self, *args, **kwargs):
            raise self.exc

    unreachable = HttpsCommander("https://agent.example.test", TOKEN, session=Failing(requests.ConnectTimeout("x")))
    with pytest.raises(AgentOfflineError):
        unreachable("", "health_check", {}, 1)
    cut = HttpsCommander(
        "https://agent.example.test", TOKEN, session=Failing(requests.exceptions.ChunkedEncodingError())
    )
    with pytest.raises(AgentDispatchError):
        cut("", "health_check", {}, 1)
    slow = HttpsCommander("https://agent.example.test", TOKEN, session=Failing(requests.ReadTimeout("x")))
    with pytest.raises(AgentDispatchError) as timed_out:
        slow("", "health_check", {}, 1)
    assert not isinstance(timed_out.value, AgentOfflineError)


def test_a_remote_code_never_shadows_an_in_process_connectors_alias():
    from erp_connector_sdk.registry import ManifestConflict

    registry = ConnectorRegistry()
    registry.register(
        ConnectorManifest(code="ledgerly", aliases=("ledgerly_books",), adapter="tests.remote_fakes.LedgerlyAdapter")
    )
    with pytest.raises(ManifestConflict):
        register_remote_connectors(registry, ["ledgerly_books"])
    assert registry.canonical_code("ledgerly_books") == "ledgerly"


# ── typing and control facts (1.2) ────────────────────────


def _customer(erp_id: str, name: str = "Northwind Traders") -> RawRecord:
    return RawRecord(
        kind="customer",
        source_connector="ledgerly",
        erp_id=erp_id,
        data={"name": name},
        fetched_at=datetime(2026, 6, 1, tzinfo=UTC),
    )


def _loopback(far: LedgerlyAdapter, *, answered=None, described=None):
    """An in-process commander: the far side's own CommandAnswerer over *far*, then the port's errors.

    *answered* may change a command's result on its way back; *described* replaces the description.
    """
    answerer = CommandAnswerer()
    sent: list[str] = []

    def commander(agent_id, command, payload, timeout):
        sent.append(str(command))
        answer = answerer.answer(
            far,
            command,
            payload,
            caller="loopback",
            description=described or (lambda: describe_adapter("ledgerly", far, name="Ledgerly")),
        )
        result = result_or_raise(command, answer)
        return answered(str(command), result) if answered else result

    commander.sent = sent  # type: ignore[attr-defined]
    return commander


def _remote(commander) -> RemoteAdapter:
    adapter = remote_adapter_class("ledgerly", commander=commander)()
    adapter.authenticate({}, connection_id="host-connection-1")
    return adapter


def test_a_record_is_typed_by_the_far_sides_connector():
    runner = FakeRunner()
    _, adapter = _host("https://gateway.example.test", runner)
    in_process = LedgerlyAdapter()

    raws = list(adapter.read_records("customer"))
    assert list(adapter.typed_records(raws)) == list(in_process.typed_records(raws))
    assert adapter.typed_record(raws[0]) == in_process.typed_record(raws[0])
    assert ("typed_record", ("customer", "c-0"), {}) in runner.adapter.calls, "the far side's connector typed it"

    archived = _customer("archived")
    with pytest.raises(NotTypeable) as refused:
        adapter.typed_record(archived)
    assert (refused.value.kind, refused.value.erp_id, refused.value.reason) == (
        "customer",
        "archived",
        "it is archived",
    )
    assert refused.value.source_connector == "ledgerly"
    with pytest.raises(NotTypeable) as in_process_refused:
        in_process.typed_record(archived)
    assert str(refused.value) == str(in_process_refused.value), "labelled as the far side's connector labels it"
    assert refused.value.label == in_process_refused.value.label == "ledgerly"
    mixed = list(adapter.typed_records([raws[0], archived, raws[1]]))
    assert [type(o).__name__ for o in mixed] == ["CustomerRecord", "NotTypeable", "CustomerRecord"]

    # A kind the far side's connector does not type is raised, as in-process.
    ledger = RawRecord(
        kind="ledger", source_connector="ledgerly", erp_id="l-1", fetched_at=datetime(2026, 6, 1, tzinfo=UTC)
    )
    with pytest.raises(UnsupportedRecordKind) as unsupported:
        list(adapter.typed_records([raws[0], ledger]))
    assert unsupported.value.kind == "ledger" and unsupported.value.direction == "type"


def test_typing_is_sent_in_batches():
    commander = _loopback(LedgerlyAdapter())
    adapter = _remote(commander)
    adapter.type_batch = 2
    raws = [_customer(f"c-{i}") for i in range(5)]
    assert [r.source_ref for r in adapter.typed_records(raws)] == [f"c-{i}" for i in range(5)]
    assert commander.sent.count("type_records") == 3
    # Nothing is sent before the caller asks for the first answer.
    commander.sent.clear()
    lazy = adapter.typed_records(raws)
    assert commander.sent == []
    next(lazy)
    assert commander.sent == ["type_records"]


@pytest.mark.parametrize(
    "older",
    [
        AgentCommandUnsupported("type_records", "1.1"),  # a 1.1 far side
        AgentCommandFailed("unknown_command", "No handler for type_records"),  # a 1.0 agent
        AgentDispatchError("agent answered failed: unknown_command: No handler for type_records"),  # a 1.0 port
    ],
    ids=["1.1", "1.0", "1.0-port"],
)
def test_a_far_side_older_than_1_2_cannot_type(older):
    def commander(agent_id, command, payload, timeout):
        raise older

    adapter = _remote(commander)
    with pytest.raises(UnsupportedRecordKind, match=r"older than protocol 1\.2") as refused:
        adapter.typed_record(_customer("c-1"))
    assert refused.value.direction == "type" and refused.value.kind == "customer"
    assert refused.value.connector == "ledgerly"


def test_a_mis_assigned_answer_is_refused():
    def short(command, result):
        if command == "type_records":
            result["results"] = result["results"][:-1]
        return result

    def renamed(command, result):
        if command == "type_records":
            result["results"][1]["erp_id"] = "c-9"
        return result

    def retyped(command, result):
        if command == "type_records":
            result["results"][0]["record"]["kind"] = "supplier"
        return result

    def both(command, result):
        if command == "type_records":
            result["results"][0]["not_typeable"] = "it is archived"
        return result

    raws = [_customer("c-1"), _customer("c-2")]
    for change in (short, renamed):
        adapter = _remote(_loopback(LedgerlyAdapter(), answered=change))
        with pytest.raises(AgentDispatchError, match="records it was not asked about"):
            list(adapter.typed_records(raws))
    # An answer that does not even parse (a record typed as another kind, an outcome both typed and not)
    # is the same documented error, never pydantic's.
    for change in (retyped, both):
        adapter = _remote(_loopback(LedgerlyAdapter(), answered=change))
        with pytest.raises(AgentDispatchError, match="type_records answer is not readable by this SDK"):
            list(adapter.typed_records(raws))


def test_a_typed_record_this_sdk_cannot_read_is_a_dispatch_error():
    """A later SDK's far side may type a record with a field this one does not know: typed records
    forbid unknown fields, so the answer is refused as AgentDispatchError, as control facts are."""

    def newer(command, result):
        if command == "type_records":
            result["results"][0]["record"]["loyalty_tier"] = "gold"
        return result

    adapter = _remote(_loopback(LedgerlyAdapter(), answered=newer))
    with pytest.raises(AgentDispatchError, match="ledgerly's type_records answer is not readable") as refused:
        adapter.typed_record(_customer("c-1"))
    assert isinstance(refused.value.__cause__, ValidationError)


def test_an_outcome_without_a_label_is_named_by_the_description():
    def unlabelled(command, result):
        if command == "type_records":
            for outcome in result["results"]:
                outcome.pop("label")
        return result

    adapter = _remote(_loopback(LedgerlyAdapter(), answered=unlabelled))
    with pytest.raises(NotTypeable) as refused:
        adapter.typed_record(_customer("archived"))
    assert str(refused.value) == "Ledgerly customer 'archived' has no typed form: it is archived"
    assert refused.value.reason == "it is archived"


def test_control_facts_come_from_describe():
    runner = FakeRunner()
    _, adapter = _host("https://gateway.example.test", runner)
    assert adapter.control_facts() == LedgerlyAdapter.books_control_facts
    assert adapter.control_facts() is adapter.control_facts()
    described = [r for r in runner.requests if r["json"]["command_type"] == "describe_connector"]
    assert len(described) == 2, "the host's discovery, and this adapter once"
    assert type(adapter).books_control_facts is None, "never copied onto the class"

    # A 1.1 far side describes its connector without facts.
    def older(command, result):
        if command == "describe_connector":
            for connector in result["connectors"]:
                connector.pop("control_facts")
        return result

    assert _remote(_loopback(LedgerlyAdapter(), answered=older)).control_facts() is None

    # A 1.0 far side cannot describe at all.
    def oldest(agent_id, command, payload, timeout):
        raise AgentCommandFailed("unknown_command", f"No handler for {command}")

    assert _remote(oldest).control_facts() is None

    # Not answered: raised, never read as "states none".
    def offline(agent_id, command, payload, timeout):
        raise AgentOfflineError("the agent is not there")

    with pytest.raises(AgentOfflineError):
        _remote(offline).control_facts()

    # Facts this SDK cannot read fail control_facts() alone; the rest of the description still answers.
    far = LedgerlyAdapter()
    unreadable = describe_adapter("ledgerly", far, name="Ledgerly")
    unreadable.control_facts = {"parties": [{"party": "employee", "account": {"name": "Payroll"}}]}
    adapter = _remote(_loopback(far, described=lambda: unreadable))
    with pytest.raises(AgentDispatchError, match="control facts are not readable by this SDK"):
        adapter.control_facts()
    assert adapter.supports(BOOKS_READ) and adapter.reads_records("customer")

    # Nor do facts that are not even a JSON object.
    for shape in ([{"party": "customer"}], "debtors", 7):
        unreadable = describe_adapter("ledgerly", far, name="Ledgerly")
        unreadable.control_facts = shape
        adapter = _remote(_loopback(far, described=lambda d=unreadable: d))
        assert adapter.reads_records("customer") and adapter.writes_records("customer")
        with pytest.raises(AgentDispatchError, match="control facts are not readable by this SDK"):
            adapter.control_facts()


def test_a_relay_passes_the_far_sides_control_facts_on():
    """A CommandAnswerer over a RemoteAdapter describes what the far side described, facts included."""
    relay = _remote(_loopback(LedgerlyAdapter()))
    assert describe_adapter("ledgerly", relay).control_facts is None, "not asked yet: the 1.0 set, as capabilities"
    relay.describe()
    relayed = DescribeResponse.model_validate(
        result_or_raise("describe_connector", CommandAnswerer().answer(relay, "describe_connector", {}, caller="c"))
    ).connectors[0]
    assert BOOKS_READ in relayed.capabilities and relayed.books_read_kinds == ["customer"]
    assert ControlFacts.model_validate(relayed.control_facts) == LedgerlyAdapter.books_control_facts
    assert relay.control_facts() == LedgerlyAdapter.books_control_facts


# ── the token never goes in clear (0.10.1) ───────────────


@pytest.mark.parametrize(
    "base_url",
    [
        "https://gateway.example.test",
        "HTTPS://gateway.example.test/base/",
        "http://localhost:8000",
        "http://sub.localhost",
        "http://127.0.0.1:8000",
        "http://127.8.9.10",
        "http://[::1]:8000",
    ],
)
def test_https_and_this_machine_itself_are_accepted(base_url):
    assert HttpsCommander(base_url, TOKEN, session=object()).base_url == base_url.rstrip("/")


@pytest.mark.parametrize(
    "base_url",
    [
        "http://gateway.example.test",
        "http://192.0.2.10:8000",
        "http://localhost.example.test",
        "http://127.0.0.1.example.test",
    ],
)
def test_plain_http_to_another_host_is_refused_unless_the_caller_allows_it(base_url):
    with pytest.raises(ValueError, match="https://") as refused:
        HttpsCommander(base_url, TOKEN, session=object())
    assert "example.test" not in str(refused.value) and TOKEN not in str(refused.value), "the URL is not quoted"
    assert HttpsCommander(base_url, TOKEN, session=object(), allow_http=True).base_url == base_url


@pytest.mark.parametrize("base_url", ["ftp://gateway.example.test", "gateway.example.test", "file:///etc/hosts"])
def test_any_other_scheme_is_refused_even_when_http_is_allowed(base_url):
    with pytest.raises(ValueError, match="https://"):
        HttpsCommander(base_url, TOKEN, session=object(), allow_http=True)
