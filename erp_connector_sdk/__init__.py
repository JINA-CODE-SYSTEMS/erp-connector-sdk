"""The connector SDK: the contract every ERP connector is built on.

A connector talks to one ERP and knows nothing about what its output is used
for. This package is everything it may depend on:

* :mod:`erp_connector_sdk.invoice` - ``NormalisedInvoice``, the raw ERP document
  in a standard shape;
* :mod:`erp_connector_sdk.capabilities` - the flags a connector declares;
* :mod:`erp_connector_sdk.types` - health, status and error payloads, entity and
  field metadata;
* :mod:`erp_connector_sdk.auth` - the authenticated session and the auth base;
* :mod:`erp_connector_sdk.versions` - declared source-system versions;
* :mod:`erp_connector_sdk.hunt` - what a connector can ask its ERP for directly;
* :mod:`erp_connector_sdk.records` - whole books: the raw record a connector reads, the six
  typed records it types it into and writes (customers, suppliers, items, ledgers, tax codes,
  vouchers), and the control facts of how its ERP keeps books;
* :mod:`erp_connector_sdk.books_cursor` - where a connection's cursor reads stand, kept through the
  host's cursor-store port (0.10.0);
* :mod:`erp_connector_sdk.bills` - booking a received purchase document: ``BaseBillWriter`` and the
  resolved ``PurchaseVoucher`` it is handed;
* :mod:`erp_connector_sdk.webhooks` - what a connector supplies to receive its ERP's webhooks;
* :mod:`erp_connector_sdk.agent_protocol` - the wire to a connector that runs somewhere else, and
  :mod:`erp_connector_sdk.wire` - the shapes each of its commands carries;
* :mod:`erp_connector_sdk.remote` - ``RemoteAdapter`` and ``HttpsCommander``: a host reaches such a
  connector with this package alone; :mod:`erp_connector_sdk.serve` - the far side's answering;
* :mod:`erp_connector_sdk.mcp` - the reads as tools for an assistant: a Model Context Protocol server over
  the shared commands, one layer for every connector (0.11.0), and the writes where a host and a
  connection both allow them (0.12.0);
* :mod:`erp_connector_sdk.adapter` - ``BaseERPAdapter``, the class every connector extends;
* :mod:`erp_connector_sdk.normaliser` - ``BaseNormaliser``, the class every normaliser extends;
* :mod:`erp_connector_sdk.review_flags` - how a connector says a person must look at something;
* :mod:`erp_connector_sdk.money` and :mod:`erp_connector_sdk.currency` - amounts at the ERP's
  own precision, and the ISO 4217 minor units;
* :mod:`erp_connector_sdk.manifest` and :mod:`erp_connector_sdk.registry` - how a connector
  declares what it is and does, and the registry a host keeps those declarations in;
* :mod:`erp_connector_sdk.conformance` - the gate every connector is held to, its fixture
  library and its readiness evidence. A connector author runs it against their own package;
* :mod:`erp_connector_sdk.host` - ports: what a connector hands to whatever hosts it;
* :mod:`erp_connector_sdk.toolkit` - helpers for reaching an ERP: TLS-pinned HTTP, OAuth2;
* :mod:`erp_connector_sdk.outbound` - which addresses a call may reach when someone else chose
  the address: ``check_url``, ``check_host``, ``check_peer`` and ``address_refusal``.

THE BOUNDARY. This package imports no web framework and no task queue, directly
or through a chain, and nothing from whatever product hosts it. An import
contract holds the first half and the SDK's own tests prove the runtime half in
a fresh interpreter. A fact only a host knows (a
database row, a setting) reaches this package through an argument or a port the
host installs, never through an import here.
"""
