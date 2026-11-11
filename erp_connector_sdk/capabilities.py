"""The capability flags a connector declares on its adapter's ``capabilities`` tuple.

A flag is a promise about the connector's own code, checked by the conformance
gate: declaring one without the method that backs it fails the gate. Flags are
plain strings so a declaration needs nothing but this module.

Moved here from ``connectors/base/adapter.py`` (#3961), which re-exports them.
"""

from __future__ import annotations

FETCH = "FETCH"
POLL = "POLL"
EVENT = "EVENT"
STATUS_WB = "STATUS_WB"
ERROR_WB = "ERROR_WB"
DISCOVERY = "DISCOVERY"
NORMALISE = "NORMALISE"
# F-MC-01 (#252) — a single ERP instance hosts parent + subsidiary companies,
# and each invoice's seller (TRN / address / legal registration) must be
# resolved from THAT invoice's owning company, not a fixed per-connector
# default. A connector declares ``MC`` only when it can distinguish the owning
# company per invoice (``resolve_company_context``). Supersedes F-BC-07.
MC = "MC"
# #674 — the onboarding review's manual "search + add invoices" flow
# (SampleBundleSearchView.fetch_recent_documents) is v1-QBO/QBD-only; a
# connector declares ``MANUAL_PULL`` only when its client implements
# ``fetch_recent_documents``. Lets the frontend gate the "+ Add invoices"
# button on a real capability flag instead of hardcoding a connector-code list.
MANUAL_PULL = "MANUAL_PULL"
# #2134 — the connector can look ONE document up by its invoice number or ERP
# record id (``fetch_document_by_reference``, on the adapter itself or on the
# ERP client it wraps). Declared, not inferred: the screens that offer "pull one
# invoice by number" must know before any pull, and inferring it needs an
# authenticated client. ``connectors/tests/test_pull_by_reference_capability_2134.py``
# holds every declaration to what the code actually implements, so the flag
# cannot drift from the method in either direction.
FETCH_BY_REFERENCE = "FETCH_BY_REFERENCE"
# #2646 — the connector writes RECEIVED bills into its ERP (an inbound bill
# writer declared in its manifest's ``bill_writer_factory`` slot)
# and fetches nothing outbound. An inbound-only connector declares this INSTEAD
# of ``FETCH``; the conformance gate accepts it at BASELINE only together with a
# registered bill writer, so the flag alone proves nothing.
INBOUND_WRITE = "INBOUND_WRITE"
# #3063 — the connector can say which BRANCH of one legal entity issued an
# invoice (a location, business unit or branch code), through
# ``resolve_branch_key``. Declared only together with that override (the
# conformance gate enforces it, as it does for ``MC``).
BRANCH_KEY = "BRANCH_KEY"
# #3063 — the seller address the connector emits is the invoice's OWN issuing
# location (Odoo's invoice company, ERPNext's ``company_address``), not one
# company-level address stamped on every invoice. Only then can an address tell
# two branches apart. Defined here, once: the branch resolver reads the same
# constant (``core.onboarding.seller_address.PER_INVOICE_SELLER_ADDRESS``), so
# the resolver and the declarations cannot drift.
SELLER_ADDR_PER_INVOICE = "SELLER_ADDR_PER_INVOICE"
# #3970 — the connector reads whole books, not only sales invoices: it overrides
# ``read_records`` and names the record kinds it reads in ``books_read_kinds``
# (``erp_connector_sdk.records.RECORD_KINDS``). The flag, the method and a
# non-empty set of kinds travel together; the conformance gate enforces it.
BOOKS_READ = "BOOKS_READ"
# #3970 — the connector writes typed book records into its ERP: it overrides
# ``write_record`` and names the kinds it writes in ``books_write_kinds``. Held
# to the same three-way consistency as ``BOOKS_READ``.
BOOKS_WRITE = "BOOKS_WRITE"
# #3970 — the connector writes book records but CANNOT look one up by an
# external reference, so it cannot tell that a write was already made. Declared
# only together with ``BOOKS_WRITE``. The caller then owns de-duplication: it
# must not send the same record twice.
BOOKS_NO_LOOKUP = "BOOKS_NO_LOOKUP"

__all__ = [
    "BOOKS_NO_LOOKUP",
    "BOOKS_READ",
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
    "SELLER_ADDR_PER_INVOICE",
    "STATUS_WB",
]
