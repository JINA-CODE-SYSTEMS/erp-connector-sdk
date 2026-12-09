"""Helpers a connector uses to reach its ERP.

Not part of what a connector must implement; what it may lean on, so that
twenty connectors do not each write their own TLS policy and token refresh:

* :mod:`erp_connector_sdk.toolkit.http` - sessions and contexts that refuse
  anything below TLS 1.2 and verify certificates;
* :mod:`erp_connector_sdk.toolkit.oauth2` - a generic OAuth2 client-credentials
  and refresh-token handler built on the auth base;
* :mod:`erp_connector_sdk.toolkit.rate_limiter` - a per-connection rate limiter
  whose counter store the host installs, with even spacing when it installs none;
* :mod:`erp_connector_sdk.toolkit.graphql` - a thin GraphQL-over-HTTP transport
  with retry, a page-size cap and the limiter;
* :mod:`erp_connector_sdk.toolkit.credentials` - ``parse_credentials``, a stored
  credential blob read as a dict, never raising on bad content;
* :mod:`erp_connector_sdk.toolkit.client` - ``BaseERPClient``, the older client
  interface five connectors still extend;
* :mod:`erp_connector_sdk.toolkit.countries` - ``country_code``, a country's name, alias or
  code read as ISO 3166-1 alpha-2 (needs ``pycountry``, imported when first used);
* :mod:`erp_connector_sdk.toolkit.time_cursor` - a cursor read for an ERP that filters by
  time of change only: ``modified:<UTC>`` cursors, held back to the read's start (0.13.0);
* :mod:`erp_connector_sdk.toolkit.webhook_security` - what every webhook-receiving
  connector checks: an HMAC-SHA256 signature, a freshness window, and limits on a
  payload's size, depth and field count.

These are the SDK's only modules with third-party dependencies beyond pydantic
(``requests``, ``httpx``, ``certifi``, and ``pycountry`` for the one module that reads
countries). The boundary contract forbids this
repository's packages and the web framework, not an HTTP library.
"""
