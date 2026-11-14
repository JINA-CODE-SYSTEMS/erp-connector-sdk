# Changelog

Every release is a tag, `v<version>`, and a tag is never moved. What a version
number promises is in the README, under *What a version number promises*.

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
