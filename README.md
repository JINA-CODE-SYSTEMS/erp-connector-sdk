# erp-connector-sdk

The contract an ERP connector is built on.

A **connector** is a small package that knows how to talk to one ERP (an
accounting or business system such as Odoo, Business Central or QuickBooks): how
to log in to it, how to read its invoices, how to hand each one on in a
standard shape, and, if it can, how to write a status back. A connector knows
nothing about what its output is used for. The program that runs it is its
**host**: the host stores the connection's credentials, schedules the polls,
and decides what happens to a document once the connector has handed it over.

This package is everything a connector may depend on, and everything a host
needs to run any connector built on it. It imports no web framework and no task
queue.

## The contract in one page

A connector is four things. Only the first two are code you must write.

**1. An adapter**: a subclass of `erp_connector_sdk.adapter.BaseERPAdapter`.

| Method | What it does |
| --- | --- |
| `authenticate(credentials, connection_id=None)` | Opens a session with the ERP and returns an `AuthSession`. `connection_id` is the host's id for the stored connection; declare it if the connector keeps state per connection (a sync cursor, a refreshed token) |
| `health_check()` | Pings the ERP and returns a `HealthStatus` |
| `fetch_invoice(document_id)`, `fetch_invoices_since(since)`, `fetch_invoices_bulk(document_ids)` | Read documents and return them as `NormalisedInvoice` |
| `discover_entities()`, `discover_extension_fields(entity)` | Say what the ERP holds, including its custom fields |
| `sample_invoices(count=20)` | A sample of recent documents, for a host to look at before going live |
| `normalise(raw_data)` | One raw ERP record to a `NormalisedInvoice` |

And three class attributes:

- `connector_type`: the connector's code, e.g. `"plainbooks"`.
- `capabilities`: the flags it declares, from `erp_connector_sdk.capabilities`
  (`FETCH`, `NORMALISE`, `POLL`, `EVENT`, `STATUS_WB`, `ERROR_WB`, `MC`, …). A
  flag is a promise about the connector's own code: declaring `STATUS_WB`
  without overriding `write_status` fails the gate, and so does the reverse.
- `supported_versions`: the versions of the ERP it is claimed to work against,
  as `SourceVersion` entries.

Everything else has a default that is safe to inherit. Override what the ERP
can do better:

- `is_dispatchable(normalised)`: **only a final document is handed on.** A
  draft may be fetched for preview, never sent. Every connector should answer
  from its ERP's own finality signal (a posted state, a sent flag).
- `is_cancelled(normalised)`: the ERP voided the document.
- `write_status(document_id, status)` and `write_error(document_id, error)`:
  write back what happened to the document.
- `resolve_company_context(raw)` and `resolve_branch_key(raw)`: which company,
  or which branch, issued the document, for an ERP instance that holds several.
- `read_records(kind)`, `typed_record(record)` and `write_record(record, key)`:
  whole books (customers, suppliers, items, ledgers, tax codes, vouchers), for a
  connector that moves more than invoices. Each travels with a flag and a class
  attribute: `BOOKS_READ` with `books_read_kinds` (the kinds it reads and types),
  `BOOKS_WRITE` with `books_write_kinds`, and either one with
  `books_control_facts`. See `erp_connector_sdk.records`, and
  [Whole books](#whole-books-reading-typing-and-control-facts) below.
- The purchase side (0.10.0): `read_records(kind, cursor=...)` reads what changed
  since a cursor and says where the next read starts; `tombstone_for(raw)` names a
  record the ERP deleted, cancelled or voided; `write_record_status(kind,
  source_ref, status)` writes a host's status onto a supplier or a purchase
  voucher; `read_totals(kind, period)` answers the ERP's own per-party totals. See
  [The purchase side](#the-purchase-side-changes-bank-accounts-statuses-and-totals).
- 0.13.0: a payment names the documents it settles (`VoucherRecord.settles`); a
  connector that declares `RECORD_ATTACHMENTS` lists and reads the files attached to
  a record; and a host hands back fields it keeps for a record the ERP cannot hold
  (`host.install_record_extras`), under `extensions["host"]`. See
  [Settled bills, attached files and fields a host keeps](#settled-bills-attached-files-and-fields-a-host-keeps).

The flags, in one line each:

| Flag | The connector... |
| --- | --- |
| `FETCH`, `NORMALISE` | reads documents and normalises them (every invoice connector) |
| `POLL`, `EVENT` | learns of new documents by polling, or from its ERP's webhooks |
| `MANUAL_PULL` | lists recent documents for a person to pick from by hand |
| `STATUS_WB`, `ERROR_WB` | writes a status, or an error, back to the ERP (overrides `write_status` / `write_error`) |
| `MC`, `BRANCH_KEY` | says which company, or which branch, issued a document (overrides `resolve_company_context` / `resolve_branch_key`) |
| `SELLER_ADDR_PER_INVOICE` | emits each invoice's own issuing address, not one address for the company |
| `DISCOVERY` | says what the ERP holds, custom fields included (`discover_entities`) |
| `FETCH_BY_REFERENCE` | looks one document up by its number or the ERP's record id |
| `INBOUND_WRITE` | writes received bills into its ERP instead of reading invoices (`erp_connector_sdk.bills`) |
| `BOOKS_READ`, `BOOKS_WRITE`, `BOOKS_NO_LOOKUP` | reads, or writes, whole books; cannot find a record it already wrote |
| `BOOKS_TOMBSTONES` | answers a record it read that left the books as a `RecordTombstone` (`tombstone_for`) |
| `BOOKS_CURSOR` | reads a kind from a cursor (its `read_records` takes `cursor`); a tombstone takes a record's place there |
| `RECORD_STATUS_WB` | writes a status onto a supplier or a purchase voucher (overrides `write_record_status`, names `record_status_kinds`) |
| `BOOKS_TOTALS` | answers per-party totals of a voucher type for a period (overrides `read_totals`, names `books_totals_kinds`) |

**Typing and control facts.** A read returns the ERP's own record, raw. Typing
it is a separate step the same connector answers: `typed_record(raw)` is pure (no
I/O, and it needs no `authenticate` first), so a caller can type a record it
stored long after the read, and raises `NotTypeable` with a reason a person reads
for a record that has no typed form (a cancelled transaction, another connector's
record). `typed_records(raws)` types many and yields each `NotTypeable` in place.
What is the same in every company the ERP holds (the account each party kind's
balance sits on, the accounts the ERP is created with, where an opening-balance
difference goes) is a `ControlFacts` in the class attribute `books_control_facts`.
It is frozen, one object for the whole process. `describe_connector` carries it,
so a remote adapter's `control_facts()` asks the far side once.

**2. A normalised invoice**: `erp_connector_sdk.invoice.NormalisedInvoice`
carries the ERP's own data in a fixed set of buckets (`header`, `lines`,
`customer`, `vendor`, `vat_entries`, `extensions`, …), keeping the ERP's field
names. A connector does not decide what a field *means*; the host does. A
`BaseNormaliser` subclass (`erp_connector_sdk.normaliser`) builds one from a
declared `FIELD_MAP`, so most normalisers are a table, not code.

Two rules about data hold everywhere:

- **Never guess.** A value the connector cannot read or derive is flagged for a
  person to look at (`erp_connector_sdk.review_flags`), not filled in.
- **Amounts keep the ERP's precision.** Use `erp_connector_sdk.money`; never
  round to two places on the way through.

**3. A manifest**: `erp_connector_sdk.manifest.ConnectorManifest` says what the
connector is and where its parts are (adapter, normaliser, client factory, …).
A host registers it in a `ConnectorRegistry` and reads everything else from
there. A manifest names nothing about any host.

**4. A capability declaration**: a `CAPABILITIES.md` beside the adapter, which
says in words what the flags say in code, and carries a few machine-read rows
(`supported_versions: [...]`, `readiness_tier: ...`).

What a connector needs from its host (a cache, sync cursors, a lock, a setting,
where to save a refreshed token) it asks through the ports in
`erp_connector_sdk.host`. Each port works with no host installed, so a connector
runs in a test, or on a customer's own machine, with nothing around it. A host
installs the ones it needs ([What a host installs](#what-a-host-installs)).

Helpers for reaching an ERP are in `erp_connector_sdk.toolkit`: HTTP sessions
that refuse anything below TLS 1.2, an OAuth2 client, a per-connection rate
limiter, a GraphQL transport and webhook signature checks.

When a connector calls an address it did not choose (a URL a customer typed, a
reference a remote service published, a redirect), `erp_connector_sdk.outbound`
judges it: `check_url` and `check_host` before the call, `check_peer` on each
connection right after it is made, both on `address_refusal`. Strict by default,
only public addresses; `allow_private=True` lets a program on a customer's own
machine reach that customer's network too. Cloud metadata services are refused
in both modes. A refusal is `OutboundRefused`, a `ValueError`. See
[Calling an address someone else chose](#calling-an-address-someone-else-chose).

## A small complete connector

Plainbooks is a made-up ERP with a JSON API: `GET /invoices` lists invoices,
`GET /invoices/{id}` reads one, and `POST /invoices/{id}/status` records what
happened to it. This is the whole connector. The tests of this repository write
these files to disk and run the conformance gate over them, so they pass it.

<!-- file: plainbooks/__init__.py -->
```python
"""Plainbooks: a connector for a made-up ERP."""
```

<!-- file: plainbooks/adapter.py -->
```python
"""The Plainbooks adapter: reads invoices over Plainbooks' JSON API and writes a status back."""

from __future__ import annotations

import time
from datetime import UTC, datetime

from erp_connector_sdk.adapter import BaseERPAdapter
from erp_connector_sdk.auth import AuthenticationError, AuthSession
from erp_connector_sdk.capabilities import FETCH, NORMALISE, POLL, STATUS_WB
from erp_connector_sdk.invoice import NormalisedInvoice
from erp_connector_sdk.normaliser import BaseNormaliser
from erp_connector_sdk.toolkit.http import secure_session
from erp_connector_sdk.types import (
    EntityMetadata,
    FieldMetadata,
    HealthStatus,
    HealthStatusEnum,
    StatusPayload,
)
from erp_connector_sdk.versions import SourceVersion


class PlainbooksNormaliser(BaseNormaliser):
    """Where each value sits in a Plainbooks invoice. The base class does the rest."""

    CONNECTOR_CODE = "plainbooks"
    FIELD_MAP = {
        "erp_document_id": "id",
        "erp_document_type": "type",
        "header": {"number": "number", "issue_date": "date", "status": "status", "total": "total"},
        "lines_path": "lines",
        "line": {"description": "text", "quantity": "qty", "unit_price": "price", "amount": "amount"},
        "customer": {"name": "customer.name", "tax_number": "customer.tax_no", "email": "customer.email"},
        "currency": {"code": "currency"},
    }


class PlainbooksAdapter(BaseERPAdapter):
    connector_type = "plainbooks"
    capabilities = (FETCH, NORMALISE, POLL, STATUS_WB)
    supported_versions = (SourceVersion("api_v1", "Plainbooks API v1", kind="api_version"),)

    def __init__(self) -> None:
        self._session = secure_session()
        self._base_url = ""
        self._connection_id: str | None = None
        self._normaliser = PlainbooksNormaliser()

    # ── authentication ────────────────────────────────────

    def authenticate(self, credentials: dict, connection_id: str | None = None) -> AuthSession:
        token = credentials.get("api_token")
        if not token:
            raise AuthenticationError("Plainbooks needs an api_token")
        self._base_url = credentials.get("base_url", "https://api.plainbooks.example")
        self._session.headers["Authorization"] = f"Bearer {token}"
        self._connection_id = connection_id
        return AuthSession(access_token=token)

    def health_check(self) -> HealthStatus:
        started = time.monotonic()
        response = self._session.get(f"{self._base_url}/ping", timeout=10)
        return HealthStatus(
            status=HealthStatusEnum.HEALTHY if response.ok else HealthStatusEnum.DISCONNECTED,
            latency_ms=int((time.monotonic() - started) * 1000),
            checked_at=datetime.now(UTC),
        )

    # ── reading invoices ──────────────────────────────────

    def _get(self, path: str, **params: str) -> dict:
        response = self._session.get(f"{self._base_url}{path}", params=params, timeout=30)
        response.raise_for_status()
        return response.json()

    def fetch_invoice(self, document_id: str) -> NormalisedInvoice:
        return self.normalise(self._get(f"/invoices/{document_id}"))

    def fetch_invoices_since(self, since: datetime) -> list[NormalisedInvoice]:
        page = self._get("/invoices", changed_since=since.isoformat())
        return [self.normalise(raw) for raw in page["invoices"]]

    def fetch_invoices_bulk(self, document_ids: list[str]) -> list[NormalisedInvoice]:
        return [self.fetch_invoice(document_id) for document_id in document_ids]

    def sample_invoices(self, count: int = 20) -> list[NormalisedInvoice]:
        page = self._get("/invoices", limit=str(count))
        return [self.normalise(raw) for raw in page["invoices"]]

    def normalise(self, raw_data: dict) -> NormalisedInvoice:
        return self._normaliser.normalise(raw_data)

    def is_dispatchable(self, normalised: NormalisedInvoice) -> bool:
        # Plainbooks marks an invoice "final" when it is issued. A draft is never handed on.
        return normalised.header.get("status") == "final" and normalised.erp_document_type == "invoice"

    # ── what the ERP holds ────────────────────────────────

    def discover_entities(self) -> list[EntityMetadata]:
        return [EntityMetadata(entity_name="invoice", extension_fields=self.discover_extension_fields("invoice"))]

    def discover_extension_fields(self, entity: str) -> list[FieldMetadata]:
        fields = self._get(f"/custom-fields/{entity}")["fields"]
        return [FieldMetadata(field_name=f["key"], data_type=f["type"], is_extension=True) for f in fields]

    # ── writing back ──────────────────────────────────────

    def write_status(self, document_id: str, status: StatusPayload) -> bool:
        response = self._session.post(
            f"{self._base_url}/invoices/{document_id}/status",
            json={"status": status.status_code, "note": status.status_detail},
            timeout=30,
        )
        return response.ok
```

<!-- file: plainbooks/CAPABILITIES.md -->
```markdown
# Plainbooks capability declaration

- Transport: HTTPS, JSON. Auth: a bearer API token.
- Ingestion: polling (`POLL`), by `changed_since`.
- Finality: an invoice is handed on only when its status is `final`.
- Documents: invoices. Credit notes are not read yet.
- Write-back: a status per invoice (`STATUS_WB`). Errors are not written back.
- Whole books (`plainbooks/books.py`): customers are read and typed (`BOOKS_READ`). Nothing is written.

supported_versions: [api_v1]
readiness_tier: fixtures_only
```

The fixtures prove the connector against each version it declares, in three
flows: what the API sends (`fetch`), what `normalise()` is given (`normalise`),
and a failure (`error`). The manifest says where each file came from.

<!-- file: plainbooks/tests/fixtures/MANIFEST.json -->
```json
{
  "connector": "plainbooks",
  "fixtures": [
    {"path": "api_v1/fetch/list_invoices.json", "source_version": "api_v1", "flow": "fetch",
     "provenance": "hand_authored", "notes": "Written from the Plainbooks API v1 reference, GET /invoices."},
    {"path": "api_v1/fetch/list_customers.json", "source_version": "api_v1", "flow": "fetch",
     "provenance": "hand_authored", "notes": "Written from the Plainbooks API v1 reference, GET /customers."},
    {"path": "api_v1/normalise/final_invoice.json", "source_version": "api_v1", "flow": "normalise",
     "provenance": "hand_authored", "notes": "One invoice from the list above."},
    {"path": "api_v1/error/unauthorised.json", "source_version": "api_v1", "flow": "error",
     "provenance": "hand_authored", "notes": "The API's answer to a revoked token."}
  ]
}
```

<!-- file: plainbooks/tests/fixtures/api_v1/normalise/final_invoice.json -->
```json
{
  "id": "inv-1001", "type": "invoice", "number": "PB-1001", "date": "2026-06-01", "status": "final",
  "currency": "EUR", "total": "121.00",
  "customer": {"name": "Example Customer Ltd", "tax_no": "XX000000001", "email": "billing@customer.example"},
  "lines": [{"text": "Consulting, one hour", "qty": "1", "price": "100.00", "amount": "100.00"}]
}
```

<!-- file: plainbooks/tests/fixtures/api_v1/fetch/list_invoices.json -->
```json
{"invoices": [{"id": "inv-1001", "type": "invoice", "number": "PB-1001", "status": "final"}]}
```

<!-- file: plainbooks/tests/fixtures/api_v1/fetch/list_customers.json -->
```json
{"customers": [
  {"id": "cus-1", "name": "Example Customer Ltd", "tax_no": "XX000000001", "currency": "EUR"},
  {"id": "cus-2", "name": "Northwind Traders", "archived": true}
]}
```

<!-- file: plainbooks/tests/fixtures/api_v1/error/unauthorised.json -->
```json
{"error": "unauthorised", "message": "The API token is not valid."}
```

The manifest a host finds the connector by, and the entry point that publishes
it. A host that installs the package finds it with no code of its own (see
[Hosting connectors](#hosting-connectors-from-install-to-a-polled-invoice)).

<!-- file: plainbooks/manifest.py -->
```python
"""What Plainbooks is, for a host's registry. Importing this imports none of the connector's code."""

from erp_connector_sdk.manifest import ConnectorManifest

MANIFEST = ConnectorManifest(
    code="plainbooks",
    name="Plainbooks",
    adapter="plainbooks.adapter.PlainbooksAdapter",
    normaliser="plainbooks.adapter.PlainbooksNormaliser",
)
```

<!-- file: pyproject.toml -->
```toml
[project]
name = "plainbooks-connector"
version = "0.1.0"
dependencies = ["erp-connector-sdk>=0.8,<0.9"]

[project.entry-points.erp_connectors]
plainbooks = "plainbooks.manifest:MANIFEST"
```

## Running the conformance gate

The gate is what makes connectors interchangeable: every connector is held to
the same checks. It is static. It reads what a connector declares and ships,
and does not call the ERP. Run it against your own connector with no host at
all, from the directory that holds the `plainbooks` package:

<!-- run: gate -->
```python
from erp_connector_sdk.conformance import GateHost, check_connector
from erp_connector_sdk.registry import ConnectorRegistry
from plainbooks.manifest import MANIFEST

registry = ConnectorRegistry()
registry.register(MANIFEST)

report = check_connector(GateHost(registry), "plainbooks")
for result in report.results:
    print("pass" if result.passed else "FAIL", result.level, result.id, result.detail)

assert report.baseline_ok, report.baseline_failures
assert not report.adoption_failures, report.adoption_failures
```

There are two tiers of check:

- **BASELINE** must pass: the connector is registered, is a concrete
  `BaseERPAdapter`, declares capabilities, can fetch and normalise, and
  declares `ERROR_WB` exactly when it overrides `write_error`.
- **ADOPTION** is reported: a `CAPABILITIES.md`, a finality hook, an ingestion
  mode, status write-back, consistent multi-company and branch declarations,
  whole-books declarations, declared versions, and fixtures for every flow of
  every declared version. A host may *graduate* a connector on any of these
  (`GateHost(graduated=...)`), and from then on a regression fails.

The gate finds a connector's files beside its adapter's module: the
`CAPABILITIES.md` in the same directory, the fixtures under `tests/fixtures/`
there, one directory per declared version, as laid out above.

A host tells the gate the few facts only it knows through `GateHost`: which
connectors it can write received bills into (`inbound_writer_codes`), which
checks each connector has graduated (`graduated`), and where its own evidence
files are (`platform_evidence`, `readiness_files`). Left out, each reads as the
cautious answer.

## Whole books: reading, typing and control facts

A connector that moves more than invoices reads the rest of the books too. A
read answers the ERP's own record, raw (`RawRecord`); typing it into one of the
six shapes of `erp_connector_sdk.records` is a separate, pure step the same
connector answers. This subclass adds customers to Plainbooks:

<!-- file: plainbooks/books.py -->
```python
"""Plainbooks' customers, read and typed as whole books."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime

from erp_connector_sdk.capabilities import BOOKS_READ
from erp_connector_sdk.records import (
    CUSTOMER,
    AccountMatch,
    BookRecord,
    ControlFacts,
    CustomerRecord,
    LedgerNature,
    LedgerRecord,
    NotTypeable,
    PartyControl,
    RawRecord,
    TaxRegistration,
)
from plainbooks.adapter import PlainbooksAdapter


class PlainbooksBooksAdapter(PlainbooksAdapter):
    capabilities = (*PlainbooksAdapter.capabilities, BOOKS_READ)
    books_read_kinds = frozenset({CUSTOMER})
    # What is the same in every Plainbooks company: it is created with these two accounts,
    # every customer's balance sits on the first, and an opening-balance difference goes to the second.
    books_control_facts = ControlFacts(
        parties=(PartyControl(party=CUSTOMER, account=AccountMatch(source_ref="1200")),),
        built_in=(
            LedgerRecord(source_ref="1200", name="Receivables", code="1200", nature=LedgerNature.ASSET),
            LedgerRecord(source_ref="3999", name="Opening balance difference", code="3999", nature=LedgerNature.EQUITY),
        ),
        opening_difference=AccountMatch(source_ref="3999"),
    )

    def read_records(self, kind: str, *, since: datetime | None = None) -> Iterator[RawRecord]:
        if not self.reads_records(kind):
            return super().read_records(kind, since=since)  # raises UnsupportedRecordKind
        params = {"changed_since": since.isoformat()} if since else {}
        fetched_at = datetime.now(UTC)
        rows = self._get("/customers", **params)["customers"]
        return iter(
            [
                RawRecord(kind=kind, source_connector="plainbooks", erp_id=row["id"], data=row, fetched_at=fetched_at)
                for row in rows
            ]
        )

    def typed_record(self, record: RawRecord) -> BookRecord:
        # Pure: no call to Plainbooks, so a record stored long ago types the same way.
        if not self.reads_records(record.kind):
            return super().typed_record(record)  # raises UnsupportedRecordKind
        if record.source_connector != "plainbooks":
            raise NotTypeable(record, f"it was read by {record.source_connector!r}, not by Plainbooks")
        if record.data.get("archived"):
            raise NotTypeable(record, "it is archived in Plainbooks")
        name = record.data.get("name")
        if not isinstance(name, str) or not name:
            raise NotTypeable(record, "it has no name")
        tax_no = record.data.get("tax_no")
        return CustomerRecord(
            source_ref=record.erp_id,
            name=name,
            currency=record.data.get("currency", ""),
            tax_registrations=[TaxRegistration(scheme="tax_no", value=tax_no)] if tax_no else [],
        )
```

Typing needs no `authenticate`, so it can be tried on records alone. Here they
are the two customers of the fixture above, as a host might have stored them
after a read:

<!-- run: books -->
```python
import json
from datetime import UTC, datetime

from erp_connector_sdk.records import CUSTOMER, NotTypeable, RawRecord
from plainbooks.books import PlainbooksBooksAdapter

with open("plainbooks/tests/fixtures/api_v1/fetch/list_customers.json") as fixture:
    rows = json.load(fixture)["customers"]
stored = [
    RawRecord(kind=CUSTOMER, source_connector="plainbooks", erp_id=row["id"], data=row, fetched_at=datetime.now(UTC))
    for row in rows
]

adapter = PlainbooksBooksAdapter()
# typed_records yields a NotTypeable in place of a record with no typed form, and carries on.
for outcome in adapter.typed_records(stored):
    if isinstance(outcome, NotTypeable):
        print("not typed:", outcome.erp_id, outcome.reason)
    else:
        print("typed:", outcome.kind, outcome.source_ref, outcome.name)

# One record at a time, typed_record raises it instead.
try:
    adapter.typed_record(stored[1])
except NotTypeable as refused:
    print("refused:", refused.reason)

facts = adapter.control_facts()  # the class attribute, so no call to Plainbooks either
print("customers' balances sit on", facts.control(CUSTOMER).source_ref)
print("built in:", [account.name for account in facts.built_in])
print("opening difference goes to", facts.opening_difference.source_ref)
```

Reading needs a session, as any call to the ERP does:
`adapter.read_records(CUSTOMER)` after `authenticate`. Asked for a kind it does
not read, a connector raises `UnsupportedRecordKind` (ask `reads_records(kind)`
first); a record it reads but cannot type raises `NotTypeable`, never a
`KeyError`. Writing is `write_record(record, key)` with `books_write_kinds` and
`BOOKS_WRITE`; its docstring says how a write sent twice finds the first one.

Beside the books there is one more kind, `sales_receipt` (0.9.0): a sale rung
up at a till, with its lines, its payments and the receipts it refunds. It posts
nothing itself. It names the voucher that holds its accounting, the session's
or the day's entry (`session`) or its own invoice (`invoice`), so a host counts
sales from vouchers or from receipts, never both. It is in `KNOWN_KINDS` and not
in `RECORD_KINDS`: a caller reading `RECORD_KINDS` still has exactly the books.
A connector lists it in `books_read_kinds` and types it like any other kind; it
is never written.

A record can leave the books: the ERP deleted, cancelled or voided it, or a
posted entry was reset to draft. A connector that declares `BOOKS_TOMBSTONES`
answers `tombstone_for(record)` with a `RecordTombstone` (`kind`, `source_ref`,
`reason`, `seen_at`) for such a record, so a host that stored it learns it is
gone without reading a `NotTypeable`'s sentence. Ask it of each raw record
before typing it; `typed_record` still raises `NotTypeable` for one. It is
pure. A remote adapter answers `None`: its tombstones arrive in a cursor read
(0.10.0, below).

## The purchase side: changes, bank accounts, statuses and totals

From 0.10.0 a host can read the buying half of the books as fully as the selling
half, and check that what it read is complete.

- **A cursor read.** `read_records(kind, cursor=c)` answers a `RecordStream`: the
  records changed since `c` (`records.FROM_THE_START`, the empty string, reads the
  whole kind) and, read to its end, `next_cursor`. The host keeps the cursor with
  `books_cursor.commit(connection_id, stream)`, through the cursor-store port, once
  it has dealt with every record; a commit moves the cursor only on from where its
  read started, so of two overlapping reads the slower never moves it back. A
  connector writes its read as a generator that `return`s the next cursor. A read
  without a cursor is as before. `read_records(kind, since=...)` still works and
  warns: it is removed in 1.0.0. `stream.complete` says whether the read reached
  the end of what changed; a read that stopped short keeps its cursor.
- **A revision on every record.** Every typed record and every tombstone carries
  `revision`, the ERP's own change counter for that record (Tally's alteration id,
  Zoho's time of change): comparable for one record, opaque across records, empty
  where the ERP keeps none.
- **Tombstones.** In a cursor read, a record the ERP deleted, cancelled or voided
  is a `RecordTombstone(kind, source_ref, reason, seen_at)`, `reason` one of
  `deleted`, `cancelled`, `voided`, `unposted`, in its place among the records, not a record
  whose typing raises `NotTypeable`. `typed_records` passes a tombstone through.
- **Bank accounts.** `SupplierRecord.bank_accounts` is a list of `BankAccount`
  (holder, institution, country, currency, iban, account_number, routing_code,
  source_ref), and a payment voucher's `payee_account` is the one it was paid to,
  in the names `bills.PurchaseVoucher` uses. The number is whole in the typed
  record. A `repr`, a log line and an error's text show it by its last four
  characters only (`records.last_four`).
- **Header totals.** A voucher may state `net_amount`, `tax_amount` and
  `gross_amount`, as the ERP states them for the whole document. A line's
  `amount` is always net of tax; its tax is the line's `tax_amount`.
- **A status on a record.** `write_record_status(kind, source_ref, RecordStatus(code,
  label, detail, link, at, severity), expected_revision=None)` writes the host's words
  onto the record whose id in the ERP is `source_ref`, and answers a `WriteResult`:
  `ok` with the record's `revision` after the write, or refused with a reason. With
  `expected_revision`, a record that moved on since the host read it is refused
  `changed`, never written over. The connector adds no words of its own. `write_status`, for a sales invoice, is unchanged; its
  `StatusPayload` gained an optional `link`.
- **Totals.** `read_totals(kind, period, group_by="party")` answers a list of
  `RecordTotal(kind, party, period, count, net, tax, gross, currency)` from the
  ERP's own report, `kind` a voucher type (`purchase`, `debit_note`, ...). A figure
  the report does not state is `None`, never worked out.

Each comes with its flag, and the gate holds each flag and its method to each
other in both directions. `erp_connector_sdk.conformance.examples` holds one
example of each shape as JSON: a purchase bill, a payment with its payee account,
a supplier with two bank accounts, a tombstone and a totals reply.

<!-- run: purchases -->
```python
from datetime import UTC, datetime

from erp_connector_sdk import books_cursor
from erp_connector_sdk.conformance.examples import example
from erp_connector_sdk.records import FROM_THE_START, RawRecord, RecordStream, RecordTombstone

seen = datetime(2026, 12, 1, tzinfo=UTC)


def changes_since(cursor):
    # What a connector's cursor read is: a generator that yields the changes and returns the next cursor.
    yield RawRecord(kind="voucher", source_connector="plainbooks", erp_id="bill-2201", fetched_at=seen)
    yield RecordTombstone(kind="voucher", source_ref="bill-2188", reason="cancelled", seen_at=seen)
    return "17"


stream = RecordStream("voucher", books_cursor.stored("connection-1", "voucher"), changes_since(FROM_THE_START))
for change in stream:
    if isinstance(change, RecordTombstone):
        print("gone:", change.source_ref)
    else:
        print("changed:", change.erp_id)
kept = books_cursor.commit("connection-1", stream)
print("kept:", kept, "next read from", books_cursor.stored("connection-1", "voucher"))

supplier = example("supplier_with_two_bank_accounts")
print(supplier.name, [account.masked() for account in supplier.bank_accounts])
print(example("totals_reply").totals[0].gross, "for", example("totals_reply").totals[0].party)
```

## Settled bills, attached files and fields a host keeps

From 0.13.0 (protocol 1.4):

- **What a payment settles.** `VoucherRecord.settles` is a list of `Settlement(document,
  reference, amount)`: the settled voucher's `source_ref` where the ERP links them by id,
  or the ERP's own reference where it has none (Tally's bill-wise name), and what the
  payment applied to it. Matching a reference to a voucher is the host's call. A peer
  older than 1.4 is sent none, and a write of a record that carries some to a far side
  older than 1.4 is refused by name. Examples: `payment_settling_two_bills`,
  `payment_settling_nothing`.
- **Files attached to a record.** With `RECORD_ATTACHMENTS` and `attachment_kinds`,
  `list_attachments(kind, source_ref)` answers `Attachment` descriptions (id, file name,
  content type, size) and `read_attachment(kind, source_ref, attachment_id,
  max_bytes=None)` answers `AttachmentContent`, the file whole. The bytes travel inline,
  base64, never as a link: an ERP's download link carries the connection's access, and a
  link of the host's own would mean keeping the file. A file has a ceiling,
  `attachments.MAX_ATTACHMENT_BYTES` (5 MiB, so it fits an 8 MiB command body after
  base64); a caller may ask for less. Over the limit is `AttachmentTooLarge`, never a
  truncated file. A connector reads its download through `attachments.read_bounded`.
- **Fields a host keeps.** What an ERP cannot hold (a field Xero has no place for, a note
  a Tally ledger cannot carry), a host may keep itself, keyed by the record's `source_ref`.
  `host.install_record_extras(extras)` with `extras(connection_id, kind, source_ref,
  revision)` answering a mapping, and every typed record of a connection opened through
  `authenticate_connection` carries it under `extensions["host"]`, beside the ERP's own
  keys and never over them. No connector does anything for it. Storage and screens are
  the host's.

## Trying the examples with no Plainbooks

Plainbooks is made up, so nothing answers at `api.plainbooks.example`. This
stand-in answers its API from the fixtures above. Save it beside the
`plainbooks` package and import it before anything calls Plainbooks: the
remote walkthrough below starts with it, and the host walkthrough runs offline
with `import plainbooks_offline` as its first line. Against a real ERP, leave
it out.

<!-- file: plainbooks_offline.py -->
```python
"""A stand-in for Plainbooks' API, answered from the connector's own fixtures."""

import json
from pathlib import Path
from types import SimpleNamespace

import requests

_FIXTURES = Path(__file__).parent / "plainbooks" / "tests" / "fixtures" / "api_v1"
_FINAL = json.loads((_FIXTURES / "normalise" / "final_invoice.json").read_text())
_ANSWERS = {
    "/ping": {},
    # One final invoice, one draft and one cancelled.
    "/invoices": {
        "invoices": [
            _FINAL,
            {**_FINAL, "id": "inv-1002", "status": "draft"},
            {**_FINAL, "id": "inv-1003", "status": "cancelled"},
        ]
    },
    "/customers": json.loads((_FIXTURES / "fetch" / "list_customers.json").read_text()),
}


def _get(session, url, params=None, **kwargs):
    body = _ANSWERS[url.removeprefix("https://api.plainbooks.example")]
    return SimpleNamespace(ok=True, status_code=200, json=lambda: body, raise_for_status=lambda: None)


requests.Session.get = _get
```

## Hosting connectors: from install to a polled invoice

A host is whatever runs connectors: a web application, a worker, a script. It
needs three things from this package: a registry of the connectors it has, a
way to authenticate one for a connection it stores, and the adapter's calls.
This walkthrough polls the Plainbooks connector above. The tests of this
repository run it, with `import plainbooks_offline` first.

<!-- run: host -->
```python
from datetime import UTC, datetime
from importlib.metadata import entry_points
from types import SimpleNamespace

from erp_connector_sdk.adapter import PollSkipped, authenticate_connection
from erp_connector_sdk.registry import ConnectorRegistry
from plainbooks.manifest import MANIFEST

# 1. Discover: every installed connector package declares its manifest as an entry point.
registry = ConnectorRegistry()
for entry in entry_points(group="erp_connectors"):
    registry.register(entry.load())
# A connector that is not installed as a package (as here) is registered by hand.
# Registering the same manifest twice changes nothing.
registry.register(MANIFEST)

# 2. Authenticate for one stored connection. Anything with a ``pk`` (the connection's
#    id in your store) will do; the adapter is given the id only if its ``authenticate`` takes one.
connection = SimpleNamespace(pk="connection-1")
adapter = registry.get_adapter("plainbooks")()
authenticate_connection(adapter, {"api_token": "token-from-your-secret-store"}, connection)

# 3. Poll. A skipped tick is not an empty fetch: keep the cursor where it is.
try:
    invoices = adapter.fetch_invoices_since(datetime(2026, 6, 1, tzinfo=UTC))
except PollSkipped as skipped:
    invoices = None
    print("skipped:", skipped.reason)

if invoices is not None:
    # 4. Filter. Only a final, outbound document is handed on; a cancelled one is reconciled.
    for invoice in invoices:
        if adapter.is_cancelled(invoice):
            print("cancelled", invoice.erp_document_id)
        elif adapter.is_dispatchable(invoice):
            print("hand on", invoice.header["number"])
        else:
            print("not final yet", invoice.erp_document_id)
    # 5. Only once every invoice was processed: the connector may move its own cursor.
    adapter.commit_sync_position()
```

What a connector needs from its host beyond this (a cache its workers share,
somewhere to keep a refreshed token) it asks through the ports; see
[What a host installs](#what-a-host-installs).

## A connector that runs somewhere else

A connector does not have to run in the host's process. It can run on an edge
agent inside a customer's own network, or on a hosted service, and the host
reaches it over HTTPS with this package alone: no connector code is installed
next to the host. `erp_connector_sdk.remote` holds the host's half and
`erp_connector_sdk.serve` the far side's.

The far side receives `POST <base URL>/v1/commands` with a bearer token, the
protocol version in the header `X-Agent-Protocol`, and a JSON body that is a
`wire.CommandRequest`. It answers with a `wire.CommandResult` as JSON: status
200 for every command it ran, whatever the command's own outcome; 401 or 403 for
a caller it does not know. `serve.CommandAnswerer` does the answering; the far
side only finds the adapter. Here both halves run in one process, with a
stand-in for the network:

<!-- run: remote -->
```python
import plainbooks_offline  # noqa: F401  (Plainbooks' API answered from the fixtures)

from datetime import UTC, datetime
from types import SimpleNamespace

from erp_connector_sdk.adapter import authenticate_connection
from erp_connector_sdk.agent_protocol import CONNECTOR_FIELD, PROTOCOL_HEADER, is_compatible
from erp_connector_sdk.records import CUSTOMER, NotTypeable
from erp_connector_sdk.registry import ConnectorRegistry
from erp_connector_sdk.remote import HttpsCommander, advertised_connectors, register_remote_connectors
from erp_connector_sdk.serve import CommandAnswerer
from erp_connector_sdk.wire import CommandRequest, dump
from plainbooks.books import PlainbooksBooksAdapter

# ── The far side: it runs the connector and keeps the ERP credentials. ──
CALLER_TOKEN = "token-the-far-side-issued"
running = {"plainbooks": PlainbooksBooksAdapter()}
running["plainbooks"].authenticate({"api_token": "token-from-the-far-side-store"}, connection_id="far-1")
answerer = CommandAnswerer()  # one for the whole far side; it keeps paged reads between commands


def handle_commands(body: dict, headers: dict) -> tuple[int, dict]:
    """The far side's handler for POST /v1/commands, in whatever web framework it uses."""
    if headers.get("Authorization") != f"Bearer {CALLER_TOKEN}":
        return 401, {"detail": "unknown caller"}
    if not is_compatible(headers.get(PROTOCOL_HEADER)):
        return 426, {"detail": "unsupported protocol version"}
    request = CommandRequest.model_validate(body)
    # The payload names the connector; with one connector running, an empty name means that one.
    adapter = running[request.payload.get(CONNECTOR_FIELD) or "plainbooks"]
    return 200, dump(answerer.answer(adapter, request.command_type, request.payload, caller=CALLER_TOKEN))


class InProcessNetwork:
    """Stands where the network is. A real host leaves ``session`` out and HttpsCommander posts over HTTPS."""

    def post(self, url, *, json, headers, **kwargs):
        status, body = handle_commands(json, headers)
        return SimpleNamespace(status_code=status, json=lambda: body)


# ── The host: it holds no connector code and no ERP credential. ──
commander = HttpsCommander("https://connectors.example", token=CALLER_TOKEN, session=InProcessNetwork())
registry = ConnectorRegistry()
register_remote_connectors(registry, advertised_connectors(commander=commander), commander=commander)

adapter = registry.get_adapter("plainbooks")()  # a RemoteAdapter, made for that code
authenticate_connection(adapter, {}, SimpleNamespace(pk="connection-1"))

print("health:", adapter.health_check().status.value)
for invoice in adapter.fetch_invoices_since(datetime(2026, 6, 1, tzinfo=UTC)):
    print(invoice.erp_document_id, "hand on" if adapter.is_dispatchable(invoice) else "not final yet")
adapter.commit_sync_position()

for outcome in adapter.typed_records(adapter.read_records(CUSTOMER)):  # typed by the far side's connector
    if isinstance(outcome, NotTypeable):
        print("not typed:", outcome.erp_id, outcome.reason)
    else:
        print("typed:", outcome.source_ref, outcome.name)
print("customers' balances sit on", adapter.control_facts().control(CUSTOMER).source_ref)
```

Against a real far side the host's half is the same, with
`HttpsCommander("https://<far side>", token=..., verify="<its CA bundle>")` and
no `session`. The host's code does not change between an in-process adapter
and a remote one, and only the base URL changes between a gateway in front of
several agents and an agent reached directly. Each call is a command of the
wire protocol (`erp_connector_sdk.agent_protocol`, version 1.4), with the shapes
in `erp_connector_sdk.wire`: whole books are read in pages, typed in batches by
the far side's connector and written one record at a time; a cursor read, a
record status and totals are commands of their own (1.3), and so are listing and
reading attached files (1.4), which an older far side answers `unsupported`, never with a wrong success; a skipped poll is
raised again as `PollSkipped`; a bill writer is `adapter.bill_writer()`. ERP
credentials never cross the wire: the far side keeps its own.

To call the hosted service described below instead, change two things: the base
URL becomes `https://connectors-api.jinacode.systems` and the token is the API
key you were issued. Leave out `session` and `verify`.

A far side that runs several connectors, or serves several connections, picks
the adapter by the payload's `agent_protocol.CONNECTOR_FIELD` and
`CONNECTION_FIELD`. Asked `describe_connector` with an empty connector, it
answers every connector it runs: a `wire.DescribeResponse` of one
`serve.describe_adapter(code, adapter_class)` each, in
`wire.CommandResult.succeeded(dump(...))`.

A host may instead install a commander once for every remote adapter, through
the port `erp_connector_sdk.host.install_agent_commander`.

## Tools for an assistant: the Model Context Protocol

An assistant that speaks the Model Context Protocol (MCP) calls tools.
`erp_connector_sdk.mcp` offers the contract's reads as tools, and it is one
layer for every connector: a tool is answered by one of the shared commands, so
whatever answers `read_records` is read through the same tool. Nothing in it
knows an ERP, and it adds no dependency.

| Tool | Command behind it |
| --- | --- |
| `list_connections` | none: what the host says the caller has |
| `describe_connector` | `describe_connector` |
| `health_check` | `health_check` |
| `read_records` | `read_records`, then `type_records` unless `raw` is asked for |
| `read_record_changes` | `read_record_changes`, then `type_records` unless `raw` is asked for |
| `read_totals` | `read_totals` |
| `fetch_invoice` | `fetch_invoice` |

Those seven read, and are always offered. Four more write, and are off unless
the host and the connection both allow them:

| Tool | Command behind it |
| --- | --- |
| `write_record` | `write_record`: create or update a customer, supplier, item, ledger, tax code or voucher |
| `write_record_status` | `write_record_status`: a status onto a supplier or a purchase voucher |
| `write_invoice_status` | `write_status`: a delivery status onto a sales invoice |
| `write_invoice_error` | `write_error`: an error onto a sales invoice, for whoever must correct it |

A host turns them on with `McpServer(..., writes=True)`; until it does they are
not listed and a call to one names no tool. Each call is then still refused,
`writes_not_allowed`, with no command run, unless the connection it names says
`"writes": true` in what `connections()` answers: only the boolean `true`
allows. So a host decides per connection, and a host that never passes `writes`
offers reads only. `write_record` takes the typed record `read_records` answers
and writes it under a key made of its `source`, kind and `source_ref`, so the
same write repeated answers the record already written. A write the connector
refuses (`missing_dependency`, `unsupported_kind`, a revision that changed) is
an error result that says why and, for a missing dependency, what to write
first. The bill writer is not offered as a tool.

`McpServer` is the protocol and nothing else: it opens no socket. A host hands
`handle(message, headers=...)` one decoded JSON-RPC message, and sends back the
`McpReply` it gets (an HTTP status and a JSON body, or no body for a
notification) with whatever transport it runs. The host gives it two callables:
`run(command_type, payload)`, which answers one command for the caller the host
has already authenticated, and `connections()`, that caller's connections, each
holding at least `id` and `connector`. Authentication, limits and audit stay the
host's, as for any other command; what `connections()` answers is shown to the
assistant as it is, so it holds no credential.

<!-- run: mcp -->
```python
import plainbooks_offline  # noqa: F401  (Plainbooks' API answered from the fixtures)

from erp_connector_sdk.mcp import McpServer
from erp_connector_sdk.serve import CommandAnswerer
from plainbooks.books import PlainbooksBooksAdapter

adapter = PlainbooksBooksAdapter()
adapter.authenticate({"api_token": "token-from-the-host-store"}, connection_id="connection-1")
answerer = CommandAnswerer()


def run(command_type: str, payload: dict):
    """One command for this caller. A host with several connections picks the adapter by the payload."""
    return answerer.answer(adapter, command_type, payload, caller="this-caller")


server = McpServer(
    run,
    lambda: [{"id": "connection-1", "connector": "plainbooks"}],
    name="example-host",
    version="1.0.0",
)

# What an MCP client sends, as the host's HTTP handler hands it on.
reply = server.handle(
    {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "read_records", "arguments": {"connection": "connection-1", "kind": "customer"}},
    }
)
page = reply.body["result"]["structuredContent"]
print(reply.status, page["form"], page["count"])
for record in page["records"]:
    print(record.get("name") or record["not_typeable"])
```

Reads are paged: a page holds 25 records unless the assistant asks for another
size, 100 at most (`McpServer(max_page=...)` lowers that), and `next_page_token`
gets the next one. A typed read is two commands, the read and its typing; where
the far side refuses to type, the raw records are shown and `form` says `raw`.
A tool that cannot answer (an unknown connection, arguments it does not take, a
command that failed) answers an error result that says why, so the assistant can
correct itself; only a call naming no tool of the server is a protocol error.

Two generations of the protocol are answered from the same address. A client
that opens with `initialize` is served as revisions 2025-03-26 to 2025-11-25
describe. A client that names the protocol version in each request's `_meta` is
served statelessly, as revision 2026-07-28 describes: no handshake, no session,
`server/discover` in place of `initialize`. Over HTTP, pass the request's
headers: a stateless request whose `MCP-Protocol-Version`, `Mcp-Method` or
`Mcp-Name` header is missing or disagrees with its body is refused. Answers are
plain JSON; the server never opens a stream, so a host answers `405` to a `GET`
on the address.

## Using ready-made connectors: the hosted service

You do not have to write or run a connector yourself. We run ready-made
connectors in a hosted service, and your app calls them through this package
with `HttpsCommander`, exactly as in [A connector that runs somewhere else](#a-connector-that-runs-somewhere-else).
Your app holds no connector code and never handles an ERP credential: your end
customer connects their ERP on the service's own screens.

The service's address is `https://connectors-api.jinacode.systems`.
`GET /v1/catalogue` there lists the connectors it offers today and what each can
do; it needs no key.

The service is in **early access**. Keys are issued on request: write to
[developers@jinacode.systems](mailto:developers@jinacode.systems).

Questions about the SDK or the service are welcome on the developer Discord,
<https://discord.gg/NAyeHZxqn>. Never post a key, a token or a customer's data
there: for anything that involves one, write to the address above.

## Calling an address someone else chose

A connector often calls an address it did not choose: a server URL a customer
typed, a reference a remote service published, a redirect. In a cloud such an
address can point inside the cloud's own network, at a metadata service that
hands out credentials. `erp_connector_sdk.outbound` judges it, with the
standard library only. `check_url` and `check_host` before the call;
`check_peer` on each connection right after it is made, because a name can
resolve differently the second time. *what* names the value in the refusal,
*purpose* the caller.

<!-- run: outbound -->
```python
import socket

from erp_connector_sdk.outbound import OutboundRefused, address_refusal, check_peer, check_url


def office_network(host: str, port: int) -> list[str]:
    """A made-up resolver, so this example answers the same everywhere. Leave ``resolver`` out to ask DNS."""
    return ["192.168.10.20"]


url = "https://erp.customer.example:8443/api"

# Strict, the default, for a program in a cloud: only a public address may be called.
try:
    check_url(url, what="the server address", purpose="plainbooks", resolver=office_network)
except OutboundRefused as refused:
    print("refused:", refused)

# Relaxed, for a program on the customer's own machine: the customer's network may be called too.
check_url(url, what="the server address", purpose="plainbooks", allow_private=True, resolver=office_network)
print("allowed on the customer's machine")

# A cloud metadata address is refused in both modes.
print("169.254.169.254 is", address_refusal("169.254.169.254", allow_private=True))

# Right after connecting, judge the address the socket is connected to. A refused socket is closed.
with socket.create_server(("127.0.0.1", 0)) as listener:
    connection = socket.create_connection(listener.getsockname())
    check_peer(connection, allow_private=True, purpose="plainbooks")
    connection.close()
    connection = socket.create_connection(listener.getsockname())
    try:
        check_peer(connection, purpose="plainbooks")
    except OutboundRefused as refused:
        print("refused:", refused)
```

`allow_private` is relaxed only when it is exactly `True`; anything else is
strict. A refusal is `OutboundRefused`, a `ValueError`, and its message never
names the address a name resolved to. The module docstring lists every block
each mode refuses, and what is not covered (a request sent through a forward
proxy). With `requests` or `httpx`, call `check_peer` from the transport's
connect step, on the new socket, before the TLS handshake.

## What a host installs

What a connector needs from its host it asks through a port in
`erp_connector_sdk.host`: a module-level slot the host fills once at start-up
with `install_<port>(...)`. Every port has a default that works with no host,
so a host installs only what it needs; installing twice changes nothing, and a
port is read at call time, so the order of imports does not matter.

<!-- run: ports -->
```python
from erp_connector_sdk import host

settings = {"plainbooks.page_size": 50}
host.install_config_reader(lambda name, default: settings.get(name, default))
host.install_metric_emitter(lambda name, breach, fields: print("metric:", name, fields))

# What a connector does, at call time:
print("page size:", host.config("plainbooks.page_size", 100))
print("timeout:", host.config("plainbooks.timeout_seconds", 30))  # not configured: its default
host.metric("token_refreshed", connection="connection-1")

host.reset_config_reader()
host.reset_metric_emitter()
```

| Port | What a host uses it for | With no host |
| --- | --- | --- |
| `install_version_recorder` | keep the ERP version a connection reports, to show it or choose a mapping by it | kept nowhere |
| `install_cache` | one cache every worker shares, so a token one worker fetched is not fetched again by the next | a dict in this process |
| `install_cursor_store` | keep each connection's sync cursors and cursor-read positions (`books_cursor`), so a restart does not read everything again | held in this process |
| `install_lock_factory` | a lock across processes: one token refresh, one poll, one status write per connection at a time | a lock in this process |
| `install_config_reader` | the host's own settings, one value for every connection (a timeout, a switch that keeps a sandbox off the network) | every value its default |
| `install_connection_setting_reader` | a setting stored per connection that only its connector understands (the custom field it writes a status into) | every value its default |
| `install_connection_finder` | hand a connector its stored connection, so it can rotate a token and save it | no stored connections |
| `install_credential_keeper` | save a refreshed set of OAuth tokens, so the next process does not start from a stale one | kept nowhere |
| `install_credential_setter` | save one credential a connector minted or was handed (a webhook secret) without touching the others | kept nowhere |
| `install_outbound_router` | decide where a connector's call to an address a customer configured really goes (keep a test connection's callbacks off a live endpoint) | sent as asked |
| `install_metric_emitter` | send a connector's metrics (a rate limit hit, a token refreshed) to the host's monitoring | a log line |
| `install_change_taker` | hear that a poll found a changed document, to reprocess it or tell someone | nobody is told |
| `install_writeback_auditor` | keep an audit trail of what was written back to whose ERP | a log line |
| `install_document_holder` | hand back a document the host kept (a file a user uploaded) to the connector that reads it | nothing kept |
| `install_record_extras` | hand back fields the host keeps for a record the ERP cannot hold; every typed record carries them under `extensions["host"]` (0.13.0) | records as the ERP holds them |
| `install_list_store` | capped queues, for an ERP whose own client calls in for work | lists in this process |
| `install_party_resolver` | the issuing business's identity (tax number, address) when the ERP does not carry it on the invoice | nothing known |
| `install_agent_commander` | reach connectors that run somewhere else; `remote.HttpsCommander` is one | no far side can be reached |
| `install_agent_advertiser` | *optional, platform-specific*: far sides older than protocol 1.1; from 1.1 `describe_connector` answers | nothing on record |
| `install_self_delivery_judge` | *optional, platform-specific*: only a host that itself delivers documents on a network the ERP can also deliver on | nothing is blocked |
| `install_declaration_reader` | *optional, platform-specific*: only a host that reads tax declarations out of a memo | no memo declares anything |
| `install_tax_rate_source` | *optional, platform-specific*: only a host that works out a line's tax where the ERP states none | no rate: left empty and flagged |

The rate limiter in `erp_connector_sdk.toolkit.rate_limiter` has two ports of
its own: `install_store_provider` (one request budget per connection, shared by
every worker; with none, calls are spaced evenly in one process) and
`install_rpm_resolver` (a connection's own configured ceiling; with none, the
connector's).

Each `install_*` has a `reset_*` that puts the default back, for a test. A port
never raises into a connector: the connector wraps the call, so a host whose
database is down does not turn a successful ERP call into a failure.

## Install

From PyPI:

```
pip install erp-connector-sdk
```

Or from a git tag, which is the same code as the PyPI version of that number:

```
pip install "erp-connector-sdk @ git+https://github.com/JINA-CODE-SYSTEMS/erp-connector-sdk.git@v0.12.0"
```

An application pins a tag exactly. A library that depends on the SDK declares
a version range, e.g. `erp-connector-sdk>=0.12,<0.13`.

Optional extras: `cassettes` (recorded HTTP fixtures, through vcrpy) and
`countries` (reading a country out of free text, through pycountry).

## What a version number promises

`pyproject.toml` holds the version and the tag is `v<version>`. A tag is never
moved or deleted: a fix is the next version. What changed in each version is
in [CHANGELOG.md](CHANGELOG.md).

Before 1.0:

- A **patch** release (0.4.0 to 0.4.1) fixes behaviour. It adds, removes and
  renames nothing a connector or a host uses.
- A **minor** release (0.4 to 0.5) may add names. It may remove or rename a
  name only after the previous minor release kept the old name working and
  warned about it with a `DeprecationWarning`. So a connector or host that runs
  without deprecation warnings on 0.N also runs on 0.N+1.

From 1.0 the usual rule applies: only a major release breaks anything.

### Names on their way out

| Name | Use instead | Kept until |
| --- | --- | --- |
| `read_records(kind, since=...)` | `read_records(kind, cursor=...)`, where the connector declares `BOOKS_CURSOR` | 1.0.0 |

Passing `since` warns with a `DeprecationWarning` that names `cursor` and 1.0.0, pointing at
the line that passed it. A connector's own `read_records` may keep its `since` parameter
until then; it is still handed the value.

### Names that are gone

| Name | Use instead | Gone in |
| --- | --- | --- |
| passing the keyword `tenant_connector_id` (to `authenticate`, `record_detected_version`, `RateLimiter` or `GraphQLClient`) | `connection_id` | 0.8.0 |
| `authenticate_with_tc` | `authenticate_connection` | 0.9.0 |
| `accepts_tenant_connector_id` | `accepts_connection_id` | 0.9.0 |
| `RateLimiter.tenant_connector_id` | `RateLimiter.connection_id` | 0.9.0 |
| a connector whose `authenticate` declares the keyword `tenant_connector_id` | declare `connection_id` | 0.9.0 |

Each warned with a `DeprecationWarning` for at least one minor release first. Passing the
old keyword raises a `TypeError` that names `connection_id`, and so does defining a
connector that declares it, or handing one to `authenticate_connection`.

The wire field `tenant_connector_id` in a command's payload is not one of these:
it is part of the wire protocol, and a protocol word is never renamed.

## Licence

MIT. See `LICENSE`.

## Develop

```
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e ".[dev]"
./hooks/install.sh
```

There are no Actions workflows. The `pre-push` hook runs `ruff check`,
`ruff format --check`, the import contract (`lint-imports`) and the tests, and
refuses the push if any of them fails.
