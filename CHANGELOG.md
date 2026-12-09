# Changelog

Every release is a tag, `v<version>`, and a tag is never moved. What a version
number promises is in the README, under *What a version number promises*.

## 0.13.0

What a payment settles, files attached to a record, and fields a host keeps; protocol 1.4
adds two commands. Every change is an addition.

### Added

- **`VoucherRecord.settles`**: a list of `records.Settlement`
  (`document`, the settled voucher's `source_ref`; or `reference`, the ERP's own name for
  it when it has no id; and `amount`, what the payment applied). Empty when a payment
  settles nothing or the ERP does not say. A later field of protocol 1.4: a peer of 1.3 or
  older is sent none, and `RemoteAdapter.write_record` refuses by name to write a record
  that carries some to a far side older than 1.4. Later fields now each name the protocol
  that brought them (`_later_field_protocols`, `fields_lost_to(peer)`). Conformance
  examples `payment_settling_two_bills` and `payment_settling_nothing`.
- **Files attached to a record**: `erp_connector_sdk.attachments`
  (`Attachment`, `AttachmentContent`, `AttachmentTooLarge`, `MAX_ATTACHMENT_BYTES` = 5 MiB,
  `allowed_bytes`, `check_size`, `read_bounded`); the flag `RECORD_ATTACHMENTS` with
  `attachment_kinds`, `lists_attachments`, `list_attachments` and `read_attachment` on the
  adapter; the commands `list_attachments` and `read_attachment` (protocol 1.4), the error
  code `attachment_too_large`, and `ConnectorDescription.attachment_kinds`. The bytes travel
  inline as base64, never as a link. A file over the limit is refused, never cut; the
  answerer and the remote adapter check the limit again on what the connector or the far
  side sent. A far side older than 1.4 raises `UnsupportedRecordKind`. The gate's new
  BASELINE check `record_attachments` holds the flag, both methods and the kinds together.
- **Fields a host keeps for a record**: the port
  `host.install_record_extras` (`extras(connection_id, kind, source_ref, revision)`), and
  one merge step for every connector: a typed record of a connection opened through
  `authenticate_connection` carries the host's values under `extensions["host"]`
  (`records.HOST_EXTENSIONS_KEY`), never over the ERP's own keys and never over a key a
  connector set. `adapter.with_host_extras` and `connection_of` for a caller typing a
  stored record. A remote adapter merges this side's values, not the far side's. A port that
  raises is logged and the record is read without them. With no host: unchanged.

- **`toolkit.time_cursor`**: the cursor read of an ERP that can only filter by time of
  change (`changes_by_time`, `cursor_at`, `cursor_time`). The cursor is `modified:<UTC>`;
  the next one is the latest change seen, never later than five minutes before the read
  began, because such lists are not paged in order of change. Written once for the readers
  that read from a cursor in this release.

### Protocol

- 1.4: `list_attachments`, `read_attachment`. A caller that states no protocol and sends a
  1.3 command is answered as 1.3.

## 0.12.0

The MCP layer's write tools, off unless a host and a connection both allow them. Every change
is an addition.

### Added

- **Four write tools in `erp_connector_sdk.mcp`**, each one shared command: `write_record`
  (`write_record`), `write_record_status` (`write_record_status`), `write_invoice_status`
  (`write_status`) and `write_invoice_error` (`write_error`). The bill writer is not offered.
- **Off twice over.** `McpServer(..., writes=True)` lists them; without it they are not tools of
  the server. Each call is then refused `writes_not_allowed`, with no command run, unless the
  connection it names says `"writes": true` (`mcp.WRITES_FIELD`) in what `connections()` answers;
  only the boolean `true` allows. A server built as in 0.11.0 offers the seven reads and nothing else.
- `write_record` writes under a key of its `source` (`mcp.DEFAULT_WRITE_SOURCE` when left out),
  kind and `source_ref`, so a repeated write answers the record already written. A write the
  connector refuses is an error result that names the reason and what to write first.
- The write tools are marked as writing (`readOnlyHint` false; `destructiveHint` true only for
  `write_record`), and a server that offers them tells the assistant to write only what the person
  asked for. `McpServer(now=...)` sets the clock a status is stamped with.

### Changed

- **`read_records(kind, since=...)` is removed in 1.0.0, not 0.12.0.** 0.11.0 moved it to 0.12.0;
  naming the next minor release each time would stop every addition behind a removal. It stays,
  with its `DeprecationWarning`, until 1.0.0.
- `McpServer`'s `instructions` argument defaults to `""`, meaning the built-in text; passing
  `mcp.DEFAULT_INSTRUCTIONS` still gives the read-only text.

## 0.11.0

Tools for an assistant: a Model Context Protocol server over the shared commands. Every
change is an addition.

### Added

- **`erp_connector_sdk.mcp`: one MCP layer for every connector.** `McpServer(run, connections,
  name=..., version=...)` answers the Model Context Protocol's `tools/list` and `tools/call` with
  seven tools, each answered by a shared command a host runs: `list_connections`,
  `describe_connector`, `health_check`, `read_records`, `read_record_changes`, `read_totals` and
  `fetch_invoice`. Every tool reads; none writes to an ERP. Nothing in the layer knows an ERP, it
  opens no socket and it adds no dependency: `handle(message, headers=...)` takes one decoded
  JSON-RPC message and answers an `McpReply` (HTTP status and body) for the host's own transport.
  See the README, under *Tools for an assistant*.
- Reads are typed by the far side's connector unless `raw` is asked for, in pages of 25 records
  (100 at most, lower with `max_page`). A tool that cannot answer says why in an error result.
- Both generations of the protocol are answered: the `initialize` handshake of revisions
  2025-03-26 to 2025-11-25, and the stateless requests of 2026-07-28 (`server/discover`, the
  protocol version in each request's `_meta`, the `MCP-Protocol-Version`, `Mcp-Method` and
  `Mcp-Name` headers checked against the body).

### Changed

- **`read_records(kind, since=...)` is kept one release longer: it is removed in 0.12.0, not
  0.11.0.** 0.10.0 said 0.11.0. This release removes nothing; the `DeprecationWarning` now names
  0.12.0.

## 0.10.1

Two fixes from a security review, and the package on PyPI. Nothing is added to the contract.

### Changed

- **`HttpsCommander` refuses a base URL that is not `https://`.** Its token goes with every command,
  and over plain `http://` anyone on the path reads it. Plain `http://` is still accepted to the
  machine itself (`localhost`, a loopback address). To another host it needs `allow_http=True`, for a
  network the caller knows is private. A caller that passed an `http://` address of another host
  now gets a `ValueError` when the commander is made, and either moves to https or passes the argument.
- **A token endpoint's refusal is logged and raised without its body.**
  `toolkit.oauth2.GenericOAuth2Auth` used to put up to 400 characters of the body in the log line and
  in the `OAuth2Error`; an ERP that echoes the credential it refused put it in a host's log. Both now
  hold the HTTP status and the OAuth `error` code (`invalid_grant` and the like) and nothing else. A
  request that never got an answer names the exception's type only; the exception itself is still
  chained as the cause.

### Documented

- `serve`: a host removes its own secrets from a failed result's message before it leaves. The
  answerer holds no credentials, so it cannot.
- The package is on PyPI as `erp-connector-sdk`, built from the tag of the same number, and names
  its repository, changelog and site there.

## 0.10.0

The purchase side of the books: a read from a cursor, with tombstones; supplier bank
accounts; a status on a supplier or a purchase voucher; and per-party totals. Every
change is an addition, and protocol 1.3 adds three commands.

### Older peers (0.9.0 and before, protocol 1.2)

- **Nothing an older peer refuses goes to it.** The fields 0.10.0 added to shapes a 0.9.0 peer
  already knows (`revision` on a typed record, a tombstone and a `WriteResult`;
  `SupplierRecord.bank_accounts`; a voucher's header totals and `payee_account`) are left out of
  what `wire.dump` writes when they hold their defaults, and always for a peer older than 1.3.
  A caller states its protocol in the payload field `caller_protocol`
  (`agent_protocol.CALLER_PROTOCOL_FIELD`); a far side answers a caller that states none in
  1.2 shapes. A remote adapter asks the far side's protocol (`far_protocol()`) before
  `write_record`: to an older one a source record's `revision` is dropped, and a record holding
  bank accounts or header totals is refused `unsupported_kind` by name rather than written in part.
- **No input in a wire error.** Every wire envelope hides its input in a validation error, so a
  `bad_request` never quotes a record, nor the bank account number inside one.
- `read_records(kind, since)` takes `since` by position again, as 0.9.0 did.

### Added

- **Cursor reads.** `read_records(kind, cursor=...)` answers a `records.RecordStream` of
  the records changed since the cursor (`records.FROM_THE_START` reads the whole kind) and,
  read to its end, `next_cursor`. A connector writes its read as a generator that
  `return`s the next cursor; the base class wraps it (also for a subclass that overrides
  `read_records`). `books_cursor.stored` and `books_cursor.commit` keep the position per
  connection and kind in the cursor-store port, as one merge under the store's lock on the
  connection; a commit moves the cursor only on from where its read started, so an
  overlapping, slower read never moves it back. `reads_changes(kind)` asks.
  `RecordStream.complete` says whether the read reached the end of what changed: one that
  stopped without a cursor is not, and keeps its place; `books_cursor.commit` stores nothing for
  it and answers `False`. A cursor returned as anything but text raises `TypeError`. The stream
  ends with its cursor as `StopIteration`'s value, so a connector whose read is its parent's
  (`next = yield from super().read_records(kind, cursor=c)`) ends where the parent ended.
  `since` warns once, from the call the caller made, never again from a parent's read.
  Flag `BOOKS_CURSOR`.
- **Revision.** `revision` on every typed record and on `RecordTombstone`: the ERP's own
  change counter for the record, comparable for one record only, empty where the ERP keeps
  none.
- **Tombstones in a cursor read.** `records.RecordTombstone` (0.9.0) travels in a cursor
  read: the base class asks the
  connector's `tombstone_for(raw)` of each record and yields the tombstone in its place;
  a deletion the ERP reports without its record is yielded by the read itself. A read
  without a cursor yields records only, as before. `typed_records` passes a tombstone
  through. Flag `BOOKS_TOMBSTONES`, as in 0.9.0.
- **Bank accounts.** `records.BankAccount` (holder, institution, country, currency,
  iban, account_number, routing_code, source_ref); `SupplierRecord.bank_accounts`; and
  `VoucherRecord.payee_account`, the account a payment was made to, named as on
  `bills.PurchaseVoucher`. The number is whole in the record; `repr`, `str`, `masked()` and
  the text of a validation error show the last four characters only (`records.last_four`).
  `SupplierRecord` and `VoucherRecord` no longer repeat an input in a validation error.
- **Header totals.** `VoucherRecord.net_amount`, `tax_amount` and `gross_amount`,
  optional, as the ERP states them. `VoucherLine.amount` is documented as net of tax.
- **Record status.** `records.RecordStatus(code, label, detail, link, at, severity)`
  (`severity` one of `info`, `warning`, `blocking`) and
  `write_record_status(kind, source_ref, status, *, expected_revision=None) -> WriteResult`,
  with `record_status_kinds` and `writes_record_status(kind)`. A written status answers
  `ok` with the record's `revision` after the write (`WriteResult.revision`, new); a record
  that moved on past `expected_revision` is refused `REFUSED_CHANGED` (`changed`). The words
  are the host's. Flag `RECORD_STATUS_WB`.
  `StatusPayload` gained an optional `link`; `write_status` is unchanged.
- **Totals.** `read_totals(kind, period, group_by="party") -> list[records.RecordTotal]`,
  `records.Period`, `records.TOTALS_KINDS` (the voucher types), `records.GROUP_BY_PARTY`,
  with `books_totals_kinds` and `totals_kinds()`, and `adapter.check_totals_request`.
  Flag `BOOKS_TOTALS`.
- **The gate.** Three BASELINE checks, each holding a flag and its method together in both
  directions: `books_cursor` (and only with `BOOKS_READ`), `record_status_writeback` and
  `books_totals` (each with its kinds). 0.9.0's `books_tombstones` is unchanged. A remote
  adapter passes all four: its far side's connector is held to them where it runs.
- **The wire, protocol 1.3.** Commands `read_record_changes` (paged; entries are records
  and tombstones in the order read; the last page carries `next_cursor` and `complete`),
  `write_record_status` (with `expected_revision`; answers a `WriteResult`; a failure that does not
  say whether the status was written raises, as `write_record` does) and `read_totals` (the far side
  checks the request first; a connector's own error is its own, logged, never `bad_request`), with their shapes in `wire`.
  `describe_connector` carries `record_status_kinds` and `books_totals_kinds`. A cursor read
  is its own command because a 1.2 far side ignores a field it does not know and would
  have answered a whole read as a success: a 1.2 far side answers these `unsupported`, and
  the remote adapter raises `UnsupportedRecordKind` (or refuses a status `REFUSED_UNSUPPORTED_KIND`),
  saying the far side is older than 1.3.
- **Examples.** `conformance.examples`: a purchase bill, a payment with its payee account,
  a supplier with two bank accounts, a tombstone and a totals reply, as JSON, with
  `example(name)` to build each.
- `records.RECORDS_VERSION` is 1.

### Deprecated, removed in 0.11.0

- `read_records(kind, since=...)`: read from a cursor. Passing `since` warns with a
  `DeprecationWarning` pointing at the caller's line; a connector's own `since` parameter is
  still handed the value. A far side relaying a 1.1 caller's `since` does not warn again.

## 0.9.0

A kind beside the books, the sales receipt; a record that left the books, the tombstone; and
the four names 0.8.0 said would go.

### Added

- `records.RecordTombstone` (`kind`, `source_ref`, `reason`, `seen_at`), `TombstoneReason`
  and `TOMBSTONE_REASONS` (`deleted`, `cancelled`, `voided`, `unposted`): a record the ERP
  no longer holds as part of its books. `BaseERPAdapter.tombstone_for(record)` answers one,
  purely; the base class answers `None`. A connector declares `BOOKS_TOMBSTONES` exactly
  when it overrides it, and only with `BOOKS_READ`: the new adoption check
  `books_tombstones` holds both. `typed_record` still raises `NotTypeable` for such a
  record, so a 0.8 host is unchanged. The wire is unchanged (protocol 1.2): a
  `RemoteAdapter` answers `None` until protocol 1.3 carries tombstones (0.10.0).

- `sales_receipt` (`records.SALES_RECEIPT`) and its shape, `SalesReceiptRecord`: a sale
  rung up at a till or a counter, with its `lines`, `payments` (`ReceiptPayment`: method,
  amount, the ledger the method posts to), `total`, `tax_total` and `refund_of`. It posts
  nothing: `session` names the voucher the ERP posted for its session, and `invoice` the
  voucher it was invoiced as, so a host counts a sale from vouchers or from receipts, never
  both.
- `records.DOCUMENT_KINDS` (the kinds beside the books), `records.KNOWN_KINDS` (those and
  `RECORD_KINDS`), `records.DOCUMENT_SHAPES`, `records.TypedRecord` (a record of the books
  or beside them) and `records.parse_typed_record`.
- `RECORD_KINDS` is unchanged: a caller that reads every kind in it still reads exactly the
  books. A `RawRecord` may be any of `KNOWN_KINDS`; `books_read_kinds` may name
  `sales_receipt` (the gate allows it), `books_write_kinds` may not.
- `typed_record` and `typed_records` answer a `TypedRecord`, and `type_records` carries a
  sales receipt over the wire (protocol 1.2 unchanged). `wire.TypedRecord` includes it;
  `wire.WireBookRecord`, which a write request carries, does not. `parse_record` still
  builds only the books, and names `parse_typed_record` when handed a receipt.

### Removed

As 0.8.0 announced, each after warning through 0.8.x:

- `authenticate_with_tc`: use `authenticate_connection`.
- `accepts_tenant_connector_id`: use `accepts_connection_id`.
- `RateLimiter.tenant_connector_id`: read `RateLimiter.connection_id`.
- A connector whose `authenticate` declares the keyword `tenant_connector_id`: it is
  refused when its class is defined (and by `authenticate_connection` when it is not a
  subclass of `BaseERPAdapter`), with a `TypeError` that names `connection_id`.

## 0.8.1

Documentation only: nothing is added, removed or renamed.

- The README has a new section, *Using ready-made connectors: the hosted service*: we
  run ready-made connectors, and an app calls them through this package with
  `HttpsCommander`. It gives the service's address, says that `GET /v1/catalogue` lists
  what it offers today without a key, and that keys are issued on request during early
  access.
- Under the remote example, one sentence says what to change to call the hosted service.

## 0.8.0

The connection id's old spelling: passing it is gone, and the four uses that were
silent now warn.

### Removed

- The keyword `tenant_connector_id` from every caller: `authenticate` (of a connector
  that declares `connection_id`), `BaseERPAdapter.record_detected_version`,
  `RateLimiter` and `GraphQLClient`. Passing it raises a `TypeError` that names
  `connection_id`. It warned from 0.4.0 to 0.7.x.

### Deprecated, removed in 0.9.0

These four kept working silently through 0.7.x. They still work in 0.8.0, and each now
warns with a `DeprecationWarning` that names the new spelling and 0.9.0, pointing at the
caller's line (so once per line that uses it):

- `authenticate_with_tc`: use `authenticate_connection`. No longer the same object; a
  function that warns and calls it.
- `accepts_tenant_connector_id`: use `accepts_connection_id`, likewise.
- `RateLimiter.tenant_connector_id`: read `RateLimiter.connection_id`.
- A connector whose `authenticate` declares the keyword `tenant_connector_id`: declare
  `connection_id`. It is still handed the connection's id, whether the caller passes
  `connection_id`, the old keyword, or goes through `authenticate_connection` (which
  warns at its caller's line).

## 0.7.1

What a developer who never saw the code sees, reviewed again for 0.7.0. Nothing is
added, removed or renamed; the README and the docstrings change.

- The README's examples all run, and the tests run each one as written:
  the connector, its manifest and the `pyproject.toml` entry point that publishes it,
  the gate, a whole-books subclass that reads and types customers and states its
  control facts, a stand-in for the made-up ERP's API so the walkthroughs run
  offline, the host walkthrough, both halves of a remote connector in one process
  (`HttpsCommander` posting to a `CommandAnswerer`), the outbound checks in both modes,
  and installing a port. A test fails on a README code block no test runs.
- New README sections: *Whole books: reading, typing and control facts*, *Calling an
  address someone else chose* and *What a host installs*, a table of every port with
  one line on what a host uses it for; the four optional, platform-specific ports are
  marked there as in their docstrings. The contract section lists every capability
  flag and names `books_read_kinds`, `books_write_kinds` and `books_control_facts`.
- The names on their way out: the README says which uses do not warn (the two
  function aliases, the attribute, and a connector that declares the old keyword
  called through `authenticate_connection`), so a host searches for them before 0.8.
- Docstrings: `serve` says how a web handler answers `HttpsCommander` (the address,
  the body, the status codes, `describe_connector` for several connectors);
  `HttpsCommander` says what it sends and expects; `GateHost` names each of its
  fields; `capabilities` lists every flag; `BaseERPAdapter` names its whole-books
  attributes; `records` names `WriteResult.missing_dependency`, which it called
  `missing`; the normaliser's example no longer imports a connector that is not
  here; `host` no longer names a module of another package. ERP abbreviations a
  reader cannot know are spelled out.

## 0.7.0

### Added

- Typing is part of the contract. `BaseERPAdapter.typed_record(raw)` answers the typed
  form of a raw record the connector read: pure, no I/O, no `authenticate` needed first.
  A record with no typed form raises `records.NotTypeable` (a `ValueError` with `kind`,
  `erp_id`, `source_connector` and a `reason` a person reads; it survives pickling and
  copying, a subclass with its own `__init__`, message or `__slots__` included); a kind the connector does not type raises
  `UnsupportedRecordKind` with the direction `type`. `typed_records(raws)` types many,
  in order, and yields each `NotTypeable` in place instead of raising it. Reads still
  return raw records; nothing types on read.
- Control facts: what a connector's ERP keeps the same in every company.
  `records.ControlFacts` holds `parties` (a `PartyControl` per party kind: the account
  its balances sit on), `built_in` (the accounts the ERP is created with, typed as the
  connector types them, each written as matched and never created) and
  `opening_difference` (where an opening-balance set's difference goes, or `None`). Each
  account is an `AccountMatch`: by `source_ref`, by `name`, or by an `extension` value.
  A connector states its facts in the class attribute `books_control_facts`;
  `control_facts()` answers them. The three models are frozen and their collections are
  tuples: one object is shared by the whole process.
- Two adoption checks in the conformance gate: `books_typed` (`BOOKS_READ`, an override of
  `typed_record` and the read kinds travel together) and `books_control_facts` (a books
  connector, and only one, sets `books_control_facts`; `ControlFacts()` states none and
  passes). Both are advisory unless a host graduates them, so a connector written for 0.6
  still passes the baseline.
- Wire protocol 1.2: the command `type_records`, batched (`TypeRecordsRequest`, at most
  `MAX_TYPE_RECORDS`; `TypeRecordsResponse` holds one `TypedOutcome` per record, in order,
  echoing its kind and id, with the typed record, or the reason it has none and the
  connector's label, so a `NotTypeable`'s message reads the same as in process), and
  `ConnectorDescription.control_facts`, which `describe_adapter` fills from the class
  attribute (a remote adapter that has described its far side passes that side's facts
  on). `CommandAnswerer` answers `type_records`.
- `RemoteAdapter.typed_records` sends `type_batch` records to a command and refuses an
  answer for records it was not asked about, or one it cannot read, as
  `AgentDispatchError`; `typed_record` sends one; `control_facts()` reads the far side's
  description once.

### Compatibility

- A far side older than 1.2 answers `type_records` unsupported; the remote adapter raises
  `UnsupportedRecordKind`, saying the far side is older, and never types on its own.
- Its description has no `control_facts`, read as `None`. Facts this SDK cannot read,
  of any shape, raise from `control_facts()` only; the rest of the description is still
  used.
- A 1.1 caller ignores the new description field. `PROTOCOL_MAJOR` stays 1.

### Deprecated, removed in 0.8.0

- The old spellings listed under 0.4.0 (`tenant_connector_id` and the names built on
  it) are kept one more minor release: connectors still pass the old keyword. The
  warning now names 0.8.0.

## 0.6.0

### Added

- `erp_connector_sdk.outbound`: the rules for which addresses an outbound call may
  reach when someone else chose the address, written once, with the standard library
  only. `address_refusal(address, *, allow_private=False)` judges one address;
  `check_host` and `check_url` judge a host or an `http`/`https` URL and every address
  a name resolves to, through a resolver the caller may replace (`resolver=`, a
  `Resolver`; the default `resolve` asks `socket.getaddrinfo` at call time);
  `is_host_name` is the host-name syntax; `is_ipv4_translated` says whether an IPv6
  address reaches an IPv4 host through a translator or a tunnel (for a caller that pins
  the address it judged); `check_peer` judges the address a socket
  actually reached; `OutboundRefused` (a `ValueError` that survives pickling) is the
  refusal; `METADATA_ADDRESSES` the cloud metadata services. Strict by default; only
  the boolean `True` relaxes it. A name that does not resolve when it is checked is let
  through (and logged), so a consumer that checks a name must also call `check_peer` on
  every connection it makes. Consumers keep their own transports and their own rules on
  scheme, path and query.
- The rules are stricter than either copy a consumer held before. Every special-purpose
  block is written out, so the answer no longer changes with the Python patch release
  (`fec0::/10` and `3fff::/20` were public on some). Documentation, reserved and
  broadcast blocks are refused in both modes (they were allowed when relaxed, and called
  private when strict); benchmarking (`198.18.0.0/15`, where fake-IP proxies answer) and
  local-use NAT64 (`64:ff9b:1::/48`) stay allowed when relaxed only. More metadata
  services are refused in both modes: Scaleway, Tencent Cloud, Azure's WireServer, and
  Oracle Cloud, Akamai (Linode), OpenStack and AWS's resolver over IPv6, and metadata
  carried in a Teredo, translated, unique-local or link-local IPv6 address, or at any
  RFC 6052 position of the local-use NAT64 prefix. An IP
  literal is judged as written and one with an IPv6 zone is refused; a host name has no
  underscore, at most one trailing dot, no newline, and a last label that is not all
  digits; port 0, surrounding space and C1 control characters are refused; a URL that
  cannot be parsed is an `OutboundRefused`, not a bare `ValueError`.

### Deprecated, removed in 0.7.0

- The old spellings listed under 0.4.0 (`tenant_connector_id` and the names built on
  it) are kept one more minor release: connectors released against 0.5 still declare
  the old keyword. The warning now names 0.7.0.

## 0.5.1

- The package is open source under the MIT licence (`LICENSE`).
- `RemoteAdapter.supports()` sends nothing to the far side again, as the agent proxy
  did before 0.5.0: it answers from what the far side declared once that has been asked
  (`describe()`, or a whole-books question), and from the 1.0 set and the host's record
  until then.
- `reads_records()` and `writes_records()` raise the port's error when the far side
  could not be asked what it declares, instead of answering "no": an unreachable agent
  no longer reads as a connector that reads nothing.
- A host port written to the 1.0 contract (a plain `AgentDispatchError` with the agent's
  `unknown_command` in its text) is understood: the remote adapter falls back as it does
  for `AgentCommandUnsupported`. A failure with the code `poll_skipped` is raised as
  `PollSkipped`. The `AgentCommander` docstring says which error to raise for what.
- `HttpsCommander` reports a far side it cannot connect to (a connect timeout included)
  as `AgentOfflineError`, and every other transport failure as `AgentDispatchError`,
  never as a `requests` exception.
- `register_remote_connectors` refuses a code that is an in-process connector's alias
  (`ManifestConflict`), as its docstring said, instead of shadowing it.

## 0.5.0

### Added

- `erp_connector_sdk.remote`: a host reaches a connector that runs somewhere else (an
  edge agent in the customer's network, a hosted service) with this package alone.
  `RemoteAdapter` is a `BaseERPAdapter` that sends each call as a command;
  `HttpsCommander` posts commands to a base URL with the protocol header and a bearer
  credential; `register_remote_connectors` and `advertised_connectors` register a
  remote manifest per connector code the far side runs, so `registry.get_adapter(code)`
  answers a remote adapter. A remote adapter addresses an agent (`agent_id`) or a
  connection with no agent (`connection`).
- Wire protocol 1.1 (`agent_protocol`): the commands `discover_extension_fields`,
  `detect_version`, `read_records` (paged), `write_record`, `commit_sync_position`,
  `invoice_state`, `bill_writer` and `describe_connector`; the statuses `skipped` (a
  `PollSkipped` crosses as itself) and `unsupported`; error codes; `CONNECTION_FIELD`
  and `CONNECTOR_FIELD`. The module docstring maps every data method of
  `BaseERPAdapter` to its command or says why it needs none. Nothing of 1.0 is
  renamed: `PROTOCOL_MAJOR` stays 1, and a 1.0 agent's `unknown_command` answer is
  understood as "not supported there".
- `erp_connector_sdk.wire`: the request and answer shape of each command. Amounts
  travel as exact text and come back as the same `Decimal`.
- `erp_connector_sdk.serve.CommandAnswerer`: the far side's half, answering each
  command by calling a real adapter, holding paged reads for a limited time and
  never committing a sync position on its own.
- The README walks a host from install to a polled invoice (and the tests run it),
  and shows a host reaching a remote connector.

### Changed

- `ConnectorRegistry.get_adapter` and `is_registered` answer for an alias a
  manifest declares, as `get_manifest` already did.
- Four ports are documented as optional and platform-specific:
  `install_self_delivery_judge`, `install_agent_advertiser`,
  `install_declaration_reader`, `install_tax_rate_source`. Nothing is removed.

### Deprecated, removed in 0.6.0

- The names 0.4.0 deprecated (`tenant_connector_id` as a keyword,
  `authenticate_with_tc`, `accepts_tenant_connector_id`,
  `RateLimiter.tenant_connector_id`) are kept one minor release longer than 0.4.0
  said, because connectors released against 0.4 still declare the old keyword. They
  go in 0.6.0.

## 0.4.1

- `authenticate_connection` (and its old name `authenticate_with_tc`) reads the connection's id only
  when the adapter takes one, as before 0.4.0. In 0.4.0 it read the id first, so a host that passed a
  connection with no id to an adapter that needs none had its authentication fail.

## 0.4.0

### Changed

- `authenticate` takes the host's id for a connection as `connection_id`.
  `RateLimiter`, `GraphQLClient` and `BaseERPAdapter.record_detected_version`
  take it under the same name, and `RateLimiter` exposes it as
  `connection_id`.
- `authenticate_connection(adapter, credentials, connection)` and
  `accepts_connection_id(adapter)` are the names of the two helpers a host
  authenticates an adapter through. `authenticate_connection` passes the id
  under whichever spelling the adapter declares.
- `toolkit.credentials.parse_credentials` names its argument `connection`.
- `StatusPayload.asp_reference_id` and `status_detail` describe the receiving
  service in general terms. Their names are unchanged.
- The conformance gate's check descriptions and details no longer cite
  internal tickets, and its production-readiness section describes the host's
  harness in general terms. A host that commits the rendered matrix renders it
  again.
- The fixture manifest schema's `$id` is
  `urn:erp-connector-sdk:connector-fixture-manifest`.
- Documentation throughout says what each part is for, without reference to
  the platform the package was extracted from.

### Deprecated, removed in 0.5.0

- The keyword `tenant_connector_id`, wherever `connection_id` now stands. Both
  pairings work until 0.5.0, each with a `DeprecationWarning`: a connector that
  declares the old keyword is called correctly by a host that passes the new
  one, and a connector that declares the new keyword is called correctly by a
  host that passes the old one.
- `authenticate_with_tc` and `accepts_tenant_connector_id`: the same objects as
  `authenticate_connection` and `accepts_connection_id`.
- `RateLimiter.tenant_connector_id`: read `connection_id`.

### Added

- The README: what a connector is, the contract in one page, a complete
  example connector that passes the conformance gate, and how to run the gate.
- This changelog.

## 0.3.3

- The conformance gate hands the evidence readers a directory when the host
  names no files for a connector.

## 0.3.2

- A host says where it keeps a connector's readiness evidence and the adopter
  test that wrote it (`GateHost.readiness_files`).

## 0.3.1

- The package declares its types: `py.typed` ships in the wheel.

## 0.3.0

- Two more ports: what a declaration says, and a country's tax rate.

## 0.2.0

- Bills (`BaseBillWriter`, `PurchaseVoucher`), webhooks, the edge agent's wire
  protocol, and eleven more ports.

## 0.1.0

- The first release: the normalised invoice, the adapter and normaliser bases,
  the capability flags, the manifest and registry, the host ports, the
  conformance gate and the toolkit.
