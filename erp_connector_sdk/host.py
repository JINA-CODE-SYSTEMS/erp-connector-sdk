"""Ports: what a connector hands to whatever is hosting it (#3963).

A connector knows nothing about the product it runs inside. Some of what it
learns is still worth keeping (the version its ERP reports, for one), and where
that is kept is the host's business: a row in a database on a platform, nothing
at all on the edge agent or in a test.

A port is a module-level callable with a do-nothing default. The host installs
its own from wherever it starts up; a connector calls the port and never knows
which it got. It is the pattern ``jurisdictions.ports`` uses in the other
direction, for facts a host supplies.

Rules for a port:

* **Read at call time, never at import.** A host may install its callable after
  connector modules are imported, so nothing may capture a port in a default
  argument or a module-level name.
* **Installing is idempotent.** Start-up code runs more than once (a web
  framework's app-ready hook does), and installing the same callable again changes
  nothing.
* **A port never raises into a connector.** The caller wraps the call: a host
  whose database is down must not turn a successful ERP call into a failure.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

#: ``recorder(connection_id, detected_version)``. *connection_id* is whatever
#: opaque id the host gave the connector for this connection.
VersionRecorder = Callable[[str, str], None]


def _record_nothing(connection_id: str, detected_version: str) -> None:
    """The default: no host, so nowhere to keep it."""


_version_recorder: VersionRecorder = _record_nothing


def install_version_recorder(recorder: VersionRecorder) -> None:
    """Make *recorder* the host's way of keeping a detected source-system version."""
    global _version_recorder  # noqa: PLW0603 — the port IS this one module-level slot
    _version_recorder = recorder


def reset_version_recorder() -> None:
    """Back to the do-nothing default. For a test that installed its own."""
    install_version_recorder(_record_nothing)


def version_recorder() -> VersionRecorder:
    """The recorder installed right now. Call it; do not keep it."""
    return _version_recorder


# ── a cache (#3973) ──────────────────────────────────────
# A connector keeps short-lived things between calls: a session token until it
# expires, a pushed payload until it is fetched. Where they are kept is the
# host's business. On a platform with several worker processes it must be a
# store they share, or a token one worker fetched is fetched again by the next.


class Cache(Protocol):
    """What a connector may ask of the host's cache. Three calls, nothing more."""

    def get(self, key: str, default: Any = None) -> Any: ...

    def set(self, key: str, value: Any, timeout: float | None = None) -> None:
        """Keep *value* for *timeout* seconds; ``None`` keeps it until deleted."""
        ...

    def delete(self, key: str) -> None: ...


class InProcessCache:
    """The default: a dict in this process, with expiry. One lock around every call.

    What a connector gets with no host: it still caches within the process, which
    is the whole requirement for one process on a customer's own machine.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._lock = threading.Lock()
        self._clock = clock
        self._entries: dict[str, tuple[Any, float | None]] = {}

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return default
            value, expires_at = entry
            if expires_at is not None and self._clock() >= expires_at:
                del self._entries[key]
                return default
            return value

    def set(self, key: str, value: Any, timeout: float | None = None) -> None:
        with self._lock:
            self._entries[key] = (value, None if timeout is None else self._clock() + timeout)

    def delete(self, key: str) -> None:
        with self._lock:
            self._entries.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


#: ``provider()`` answers the host's cache. Asked on every use, so a host whose
#: cache is configured after connector modules are imported is still the one used.
CacheProvider = Callable[[], Cache]

_IN_PROCESS_CACHE = InProcessCache()


def _in_process_cache() -> Cache:
    return _IN_PROCESS_CACHE


_cache_provider: CacheProvider = _in_process_cache


def install_cache(provider: CacheProvider) -> None:
    """Make *provider* the way every connector in this process finds the host's cache."""
    global _cache_provider  # noqa: PLW0603 — the port IS this one module-level slot
    _cache_provider = provider


def reset_cache() -> None:
    """Back to the in-process default, emptied. For a test that installed its own."""
    _IN_PROCESS_CACHE.clear()
    install_cache(_in_process_cache)


def cache() -> Cache:
    """The host's cache right now. Call it where it is used; do not keep it."""
    return _cache_provider()


# ── sync cursors (#3973) ─────────────────────────────────
# A connector that pages its ERP by "what changed since" keeps its position: a
# small bag of values per connection. The host stores it. Two polls of one
# connection can overlap (a poll can outlive its lock), so the bag is never
# written blind: the connector hands the host a MERGE, and the host runs it on
# the stored bag under a lock on that connection. A slower poll's lower mark then
# cannot overwrite a faster poll's higher one.

#: ``merge(stored)`` is given a copy of the stored bag and answers the bag to store,
#: or ``None`` to leave it as it is.
CursorMerge = Callable[[dict[str, Any]], "dict[str, Any] | None"]


class CursorStore(Protocol):
    """Where a connection's sync cursors are kept."""

    def read(self, connection_id: str) -> dict[str, Any]:
        """The stored bag for *connection_id*; empty when there is none."""
        ...

    def update(self, connection_id: str, merge: CursorMerge) -> dict[str, Any] | None:
        """Run *merge* on the stored bag under a lock on that connection and store its answer.

        Reading the bag, merging and writing are one step as any other updater of
        the same connection sees it. Answers the bag now stored, or ``None`` when
        the host does not know the connection (*merge* is then never called).
        Nothing is written when *merge* answers ``None`` or an equal bag.
        """
        ...


class InProcessCursorStore:
    """The default: bags held in this process, one lock around every read and update."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._bags: dict[str, dict[str, Any]] = {}

    def read(self, connection_id: str) -> dict[str, Any]:
        with self._lock:
            return dict(self._bags.get(connection_id, {}))

    def update(self, connection_id: str, merge: CursorMerge) -> dict[str, Any] | None:
        with self._lock:
            current = dict(self._bags.get(connection_id, {}))
            merged = merge(dict(current))
            if merged is not None and merged != current:
                self._bags[connection_id] = dict(merged)
                return dict(merged)
            return current

    def clear(self) -> None:
        with self._lock:
            self._bags.clear()


CursorStoreProvider = Callable[[], CursorStore]

_IN_PROCESS_CURSORS = InProcessCursorStore()


def _in_process_cursors() -> CursorStore:
    return _IN_PROCESS_CURSORS


_cursor_store_provider: CursorStoreProvider = _in_process_cursors


def install_cursor_store(provider: CursorStoreProvider) -> None:
    """Make *provider* the way every connector in this process finds the host's cursor store."""
    global _cursor_store_provider  # noqa: PLW0603 — the port IS this one module-level slot
    _cursor_store_provider = provider


def reset_cursor_store() -> None:
    """Back to the in-process default, emptied. For a test that installed its own."""
    _IN_PROCESS_CURSORS.clear()
    install_cursor_store(_in_process_cursors)


def cursor_store() -> CursorStore:
    """The host's cursor store right now. Call it where it is used; do not keep it."""
    return _cursor_store_provider()


# ── a named lock (#3973) ─────────────────────────────────
# Some ERPs rotate a refresh token on every use: two workers refreshing the same
# connection at once leave one of them holding a token the ERP has already
# retired. A connector takes a lock named for the connection around the refresh.
# Whether that lock spans processes is the host's business.


class Lock(Protocol):
    """A lock a connector may take around a critical section. Two calls."""

    def acquire(self, blocking: bool = True, timeout: float | None = None) -> bool:
        """Take the lock. ``False`` when it could not be taken (in time, when *blocking*)."""
        ...

    def release(self) -> bool: ...


class InProcessLock:
    """The default: one ``threading.Lock`` per key, shared by every taker in this process.

    It holds two threads of one process apart, which is all there is to hold apart
    with no host. *ttl* is the host's concern (a lock that outlives a dead worker);
    here a holder that dies takes the process, and the lock, with it.
    """

    _guard = threading.Lock()
    _locks: dict[str, threading.Lock] = {}

    def __init__(self, key: str, ttl: int = 300) -> None:
        self.key, self.ttl = key, ttl
        with InProcessLock._guard:
            self._lock = InProcessLock._locks.setdefault(key, threading.Lock())
        self._held = False

    def acquire(self, blocking: bool = True, timeout: float | None = None) -> bool:
        if not blocking:
            self._held = self._lock.acquire(blocking=False)
        elif timeout is None:
            self._held = self._lock.acquire()
        else:
            self._held = self._lock.acquire(timeout=max(timeout, 0))
        return self._held

    def release(self) -> bool:
        if not self._held:
            return False
        self._held = False
        self._lock.release()
        return True


#: ``factory(key, ttl)`` answers a lock for *key* that releases itself after *ttl*
#: seconds if its holder never does.
LockFactory = Callable[[str, int], Lock]

_lock_factory: LockFactory = InProcessLock


def install_lock_factory(factory: LockFactory) -> None:
    """Make *factory* the way every connector in this process gets a named lock."""
    global _lock_factory  # noqa: PLW0603 — the port IS this one module-level slot
    _lock_factory = factory


def reset_lock_factory() -> None:
    """Back to the in-process default. For a test that installed its own."""
    install_lock_factory(InProcessLock)


def lock(key: str, ttl: int = 300) -> Lock:
    """A lock named *key* from the host. Ask for it where it is taken; do not keep the factory."""
    return _lock_factory(key, ttl)


# ── configuration (#3973) ────────────────────────────────
# A few things a connector needs are operator configuration: a list of ids to
# watch for, a switch that keeps it off the network in a sandbox. The connector
# names the value and gives the answer it wants when nobody configured it; where
# configuration comes from is the host's business.

#: ``reader(name, default)`` answers the configured value for *name*, else *default*.
ConfigReader = Callable[[str, Any], Any]


def _unconfigured(name: str, default: Any) -> Any:
    """The default: no host, so nothing is configured and every value is its default."""
    return default


_config_reader: ConfigReader = _unconfigured


def install_config_reader(reader: ConfigReader) -> None:
    """Make *reader* the host's way of answering a connector's configuration values."""
    global _config_reader  # noqa: PLW0603 — the port IS this one module-level slot
    _config_reader = reader


def reset_config_reader() -> None:
    """Back to "nothing is configured". For a test that installed its own."""
    install_config_reader(_unconfigured)


def config(name: str, default: Any = None) -> Any:
    """The value the host has configured for *name*, else *default*. Read at call time.

    Give the cautious answer as *default*: it is what a connector gets with no
    host at all.
    """
    return _config_reader(name, default)


# ── where an outbound call really goes (#3973) ───────────
# A connector sometimes calls an address its customer configured: a status
# callback, an error callback. Whether that call may leave for that address is
# not the connector's to decide. A host that runs trial or demonstration
# connections beside real ones must keep a trial's call away from a real
# endpoint, and only the host knows which connection is which. So the connector
# asks: "this connection wants to call this address, for this purpose", and
# sends to whatever the host answers, or sends nothing.


@dataclass(frozen=True)
class OutboundRoute:
    """The host's answer for one outbound call.

    ``url`` is where to send, and it need not be the address asked about; ``None``
    means send nothing. ``with_credentials`` says whether the connection's own
    credentials for that address may travel with the call: a host that sends the
    call somewhere else answers ``False``, because the secret belongs to the
    address the customer configured and to nobody else.
    """

    url: str | None
    with_credentials: bool

    @property
    def send(self) -> bool:
        return bool(self.url)


#: ``router(connection_id, url, purpose, reference)`` answers the route for one
#: call. *purpose* names what the call is for (``"write_status"``), *reference* is
#: an identifier the host may log beside its decision (a document id, never
#: content).
OutboundRouter = Callable[[str, str, str, str], OutboundRoute]


def _route_as_asked(connection_id: str, url: str, purpose: str, reference: str) -> OutboundRoute:
    """The default: no host, so no connection is anything but the customer's own."""
    return OutboundRoute(url=url, with_credentials=True)


_outbound_router: OutboundRouter = _route_as_asked


def install_outbound_router(router: OutboundRouter) -> None:
    """Make *router* the host's way of deciding where a connector's outbound call goes."""
    global _outbound_router  # noqa: PLW0603 — the port IS this one module-level slot
    _outbound_router = router


def reset_outbound_router() -> None:
    """Back to "every call goes where it was asked to". For a test that installed its own."""
    install_outbound_router(_route_as_asked)


def outbound_route(connection_id: str, url: str, *, purpose: str, reference: str = "") -> OutboundRoute:
    """Where a call *connection_id* wants to make to *url* really goes. Asked on every call.

    This one port is a security control, so its caller treats a failure the
    cautious way: a router that raises means **send nothing**, never "send as
    asked". The caller wraps the call and does that.
    """
    return _outbound_router(connection_id, url, purpose, reference)


__all__ = [
    "Cache",
    "CacheProvider",
    "ConfigReader",
    "CursorMerge",
    "CursorStore",
    "CursorStoreProvider",
    "InProcessCache",
    "InProcessCursorStore",
    "InProcessLock",
    "Lock",
    "LockFactory",
    "OutboundRoute",
    "OutboundRouter",
    "VersionRecorder",
    "cache",
    "config",
    "cursor_store",
    "install_cache",
    "install_config_reader",
    "install_cursor_store",
    "install_lock_factory",
    "install_outbound_router",
    "install_version_recorder",
    "lock",
    "outbound_route",
    "reset_cache",
    "reset_config_reader",
    "reset_cursor_store",
    "reset_lock_factory",
    "reset_outbound_router",
    "reset_version_recorder",
    "version_recorder",
]
