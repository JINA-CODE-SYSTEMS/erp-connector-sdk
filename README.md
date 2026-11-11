# erp-connector-sdk

The contract an ERP connector is built on. A connector talks to one ERP and
knows nothing about what its output is used for; this package is everything it
may depend on.

- `erp_connector_sdk.invoice`: `NormalisedInvoice`, the raw ERP document in a standard shape.
- `erp_connector_sdk.adapter`, `erp_connector_sdk.normaliser`: the base classes every connector extends.
- `erp_connector_sdk.capabilities`, `types`, `auth`, `versions`, `hunt`: what a connector declares and answers.
- `erp_connector_sdk.records`: whole books. The raw record a connector reads and the six typed records it writes.
- `erp_connector_sdk.manifest`, `registry`: how a connector says what it is, and the registry a host keeps.
- `erp_connector_sdk.host`: ports. What a connector asks of whatever hosts it (a cache, sync cursors, a named lock, configuration, where an outbound call may go).
- `erp_connector_sdk.conformance`: the gate every connector is held to.
- `erp_connector_sdk.toolkit`: helpers for reaching an ERP (TLS-pinned HTTP, OAuth2, a rate limiter, GraphQL, webhook checks).

It imports no web framework and no task queue.

## Install

Installs are from git tags; there is no package registry.

```
pip install "erp-connector-sdk @ git+https://github.com/JINA-CODE-SYSTEMS/erp-connector-sdk.git@v0.1.0"
```

An application pins a tag exactly. Another package declares a version range.

## Develop

```
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e ".[dev]"
./hooks/install.sh
```

There are no Actions workflows. The `pre-push` hook runs `ruff check`,
`ruff format --check`, the import contract (`lint-imports`) and the tests, and
refuses the push if any of them fails.

## Versions

`pyproject.toml` holds the version and the tag is `v<version>`. A tag is never
moved: a fix is the next version.
