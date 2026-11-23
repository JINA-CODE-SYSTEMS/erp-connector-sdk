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
  connector that moves more than invoices. See `erp_connector_sdk.records`.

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
runs in a test, or on a customer's own machine, with nothing around it.

Helpers for reaching an ERP are in `erp_connector_sdk.toolkit`: HTTP sessions
that refuse anything below TLS 1.2, an OAuth2 client, a per-connection rate
limiter, a GraphQL transport and webhook signature checks.

When a connector calls an address it did not choose (a URL a customer typed, a
reference a remote service published, a redirect), `erp_connector_sdk.outbound`
judges it: `check_url` and `check_host` before the call, `check_peer` on each
connection right after it is made, both on `address_refusal`. Strict by default,
only public addresses; `allow_private=True` lets a program on a customer's own
machine reach that customer's network too. Cloud metadata services are refused
in both modes. A refusal is `OutboundRefused`, a `ValueError`.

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

<!-- file: plainbooks/tests/fixtures/api_v1/error/unauthorised.json -->
```json
{"error": "unauthorised", "message": "The API token is not valid."}
```

## Running the conformance gate

The gate is what makes connectors interchangeable: every connector is held to
the same checks. It is static. It reads what a connector declares and ships,
and does not call the ERP. Run it against your own connector with no host at
all:

<!-- run: gate -->
```python
from erp_connector_sdk.conformance import GateHost, check_connector
from erp_connector_sdk.manifest import ConnectorManifest
from erp_connector_sdk.registry import ConnectorRegistry

registry = ConnectorRegistry()
registry.register(ConnectorManifest(code="plainbooks", adapter="plainbooks.adapter.PlainbooksAdapter"))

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

A host tells the gate the few facts only it knows through `GateHost`: which
connectors it can write received bills into, which checks each connector has
graduated, and where its own evidence files are. Left out, each reads as the
cautious answer.

## Hosting connectors: from install to a polled invoice

A host is whatever runs connectors: a web application, a worker, a script. It
needs three things from this package: a registry of the connectors it has, a
way to authenticate one for a connection it stores, and the adapter's calls.
This walkthrough polls the Plainbooks connector above. The tests of this
repository run it, with Plainbooks' API answered from the fixtures.

<!-- run: host -->
```python
from datetime import UTC, datetime
from importlib.metadata import entry_points
from types import SimpleNamespace

from erp_connector_sdk.adapter import PollSkipped, authenticate_connection
from erp_connector_sdk.manifest import ConnectorManifest
from erp_connector_sdk.registry import ConnectorRegistry

# 1. Discover: every installed connector package declares its manifest as an entry point.
registry = ConnectorRegistry()
for entry in entry_points(group="erp_connectors"):
    registry.register(entry.load())
# A connector that is not installed as a package is registered by hand.
registry.register(ConnectorManifest(code="plainbooks", adapter="plainbooks.adapter.PlainbooksAdapter"))

# 2. Authenticate for one stored connection. Anything with a ``pk`` will do; the
#    adapter is given the id only if its ``authenticate`` takes one.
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

## A connector that runs somewhere else

A connector does not have to run in the host's process. It can run on an edge
agent inside a customer's own network, or on a hosted service, and the host
reaches it over HTTPS with this package alone: no connector code is installed
next to the host. `erp_connector_sdk.remote` holds the pieces:

```python
from types import SimpleNamespace

from erp_connector_sdk.adapter import authenticate_connection
from erp_connector_sdk.registry import ConnectorRegistry
from erp_connector_sdk.remote import HttpsCommander, advertised_connectors, register_remote_connectors

# Where the connectors run: a gateway, or an agent in local mode inside the customer's network.
commander = HttpsCommander(
    "https://agent-1.customer.internal:8443", token="token-the-admin-minted", verify="/etc/ssl/customer-ca.pem"
)

registry = ConnectorRegistry()
register_remote_connectors(registry, advertised_connectors(commander=commander), commander=commander)

adapter = registry.get_adapter("zoho_books")()  # a RemoteAdapter, made for that code
authenticate_connection(adapter, {}, SimpleNamespace(pk="connection-1"))
adapter.health_check()
```

From there the adapter is used exactly as an in-process one: the host's code
does not change between the two, and only the base URL changes between a
gateway and a local agent. Each call is a command of the wire protocol
(`erp_connector_sdk.agent_protocol`, version 1.2), with the shapes in
`erp_connector_sdk.wire`; whole books are read in pages, typed in batches by the
far side's connector and written one record at a time, a skipped poll is raised
again as `PollSkipped`, and a bill writer is `adapter.bill_writer()`. ERP
credentials never cross the wire: the far side keeps its own. A far side is built
on `erp_connector_sdk.serve.CommandAnswerer`, which answers each command by
calling a real adapter.

A host may instead install a commander once for every remote adapter, through
the port `erp_connector_sdk.host.install_agent_commander`.

## Install

Installs are from git tags; there is no package registry.

```
pip install "erp-connector-sdk @ git+https://github.com/JINA-CODE-SYSTEMS/erp-connector-sdk.git@v0.7.0"
```

An application pins a tag exactly. A library that depends on the SDK declares
a version range, e.g. `erp-connector-sdk>=0.7,<0.8`.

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
| the keyword `tenant_connector_id` (in `authenticate`, `record_detected_version`, `RateLimiter`, `GraphQLClient`) | `connection_id` | 0.8.0 |
| `authenticate_with_tc` | `authenticate_connection` | 0.8.0 |
| `accepts_tenant_connector_id` | `accepts_connection_id` | 0.8.0 |
| `RateLimiter.tenant_connector_id` | `RateLimiter.connection_id` | 0.8.0 |

Each warns with a `DeprecationWarning` when used. 0.4.0 announced them for
removal in 0.5.0; 0.5.0 keeps them one minor release longer, because connectors
released against 0.4 still declare the old keyword. 0.6.0 and 0.7.0 each keep
them once more, for the same reason. They go in 0.8.0.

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
