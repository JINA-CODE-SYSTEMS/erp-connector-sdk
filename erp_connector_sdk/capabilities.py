"""The capability flags a connector declares on its adapter's ``capabilities`` tuple.

A flag is a promise about the connector's own code, checked by the conformance
gate: declaring one without the method that backs it fails the gate. Flags are
plain strings so a declaration needs nothing but this module.

* ``FETCH``, ``NORMALISE``: reads documents and normalises them.
* ``POLL``, ``EVENT``: learns of new documents by polling, or from its ERP's webhooks.
* ``STATUS_WB``, ``ERROR_WB``: writes a status, or an error, back to the ERP
  (overrides ``write_status`` / ``write_error``).
* ``DISCOVERY``: says what the ERP holds, custom fields included.
* ``MC``: says which company of several in one ERP instance issued a document
  (``resolve_company_context``).
* ``BRANCH_KEY``: says which branch of one company issued it (``resolve_branch_key``).
* ``SELLER_ADDR_PER_INVOICE``: emits each invoice's own issuing address.
* ``MANUAL_PULL``: lists recent documents for a person to pick from.
* ``FETCH_BY_REFERENCE``: looks one document up by its number or record id.
* ``INBOUND_WRITE``: writes received bills into its ERP instead of reading invoices.
* ``BOOKS_READ``, ``BOOKS_WRITE``: reads, or writes, whole books
  (:mod:`erp_connector_sdk.records`), with ``books_read_kinds`` /
  ``books_write_kinds`` and ``books_control_facts`` on the adapter.
* ``BOOKS_NO_LOOKUP``: writes books but cannot find a record it already wrote.
* ``BOOKS_CURSOR``: reads a kind from a cursor (``read_records(kind, cursor=...)``)
  and says where the next read starts (0.10.0).
* ``BOOKS_TOMBSTONES``: answers a deleted, cancelled, voided or unposted record it read
  as a ``RecordTombstone`` (overrides ``tombstone_for``) (0.9.0); in a cursor read the
  tombstone takes the record's place (0.10.0).
* ``RECORD_STATUS_WB``: writes a status onto a record of the books, a supplier or a
  purchase voucher (``write_record_status``, ``record_status_kinds``) (0.10.0).
* ``BOOKS_TOTALS``: answers per-party totals of a voucher type for a period
  (``read_totals``, ``books_totals_kinds``) (0.10.0).
* ``RECORD_ATTACHMENTS``: lists the files attached to a record and reads one
  (``list_attachments``, ``read_attachment``, ``attachment_kinds``) (0.13.0).
"""

from __future__ import annotations

FETCH = "FETCH"
POLL = "POLL"
EVENT = "EVENT"
STATUS_WB = "STATUS_WB"
ERROR_WB = "ERROR_WB"
DISCOVERY = "DISCOVERY"
NORMALISE = "NORMALISE"
# A single ERP instance hosts a parent and subsidiary companies, and each
# invoice's seller (tax number, address, legal registration) must be resolved
# from THAT invoice's owning company, not a fixed per-connector default. A
# connector declares ``MC`` only when it can distinguish the owning company per
# invoice (``resolve_company_context``).
MC = "MC"
# The connector can list recent documents for a person to pick from by hand
# (``fetch_recent_documents`` on its client). A screen that offers "add
# invoices" reads this flag instead of keeping its own list of connectors.
MANUAL_PULL = "MANUAL_PULL"
# The connector can look ONE document up by its invoice number or ERP record id
# (``fetch_document_by_reference``, on the adapter itself or on the ERP client
# it wraps). Declared, not inferred: a screen that offers "pull one invoice by
# number" must know before any pull, and inferring it needs an authenticated
# client. Hold every declaration to what the code implements, so the flag
# cannot drift from the method in either direction.
FETCH_BY_REFERENCE = "FETCH_BY_REFERENCE"
# The connector writes RECEIVED bills into its ERP (an inbound bill writer
# declared in its manifest's ``bill_writer_factory`` slot) and fetches nothing
# outbound. An inbound-only connector declares this INSTEAD of ``FETCH``; the
# conformance gate accepts it at BASELINE only together with a registered bill
# writer, so the flag alone proves nothing.
INBOUND_WRITE = "INBOUND_WRITE"
# The connector can say which BRANCH of one legal entity issued an invoice (a
# location, business unit or branch code), through ``resolve_branch_key``.
# Declared only together with that override (the conformance gate enforces it,
# as it does for ``MC``).
BRANCH_KEY = "BRANCH_KEY"
# The seller address the connector emits is the invoice's OWN issuing location
# (Odoo's invoice company, ERPNext's ``company_address``), not one company-level
# address stamped on every invoice. Only then can an address tell two branches
# apart. A host that resolves branches by address reads this same constant, so
# the resolver and the declarations cannot drift.
SELLER_ADDR_PER_INVOICE = "SELLER_ADDR_PER_INVOICE"
# The connector reads whole books, not only sales invoices: it overrides
# ``read_records`` and ``typed_record`` and names the record kinds it reads in
# ``books_read_kinds`` (``erp_connector_sdk.records.RECORD_KINDS``). The flag, the
# methods and a non-empty set of kinds travel together; the conformance gate
# checks it. With either books flag the connector states its ``books_control_facts``.
BOOKS_READ = "BOOKS_READ"
# The connector writes typed book records into its ERP: it overrides
# ``write_record`` and names the kinds it writes in ``books_write_kinds``. Held
# to the same three-way consistency as ``BOOKS_READ``.
BOOKS_WRITE = "BOOKS_WRITE"
# The connector writes book records but CANNOT look one up by an external
# reference, so it cannot tell that a write was already made. Declared only
# together with ``BOOKS_WRITE``. The caller then owns de-duplication: it must
# not send the same record twice.
BOOKS_NO_LOOKUP = "BOOKS_NO_LOOKUP"
# A record the connector reads that the ERP deleted, cancelled, voided or unposted is
# answered by ``tombstone_for`` as a ``RecordTombstone``, so a host need not tell "gone"
# from "malformed" by a ``NotTypeable``'s sentence. Declared exactly when the connector
# overrides ``tombstone_for``, and only with ``BOOKS_READ``; the conformance gate checks it.
BOOKS_TOMBSTONES = "BOOKS_TOMBSTONES"

# The connector reads a kind from a cursor: ``read_records(kind, cursor=...)`` takes
# the position the last read ended at and the read says where the next one starts
# (``RecordStream.next_cursor``). Declared exactly when its ``read_records`` takes
# ``cursor``, and only with ``BOOKS_READ``; the conformance gate checks both ways.
BOOKS_CURSOR = "BOOKS_CURSOR"
# The connector writes a status onto a record of the books (a supplier, a purchase
# voucher): ``write_record_status`` overridden and ``record_status_kinds`` named,
# all three together. The words of the status are the host's; the connector adds none.
RECORD_STATUS_WB = "RECORD_STATUS_WB"
# The connector answers per-party totals of a voucher type for a period, from its
# ERP's own report: ``read_totals`` overridden and ``books_totals_kinds`` named, all
# three together. A host compares them with what it read, to know the read is whole.
BOOKS_TOTALS = "BOOKS_TOTALS"
# The connector lists the files attached to a record of the books and reads one, whole
# and bounded (``erp_connector_sdk.attachments``): ``list_attachments`` and
# ``read_attachment`` overridden and ``attachment_kinds`` named, all together (0.13.0).
RECORD_ATTACHMENTS = "RECORD_ATTACHMENTS"

__all__ = [
    "BOOKS_CURSOR",
    "BOOKS_NO_LOOKUP",
    "BOOKS_READ",
    "BOOKS_TOMBSTONES",
    "BOOKS_TOTALS",
    "BOOKS_WRITE",
    "BRANCH_KEY",
    "DISCOVERY",
    "ERROR_WB",
    "EVENT",
    "FETCH",
    "FETCH_BY_REFERENCE",
    "INBOUND_WRITE",
    "MANUAL_PULL",
    "MC",
    "NORMALISE",
    "POLL",
    "RECORD_ATTACHMENTS",
    "RECORD_STATUS_WB",
    "SELLER_ADDR_PER_INVOICE",
    "STATUS_WB",
]
