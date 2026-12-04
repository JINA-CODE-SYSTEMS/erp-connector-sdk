"""The base adapter hands a detected version to its host; it does not keep it itself.

``record_detected_version`` does the connector's half (trim the string, check it
against the declared versions, warn). The keeping is a port in
:mod:`erp_connector_sdk.host`.

These cases need no database and no web framework: the adapter under test is a
minimal one defined here, and the host is whatever the case installs.
"""

from __future__ import annotations

import logging

import pytest

from erp_connector_sdk import host
from erp_connector_sdk.adapter import BaseERPAdapter
from erp_connector_sdk.versions import SourceVersion


class _Adapter(BaseERPAdapter):
    """Just enough of an adapter to call the shared, non-abstract methods."""

    connector_type = "probe_3963"
    supported_versions = (SourceVersion(id="v18", label="18"),)

    def authenticate(self, credentials):  # pragma: no cover - not exercised
        raise NotImplementedError

    def health_check(self):  # pragma: no cover
        raise NotImplementedError

    def fetch_invoice(self, document_id):  # pragma: no cover
        raise NotImplementedError

    def fetch_invoices_since(self, since):  # pragma: no cover
        raise NotImplementedError

    def fetch_invoices_bulk(self, document_ids):  # pragma: no cover
        raise NotImplementedError

    def discover_entities(self):  # pragma: no cover
        raise NotImplementedError

    def discover_extension_fields(self, entity):  # pragma: no cover
        raise NotImplementedError

    def sample_invoices(self, count=20):  # pragma: no cover
        raise NotImplementedError

    def normalise(self, raw_data):  # pragma: no cover
        raise NotImplementedError


@pytest.fixture
def recorded():
    """Install a recorder that remembers its calls; put back whatever was installed before."""
    before = host.version_recorder()
    calls: list[tuple[str, str]] = []
    host.install_version_recorder(lambda connection_id, version: calls.append((connection_id, version)))
    try:
        yield calls
    finally:
        host.install_version_recorder(before)


@pytest.fixture
def no_host():
    before = host.version_recorder()
    host.reset_version_recorder()
    try:
        yield
    finally:
        host.install_version_recorder(before)


def test_the_base_adapter_no_longer_names_the_platform():
    """The module's imports are the SDK's and the standard library's, and nothing else."""
    import ast
    import inspect

    import erp_connector_sdk.adapter as module

    imported = set()
    for node in ast.walk(ast.parse(inspect.getsource(module))):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    outside_the_sdk = sorted(
        m
        for m in imported
        # ``collections``: ``read_records`` returns an ``Iterator``; ``functools`` and ``warnings`` hold a
        # connector's ``read_records`` to the 0.10.0 contract. Standard library.
        if m.split(".")[0]
        not in {
            "erp_connector_sdk",
            "__future__",
            "abc",
            "collections",
            "functools",
            "inspect",
            "logging",
            "datetime",
            "warnings",
        }
    )
    assert outside_the_sdk == [], f"erp_connector_sdk/adapter.py imports {outside_the_sdk}"


def test_detected_version_reaches_the_recorder_once(recorded):
    adapter = _Adapter()

    assert adapter.record_detected_version("conn-1", "  18.0  ") == "18.0"

    assert recorded == [("conn-1", "18.0")], "one call, with the trimmed string and the id as a string"


def test_an_empty_probe_or_a_missing_connection_records_nothing(recorded):
    adapter = _Adapter()

    assert adapter.record_detected_version("conn-1", "") == ""
    assert adapter.record_detected_version("conn-1", "   ") == ""
    assert adapter.record_detected_version(None, "18.0") == "18.0"
    assert adapter.record_detected_version("", "18.0") == "18.0"

    assert recorded == []


def test_without_a_recorder_recording_is_a_no_op(no_host, caplog):
    adapter = _Adapter()

    with caplog.at_level(logging.WARNING):
        assert adapter.record_detected_version("conn-1", "18.0") == "18.0"

    # Supported version, no host: nothing to say. On the edge agent this used to log
    # "Could not record detected ... version" on every authenticate, because the import
    # of connectors.models failed there.
    assert caplog.records == []


def test_a_failing_recorder_never_raises_into_the_adapter(caplog):
    before = host.version_recorder()

    def broken(connection_id: str, version: str) -> None:
        raise RuntimeError("the host's database is down")

    host.install_version_recorder(broken)
    try:
        with caplog.at_level(logging.WARNING):
            assert _Adapter().record_detected_version("conn-1", "18.0") == "18.0"
    finally:
        host.install_version_recorder(before)

    assert [r.getMessage() for r in caplog.records] == ["Could not record detected probe_3963 version for tc=conn-1"]


def test_out_of_range_version_still_warns(recorded, caplog):
    with caplog.at_level(logging.WARNING):
        assert _Adapter().record_detected_version("conn-1", "12.0") == "12.0"

    assert len(caplog.records) == 1
    assert "outside the supported set" in caplog.records[0].getMessage()
    # Warn, never block: the version is still handed to the host.
    assert recorded == [("conn-1", "12.0")]


def test_the_recorder_is_read_when_called_not_when_imported(no_host):
    """A host may install its recorder after the adapter module is loaded and an adapter is built."""
    adapter = _Adapter()
    calls: list[tuple[str, str]] = []
    before = host.version_recorder()

    host.install_version_recorder(lambda connection_id, version: calls.append((connection_id, version)))
    try:
        adapter.record_detected_version("conn-late", "18.0")
    finally:
        host.install_version_recorder(before)

    assert calls == [("conn-late", "18.0")]


def test_the_poll_skip_signal_is_the_sdks():
    """A connector that skips a tick on purpose says so with the SDK's own signal."""
    from erp_connector_sdk import adapter as sdk_adapter
    from erp_connector_sdk.adapter import PollSkipped

    assert PollSkipped.__module__ == "erp_connector_sdk.adapter"
    skipped = PollSkipped("lock_held")
    assert (skipped.reason, str(skipped)) == ("lock_held", "lock_held")
    # A signal, not an error a broad handler for failures should take for one of its own kinds.
    assert isinstance(skipped, Exception) and not isinstance(skipped, RuntimeError | ValueError | LookupError)
    assert "host must not move its cursor" in (sdk_adapter.PollSkipped.__doc__ or "")
