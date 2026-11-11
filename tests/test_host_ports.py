"""#3973 — two more ports: the host's cache, and where a connection's sync cursors are kept.

A connector asks ``erp_connector_sdk.host`` and never learns where either is. With
no host each has an in-process default, which is the whole requirement for one
process on a customer's own machine. These cases hold the defaults and the port
rules: read at call time, installing twice changes nothing.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from erp_connector_sdk import host
from erp_connector_sdk.host import InProcessCache, InProcessCursorStore, InProcessLock


@pytest.fixture
def no_host() -> Iterator[None]:
    """The ports as a process with no host sees them. Restores what was installed."""
    cache_provider, cursor_provider = host._cache_provider, host._cursor_store_provider
    lock_factory = host._lock_factory
    config_reader = host._config_reader
    outbound_router = host._outbound_router
    host.reset_cache()
    host.reset_cursor_store()
    host.reset_lock_factory()
    host.reset_config_reader()
    host.reset_outbound_router()
    try:
        yield
    finally:
        host.install_cache(cache_provider)
        host.install_cursor_store(cursor_provider)
        host.install_lock_factory(lock_factory)
        host.install_config_reader(config_reader)
        host.install_outbound_router(outbound_router)


def test_the_default_cache_keeps_and_expires():
    now = [100.0]
    cache = InProcessCache(clock=lambda: now[0])

    assert cache.get("token") is None and cache.get("token", "fallback") == "fallback"
    cache.set("token", {"access": "abc"}, timeout=30)
    cache.set("forever", 1)
    assert cache.get("token") == {"access": "abc"}

    now[0] += 29.9
    assert cache.get("token") == {"access": "abc"}, "kept until its timeout"
    now[0] += 0.2
    assert cache.get("token") is None, "gone at its timeout"
    assert cache.get("forever") == 1, "no timeout: kept until deleted"

    cache.delete("forever")
    cache.delete("never-set")  # deleting what is not there is not an error
    assert cache.get("forever") is None


def test_the_cache_port_is_asked_at_call_time(no_host):
    assert isinstance(host.cache(), InProcessCache)
    host.cache().set("k", "in-process")

    mine = InProcessCache()
    provider = lambda: mine  # noqa: E731
    host.install_cache(provider)
    host.install_cache(provider)  # installing again changes nothing
    assert host.cache() is mine and host.cache().get("k") is None, "the host's cache, not the default"
    host.cache().set("k", "hosted")

    host.reset_cache()
    assert host.cache().get("k") is None, "back to the default, emptied"
    assert mine.get("k") == "hosted"


def test_cursors_are_merged_under_the_stores_lock_never_written_blind():
    """Two polls of one connection overlap: the slower one's lower mark must not win."""
    store = InProcessCursorStore()

    def raise_to(mark: int):
        def merge(stored: dict) -> dict:
            return {
                **stored,
                "max_id": max(int(stored.get("max_id", 0)), mark),
                "seen": [*stored.get("seen", []), mark],
            }

        return merge

    # Both polls read the bag before either wrote: each holds a stale copy.
    stale_a, stale_b = store.read("c-1"), store.read("c-1")
    assert stale_a == stale_b == {}

    # The faster poll commits a higher mark first; the slower one then commits a lower.
    assert store.update("c-1", raise_to(900)) == {"max_id": 900, "seen": [900]}
    assert store.update("c-1", raise_to(400)) == {"max_id": 900, "seen": [900, 400]}
    assert store.read("c-1")["max_id"] == 900, "the merge saw the stored bag, not the stale copy"

    # Another connection has its own bag.
    assert store.read("c-2") == {}
    store.update("c-2", raise_to(5))
    assert store.read("c-1")["max_id"] == 900 and store.read("c-2")["max_id"] == 5

    # What comes back is a copy: changing it changes nothing stored.
    held = store.read("c-1")
    held["max_id"] = 0
    assert store.read("c-1")["max_id"] == 900


def test_a_merge_that_changes_nothing_writes_nothing():
    store = InProcessCursorStore()
    store.update("c-1", lambda stored: {"max_id": 7})
    calls = []

    def unchanged(stored: dict) -> dict | None:
        calls.append(dict(stored))
        return None

    assert store.update("c-1", unchanged) == {"max_id": 7}
    assert store.update("c-1", lambda stored: dict(stored)) == {"max_id": 7}
    assert calls == [{"max_id": 7}] and store.read("c-1") == {"max_id": 7}

    # The merge is handed a copy: changing it in place and answering None stores nothing.
    def scribble(stored: dict) -> None:
        stored["max_id"] = 0

    store.update("c-1", scribble)
    assert store.read("c-1") == {"max_id": 7}


def test_the_cursor_port_is_asked_at_call_time(no_host):
    assert isinstance(host.cursor_store(), InProcessCursorStore)
    mine = InProcessCursorStore()
    provider = lambda: mine  # noqa: E731
    host.install_cursor_store(provider)
    host.install_cursor_store(provider)
    host.cursor_store().update("c-1", lambda stored: {"max_id": 3})
    assert mine.read("c-1") == {"max_id": 3}
    host.reset_cursor_store()
    assert host.cursor_store().read("c-1") == {}


def test_a_named_lock_holds_two_takers_apart(no_host):
    """Two workers refreshing one connection: the second does not get the lock the first holds."""
    first, second = host.lock("refresh:c-1", ttl=30), host.lock("refresh:c-1", ttl=30)
    assert isinstance(first, InProcessLock) and first is not second

    assert first.acquire(blocking=True, timeout=1) is True
    assert second.acquire(blocking=False) is False, "held by the first taker"
    assert second.acquire(blocking=True, timeout=0.01) is False, "and still held when the wait runs out"
    assert second.release() is False, "a taker that never got the lock releases nothing"

    # Another connection's lock is another lock.
    other = host.lock("refresh:c-2")
    assert other.acquire(blocking=False) is True and other.release() is True

    assert first.release() is True and first.release() is False
    assert second.acquire(blocking=False) is True, "free once the holder lets go"
    assert second.release() is True


def test_the_lock_port_is_asked_at_call_time(no_host):
    made = []

    class _Hosted:
        def __init__(self, key: str, ttl: int) -> None:
            made.append((key, ttl))

        def acquire(self, blocking: bool = True, timeout: float | None = None) -> bool:
            return True

        def release(self) -> bool:
            return True

    host.install_lock_factory(_Hosted)
    host.install_lock_factory(_Hosted)
    assert isinstance(host.lock("refresh:c-1", ttl=45), _Hosted) and made == [("refresh:c-1", 45)]
    host.reset_lock_factory()
    assert isinstance(host.lock("refresh:c-1"), InProcessLock)


def test_configuration_is_the_default_until_a_host_answers(no_host):
    """With no host nothing is configured: a connector gets the cautious answer it asked for."""
    assert host.config("DIRECTORY_MOCK", True) is True
    assert host.config("WATCHED_IDS", ()) == ()
    assert host.config("ANYTHING") is None

    configured = {"DIRECTORY_MOCK": False}
    reader = lambda name, default: configured.get(name, default)  # noqa: E731
    host.install_config_reader(reader)
    host.install_config_reader(reader)
    assert host.config("DIRECTORY_MOCK", True) is False
    assert host.config("WATCHED_IDS", ()) == (), "what the host did not configure is still the default"

    # Read at call time: a value the host changes later is the one a connector sees.
    configured["WATCHED_IDS"] = ("A1",)
    assert host.config("WATCHED_IDS", ()) == ("A1",)
    host.reset_config_reader()
    assert host.config("DIRECTORY_MOCK", True) is True


# ── where an outbound call really goes ────────────────────


def test_an_outbound_call_goes_where_asked_until_a_host_routes_it(no_host):
    """With no host there is no trial connection to keep apart: the call goes where the customer said."""
    route = host.outbound_route("conn-1", "https://erp.customer.example/status", purpose="write_status")
    assert route == host.OutboundRoute(url="https://erp.customer.example/status", with_credentials=True)
    assert route.send

    # The two answers a host can give besides "as asked".
    assert not host.OutboundRoute(url=None, with_credentials=False).send
    assert not host.OutboundRoute(url="", with_credentials=False).send
    elsewhere = host.OutboundRoute(url="https://sink.example/hook", with_credentials=False)
    assert elsewhere.send and not elsewhere.with_credentials


def test_the_outbound_router_is_asked_at_call_time(no_host):
    asked: list[tuple[str, str, str, str]] = []

    def nowhere(connection_id: str, url: str, purpose: str, reference: str) -> host.OutboundRoute:
        asked.append((connection_id, url, purpose, reference))
        return host.OutboundRoute(url=None, with_credentials=False)

    # Installed after this module (and any connector) was imported, and twice.
    host.install_outbound_router(nowhere)
    host.install_outbound_router(nowhere)
    route = host.outbound_route("conn-1", "https://a.example/cb", purpose="write_error", reference="INV-9")
    assert not route.send
    assert asked == [("conn-1", "https://a.example/cb", "write_error", "INV-9")], "asked once, with what was passed"

    host.reset_outbound_router()
    assert host.outbound_route("conn-1", "https://a.example/cb", purpose="write_error").url == "https://a.example/cb"
