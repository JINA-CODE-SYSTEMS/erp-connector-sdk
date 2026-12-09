"""Ports: what a connector hands to whatever is hosting it.

A connector knows nothing about the product it runs inside. Some of what it
learns is still worth keeping (the version its ERP reports, for one), and where
that is kept is the host's business: a row in a database on a platform, nothing
at all on the edge agent or in a test.

A port is a module-level callable with a do-nothing default. The host installs
its own from wherever it starts up; a connector calls the port and never knows
which it got.

Which ports a host installs is its own choice: each default works with no host,
so a script or a test installs none, and a web application with several
workers installs the shared ones (the cache, the cursor store, the lock, where
refreshed credentials are kept). Four are optional and platform-specific, needed
only by a host that does what their docstrings name:
:func:`install_agent_advertiser`, :func:`install_self_delivery_judge`,
:func:`install_declaration_reader` and :func:`install_tax_rate_source`. The
README's table *What a host installs* has one line on each port.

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

import logging
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from erp_connector_sdk.connection import StoredConnection

logger = logging.getLogger(__name__)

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


# ── a cache ──────────────────────────────────────────────
# A connector keeps short-lived things between calls: a session token until it
# expires, a pushed payload until it is fetched. Where they are kept is the
# host's business. On a platform with several worker processes it must be a
# store they share, or a token one worker fetched is fetched again by the next.


class Cache(Protocol):
    """What a connector may ask of the host's cache. Five calls, nothing more."""

    def get(self, key: str, default: Any = None) -> Any: ...

    def set(self, key: str, value: Any, timeout: float | None = None) -> None:
        """Keep *value* for *timeout* seconds; ``None`` keeps it until deleted."""
        ...

    def delete(self, key: str) -> None: ...

    def add(self, key: str, value: Any, timeout: float | None = None) -> bool:
        """Keep *value* under *key* only if nothing is held there; answer whether it was kept.

        One step as any other caller sees it: of two callers adding the same key,
        exactly one is answered ``True``. That is what makes it a lock a connector
        can take without a lock service (a poll of one ERP company at a time), and
        a way to do something once per key (a change seen by both a poll and a
        webhook).
        """
        ...

    def incr(self, key: str, delta: int = 1) -> int:
        """Add *delta* to the number kept under *key* and answer the new value, as one step.

        Raises ``ValueError`` when *key* is not held (never set, or expired): the
        caller then sets its starting value with the timeout it wants. A counter
        that several workers share (a daily call budget) must not lose an
        increment, so a host backs this with an atomic operation of its store.
        """
        ...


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

    def add(self, key: str, value: Any, timeout: float | None = None) -> bool:
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and (entry[1] is None or self._clock() < entry[1]):
                return False
            self._entries[key] = (value, None if timeout is None else self._clock() + timeout)
            return True

    def incr(self, key: str, delta: int = 1) -> int:
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry[1] is not None and self._clock() >= entry[1]:
                del self._entries[key]
                entry = None
            if entry is None:
                raise ValueError(f"Key {key!r} not found")
            value = entry[0] + delta
            self._entries[key] = (value, entry[1])  # the timeout it was set with still applies
            return value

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


# ── sync cursors ─────────────────────────────────────────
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


# ── a named lock ─────────────────────────────────────────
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


# ── configuration ────────────────────────────────────────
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


# ── where an outbound call really goes ───────────────────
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


# ── refreshed credentials ────────────────────────────────
# An ERP hands out a new access token (and sometimes a new refresh token) while
# a connector is working. The connector holds the fresh pair in memory; unless
# something keeps it, the next process starts from the stale one. Where a
# connection's credentials are kept, and how they are protected there, is the
# host's business: the connector hands the whole fresh set over and carries on.

#: ``keeper(connection_id, credentials)`` stores *credentials* as that connection's
#: credentials, replacing what was stored, and answers whether it kept them.
CredentialKeeper = Callable[[str, dict[str, Any]], bool]


def _keep_nowhere(connection_id: str, credentials: dict[str, Any]) -> bool:
    """The default: no host, so nowhere to keep them. The connector's own copy still works."""
    return False


_credential_keeper: CredentialKeeper = _keep_nowhere


def install_credential_keeper(keeper: CredentialKeeper) -> None:
    """Make *keeper* the host's way of keeping a connection's refreshed credentials."""
    global _credential_keeper  # noqa: PLW0603 — the port IS this one module-level slot
    _credential_keeper = keeper


def reset_credential_keeper() -> None:
    """Back to "kept nowhere". For a test that installed its own."""
    install_credential_keeper(_keep_nowhere)


def keep_credentials(connection_id: str, credentials: dict[str, Any]) -> bool:
    """Hand a connection's refreshed credentials to the host. Asked at call time.

    Answers ``True`` when the host kept them. The caller wraps the call: a host
    whose store is down must not fail the ERP call that refreshed the token, since
    the token in memory is still good for this process.
    """
    return _credential_keeper(connection_id, credentials)


# ── one stored credential ────────────────────────────────
# Some of what a connector keeps beside its tokens is a single value it mints or
# is handed once: the secret it put into a webhook callback address, the
# verifier an ERP sent back in a handshake. Setting one value must not disturb
# the others, and the connector's own copy of the set may be stale (a token can
# have been refreshed since it was read). So the connector does not read, change
# and write the set itself: it hands the host one name and one value, and the
# host does the read and the write as one step.

#: ``setter(connection_id, name, value)`` sets one stored credential of that connection,
#: keeps every other one, and answers the whole set as it now stands. ``None``: nothing
#: was stored (no host, or a connection the host does not know).
CredentialSetter = Callable[[str, str, Any], dict[str, Any] | None]


def _set_nowhere(connection_id: str, name: str, value: Any) -> dict[str, Any] | None:
    """The default: no host, so nowhere to store it. The caller keeps its own copy."""
    return None


_credential_setter: CredentialSetter = _set_nowhere


def install_credential_setter(setter: CredentialSetter) -> None:
    """Make *setter* the host's way of setting one stored credential of a connection."""
    global _credential_setter  # noqa: PLW0603 — the port IS this one module-level slot
    _credential_setter = setter


def reset_credential_setter() -> None:
    """Back to "stored nowhere". For a test that installed its own."""
    install_credential_setter(_set_nowhere)


def keep_credential(connection_id: str, name: str, value: Any) -> dict[str, Any] | None:
    """Set one stored credential of a connection and keep the rest. Asked at call time.

    Answers the connection's whole set as the host now holds it, which may be
    newer than the caller's copy, or ``None`` when nothing was stored.
    """
    return _credential_setter(connection_id, name, value)


# ── metrics ──────────────────────────────────────────────
# A connector reports what happens to it: a rate limit hit, a token refreshed, a
# write-back that failed. What a metric is (a log line, a counter in a metrics
# service) and what pages someone is the host's business. The connector names
# the event, says whether it is a breach worth alerting on, and gives the fields.

#: ``emitter(name, breach, fields)`` records one occurrence of the metric *name*.
MetricEmitter = Callable[[str, bool, dict[str, Any]], None]

_metric_logger = logging.getLogger("erp_connector_sdk.metrics")


def _log_metric(name: str, breach: bool, fields: dict[str, Any]) -> None:
    """The default: one ``metric.<name> k=v`` log line, WARNING on a breach and INFO otherwise."""
    rendered = " ".join(f"{k}={v}" for k, v in fields.items())
    message = f"metric.{name} {rendered}".rstrip()
    if breach:
        _metric_logger.warning(message)
    else:
        _metric_logger.info(message)


_metric_emitter: MetricEmitter = _log_metric


def install_metric_emitter(emitter: MetricEmitter) -> None:
    """Make *emitter* the host's way of recording a connector's metrics."""
    global _metric_emitter  # noqa: PLW0603 — the port IS this one module-level slot
    _metric_emitter = emitter


def reset_metric_emitter() -> None:
    """Back to the log line. For a test that installed its own."""
    install_metric_emitter(_log_metric)


def metric(name: str, *, breach: bool = False, **fields: Any) -> None:
    """Record one occurrence of the metric *name*. Asked at call time.

    Observability is never load-bearing: the caller wraps the call where a failure
    to record must not fail the work being measured.
    """
    _metric_emitter(name, breach, fields)


# ── a change the connector detected ──────────────────────
# A poll finds a document that changed in the ERP. What follows from that (a
# reprocess run, a notification, nothing) is the host's business, and the same
# change may also reach the host another way (a webhook), so the host is the one
# place that can collapse the two. The connector reports the change and moves on.

#: ``taker(source, fields)`` is told one change. *source* is the connector's code;
#: *fields* are what the connector knows about the change (identifiers and a
#: timestamp, never document content).
ChangeTaker = Callable[[str, dict[str, Any]], None]


def _take_nothing(source: str, fields: dict[str, Any]) -> None:
    """The default: no host, so nobody to tell."""


_change_taker: ChangeTaker = _take_nothing


def install_change_taker(taker: ChangeTaker) -> None:
    """Make *taker* the host's way of hearing about a change a connector detected."""
    global _change_taker  # noqa: PLW0603 — the port IS this one module-level slot
    _change_taker = taker


def reset_change_taker() -> None:
    """Back to "nobody to tell". For a test that installed its own."""
    install_change_taker(_take_nothing)


def change_detected(source: str, **fields: Any) -> None:
    """Tell the host a document changed in the ERP. Asked at call time.

    The caller wraps the call: a host that cannot take the change must not fail the
    poll that found it, since the document itself is still returned by that poll.
    """
    _change_taker(source, fields)


# ── a write-back the connector attempted ─────────────────
# A connector writes something back to the ERP on a document's behalf: a status,
# an error note. Whoever hosts it may keep a trail of what was done to whose
# document, and how that trail is kept (a chained audit log, a table, nothing) is
# the host's business. The connector says what it tried and how it went.

#: ``auditor(connection_id, document_id, detail, actor)`` is told one attempt.
WritebackAuditor = Callable[[str, str, str, str], None]

_audit_logger = logging.getLogger("erp_connector_sdk.audit")


def _log_writeback(connection_id: str, document_id: str, detail: str, actor: str) -> None:
    """The default: no host, so the attempt is a log line and nothing more."""
    _audit_logger.info("writeback connection=%s document=%s actor=%s %s", connection_id, document_id, actor, detail)


_writeback_auditor: WritebackAuditor = _log_writeback


def install_writeback_auditor(auditor: WritebackAuditor) -> None:
    """Make *auditor* the host's way of recording a write-back a connector attempted."""
    global _writeback_auditor  # noqa: PLW0603 — the port IS this one module-level slot
    _writeback_auditor = auditor


def reset_writeback_auditor() -> None:
    """Back to "a log line". For a test that installed its own."""
    install_writeback_auditor(_log_writeback)


def writeback_attempted(connection_id: str | None, document_id: str, detail: str, *, actor: str = "") -> None:
    """Tell the host a write-back to the ERP was attempted. Asked at call time.

    *detail* says what was written and how it went; it carries identifiers and
    outcomes, never document content. The caller wraps the call: a host that
    cannot record the attempt must not fail the write-back, which has already
    happened.
    """
    _writeback_auditor(connection_id or "", document_id, detail, actor)


# ── a document the host already holds ────────────────────
# Not every connector reaches an ERP. For some the document was handed to the
# host earlier (a file someone uploaded) and the host kept it; the connector is
# asked for it later like any other and reads it back. Where the host keeps such
# a document, and what else it knows that is needed to read it, is the host's
# business.


@dataclass(frozen=True)
class HeldDocument:
    """One document the host kept for a connection, as it was handed over."""

    #: The document itself, exactly as it was stored.
    payload: Mapping[str, Any]
    #: What else the host knows that the connector needs to read it: for an uploaded
    #: file that names no seller, the seller the host has on record under ``"seller"``.
    context: Mapping[str, Any] = field(default_factory=dict)


#: ``holder(connection_id, document_id, pointer)`` answers the document, or ``None``
#: when the host holds none. *pointer* names one stored copy exactly, when the caller
#: was given one; *connection_id* may be empty when only the pointer is known.
DocumentHolder = Callable[[str, str, str], HeldDocument | None]


def _hold_nothing(connection_id: str, document_id: str, pointer: str) -> HeldDocument | None:
    """The default: no host, so nothing was kept."""
    return None


_document_holder: DocumentHolder = _hold_nothing


def install_document_holder(holder: DocumentHolder) -> None:
    """Make *holder* the host's way of handing back a document it kept."""
    global _document_holder  # noqa: PLW0603 — the port IS this one module-level slot
    _document_holder = holder


def reset_document_holder() -> None:
    """Back to "nothing was kept". For a test that installed its own."""
    install_document_holder(_hold_nothing)


def held_document(connection_id: str | None, document_id: str, *, pointer: str = "") -> HeldDocument | None:
    """The document the host kept under *document_id*, or ``None``. Asked at call time.

    A *pointer* names one stored copy and wins over the document id: the same
    document may have been handed over twice, and the caller may mean the older.
    """
    return _document_holder(connection_id or "", document_id, pointer or "")


# ── a document the ERP delivers itself ───────────────────
# Some ERPs can send or receive documents on a delivery network on their own.
# When the ERP already does, a host that delivers the same document delivers it
# twice. Whether that is the case turns on rules about the network (who is
# registered where, and from when it is mandatory) that are the host's to know.
# The connector reports what its ERP says, in the ERP's own values, and the host
# judges.


@dataclass(frozen=True)
class SelfDelivery:
    """The host's verdict on whether the ERP already delivers this itself."""

    #: The ERP delivers it: the connector must not call the document dispatchable.
    blocked: bool = False
    #: Why, in a sentence an operator can read.
    reason: str = ""
    #: Something the host needed to check could not be reached, and the verdict
    #: rests on the rest. For a health check to show; it does not block by itself.
    unavailable: bool = False

    @property
    def may_dispatch(self) -> bool:
        return not self.blocked


#: ``judge(source, facts)`` answers for the connector *source*, from the raw values
#: in *facts*.
SelfDeliveryJudge = Callable[[str, Mapping[str, Any]], SelfDelivery]


def _nobody_else_delivers(source: str, facts: Mapping[str, Any]) -> SelfDelivery:
    """The default: no host, so no network to deliver twice on. Nothing is blocked."""
    return SelfDelivery()


_self_delivery_judge: SelfDeliveryJudge = _nobody_else_delivers


def install_self_delivery_judge(judge: SelfDeliveryJudge) -> None:
    """Make *judge* the host's way of saying whether an ERP already delivers a document itself.

    Optional and platform-specific: only a host that itself delivers documents on a
    network the ERP can also deliver on needs it. Any other host leaves the default,
    which blocks nothing. A candidate for removal in a later major version.
    """
    global _self_delivery_judge  # noqa: PLW0603 — the port IS this one module-level slot
    _self_delivery_judge = judge


def reset_self_delivery_judge() -> None:
    """Back to "nothing is blocked". For a test that installed its own."""
    install_self_delivery_judge(_nobody_else_delivers)


def self_delivery(source: str, facts: Mapping[str, Any]) -> SelfDelivery:
    """Ask the host whether the ERP already delivers this itself. Asked at call time.

    *source* is the connector's code. *facts* are what the ERP says, as the ERP
    says it: its own field names and values, nothing interpreted. Which keys a
    connector hands over is between it and the host's judge for that connector.
    """
    return _self_delivery_judge(source, facts)


# ── a command for an edge agent ──────────────────────────
# One connector reaches its ERP through an agent on the customer's own machine.
# It does not talk to the agent: the host does, through whatever queue and
# channel it keeps for its agents. The connector names the agent, the command
# and the payload, and waits for the answer.

#: ``commander(agent_id, command, payload, timeout)`` sends one command and answers the
#: agent's result. It raises ``AgentOfflineError`` when the agent is not there to take it,
#: and ``AgentDispatchError`` when the command failed or was not answered in time. From
#: protocol 1.1 it raises the subclass that says how a command ended where it can:
#: ``AgentCommandFailed(code, message)`` with the agent's error code,
#: ``AgentCommandSkipped`` for a skipped poll, ``AgentCommandUnsupported`` for an unknown
#: command (``erp_connector_sdk.remote.result_or_raise`` does this from a ``CommandResult``).
#: A plain ``AgentDispatchError`` whose text carries the code is still understood.
AgentCommander = Callable[[str, str, dict[str, Any], float], dict[str, Any]]


def _no_agents(agent_id: str, command: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    """The default: no host, so no agent can be reached. Refused, never silently dropped."""
    from erp_connector_sdk.agent_protocol import AgentOfflineError

    raise AgentOfflineError(f"Agent {agent_id} cannot be reached: nothing here dispatches commands to agents")


_agent_commander: AgentCommander = _no_agents


def install_agent_commander(commander: AgentCommander) -> None:
    """Make *commander* the host's way of sending a command to an edge agent.

    :class:`erp_connector_sdk.remote.HttpsCommander` is one: it posts each command
    to a gateway or to an agent in local mode.
    """
    global _agent_commander  # noqa: PLW0603 — the port IS this one module-level slot
    _agent_commander = commander


def reset_agent_commander() -> None:
    """Back to "no agent can be reached". For a test that installed its own."""
    install_agent_commander(_no_agents)


def agent_command(agent_id: str, command: str, payload: dict[str, Any], *, timeout: float = 30.0) -> dict[str, Any]:
    """Send *command* to the agent *agent_id* and wait for its answer. Asked at call time.

    *command* is one of ``erp_connector_sdk.agent_protocol.CommandType``. The
    errors are that module's: the caller decides what an offline agent or a
    failed command means for the call it was making.
    """
    return _agent_commander(agent_id, str(command), payload, timeout)


#: ``advertiser(agent_id, connector)`` answers the capabilities that agent advertised for
#: the connector it runs, empty when the host knows no such agent.
AgentAdvertiser = Callable[[str, str], list[str]]


def _advertises_nothing(agent_id: str, connector: str) -> list[str]:
    """The default: no host, so no agent's advertisement is on record."""
    return []


_agent_advertiser: AgentAdvertiser = _advertises_nothing


def install_agent_advertiser(advertiser: AgentAdvertiser) -> None:
    """Make *advertiser* the host's record of what each edge agent advertised.

    Optional and platform-specific: it serves agents older than protocol 1.1, which
    advertise their connectors to one gateway. From 1.1 the remote adapter asks the
    far side itself (``describe_connector``). A candidate for removal in a later major
    version.
    """
    global _agent_advertiser  # noqa: PLW0603 — the port IS this one module-level slot
    _agent_advertiser = advertiser


def reset_agent_advertiser() -> None:
    """Back to "nothing on record". For a test that installed its own."""
    install_agent_advertiser(_advertises_nothing)


def agent_capabilities(agent_id: str, connector: str) -> list[str]:
    """The capabilities the agent *agent_id* advertised for *connector*. Asked at call time."""
    return list(_agent_advertiser(agent_id, connector))


# ── a list the host keeps ────────────────────────────────
# Some connectors do not call their ERP; the ERP's own client calls in and asks
# for work. The connector queues requests and the host's endpoint hands them
# out, so the queue must be somewhere both can reach, and it must have a hard
# cap: an ERP client that is switched off must not let requests pile up without
# bound. Checking the length and pushing are therefore ONE step, or two
# producers both see room and both push. A cache's get-then-set cannot do that,
# so this is a port of its own.


class ListStore(Protocol):
    """Named first-in-first-out lists of strings, with an atomic capped push."""

    def push_capped(self, key: str, value: str, max_len: int) -> int:
        """Push *value* unless the list already holds *max_len*; one step as any other pusher sees it.

        Answers the new length, or ``-1`` when the list was at the cap and nothing was pushed.
        """
        ...

    def pop(self, key: str) -> str | None:
        """Remove and answer the oldest value, or ``None`` when the list is empty."""
        ...

    def length(self, key: str) -> int: ...

    def items(self, key: str) -> list[str]:
        """Every value, newest first, without removing any. For diagnostics."""
        ...

    def delete(self, key: str) -> None: ...


class InProcessListStore:
    """The default: lists held in this process, one lock around every call."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._lists: dict[str, list[str]] = {}

    def push_capped(self, key: str, value: str, max_len: int) -> int:
        with self._lock:
            held = self._lists.setdefault(key, [])
            if len(held) >= max_len:
                if not held:
                    del self._lists[key]
                return -1
            held.insert(0, value)
            return len(held)

    def pop(self, key: str) -> str | None:
        with self._lock:
            held = self._lists.get(key)
            if not held:
                return None
            value = held.pop()
            if not held:
                del self._lists[key]
            return value

    def length(self, key: str) -> int:
        with self._lock:
            return len(self._lists.get(key, ()))

    def items(self, key: str) -> list[str]:
        with self._lock:
            return list(self._lists.get(key, ()))

    def delete(self, key: str) -> None:
        with self._lock:
            self._lists.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._lists.clear()


ListStoreProvider = Callable[[], ListStore]

_IN_PROCESS_LISTS = InProcessListStore()


def _in_process_lists() -> ListStore:
    return _IN_PROCESS_LISTS


_list_store_provider: ListStoreProvider = _in_process_lists


def install_list_store(provider: ListStoreProvider) -> None:
    """Make *provider* the way every connector in this process finds the host's list store."""
    global _list_store_provider  # noqa: PLW0603 — the port IS this one module-level slot
    _list_store_provider = provider


def reset_list_store() -> None:
    """Back to the in-process default, emptied. For a test that installed its own."""
    _IN_PROCESS_LISTS.clear()
    install_list_store(_in_process_lists)


def lists() -> ListStore:
    """The host's list store right now. Call it where it is used; do not keep it."""
    return _list_store_provider()


# ── the party a connection issues for ────────────────────
# Some ERPs do not carry, on the invoice, everything about the business that
# issued it: its tax registration, its country, its address. The host that
# onboarded that business knows. A connector asks the host what it knows and
# fills the gaps; it never loads the host's records itself, and never guesses.
#
# The values are the host's, as stored: a connector trims and cases them as its
# own output needs. An instance that keeps several companies' books is the
# host's to resolve too: the connector says which company the document belongs
# to and is told that company's own identity, or that no company matched.


@dataclass(frozen=True)
class PartyDefaults:
    """What the host knows about the party one connection issues documents for."""

    #: The business's name, tax registration and country, as the host stores them.
    name: str = ""
    tax_id: str = ""
    country: str = ""
    #: A special zone the business is registered in, when the host records one.
    zone: str = ""
    #: The kind of legal registration the business holds, when the host records one.
    registration_id_type: str = ""
    #: The account payments to the business go to, when the host records one.
    payment_id: str = ""
    #: The tax category the business's documents carry when a line states none.
    default_tax_category: str = ""
    #: The business's address: ``street``, ``city``, ``postal_code``, ``state``, ``country_code``.
    address: Mapping[str, str] = field(default_factory=dict)
    #: On an instance with several companies, the owning company's own values, which
    #: win over the ones above. Empty when the instance has one company, or the
    #: owning company needs no override.
    company: Mapping[str, str] = field(default_factory=dict)
    #: The bank account the business is paid into, when the host records one:
    #: ``account_id``, ``account_name``, ``financial_institution_id``.
    payee: Mapping[str, str] = field(default_factory=dict)
    #: ``False`` when a company was asked about, the instance has several, and none
    #: matched. The connector must then fill nothing in: a wrong identity is worse
    #: than a missing one.
    company_matched: bool = True


#: ``resolver(connection_id, company_id, per_company)`` answers what the host knows, or
#: ``None`` when it does not know the connection.
PartyResolver = Callable[[str, "str | None", bool], "PartyDefaults | None"]


def _party_unknown(connection_id: str, company_id: str | None, per_company: bool) -> PartyDefaults | None:
    """The default: no host, so nothing is known beyond what the ERP itself says."""
    return None


_party_resolver: PartyResolver = _party_unknown


def install_party_resolver(resolver: PartyResolver) -> None:
    """Make *resolver* the host's way of answering what it knows about a connection's party."""
    global _party_resolver  # noqa: PLW0603 — the port IS this one module-level slot
    _party_resolver = resolver


def reset_party_resolver() -> None:
    """Back to "nothing is known". For a test that installed its own."""
    install_party_resolver(_party_unknown)


def party_defaults(
    connection_id: str, *, company_id: str | None = None, per_company: bool = False
) -> PartyDefaults | None:
    """What the host knows about the party *connection_id* issues for. Asked at call time.

    Pass ``per_company=True`` (and the document's *company_id*, which may be
    ``None`` when the ERP did not say) for an ERP instance that can hold several
    companies. The caller wraps the call: a host that cannot answer leaves the
    connector with what the ERP said, never with a guess.
    """
    return _party_resolver(connection_id, company_id, per_company)


# ── the stored connection, by its id ─────────────────────
# A connector is often constructed with nothing but the host's id for the
# connection it serves. To refresh a token it needs the stored connection
# itself (``erp_connector_sdk.connection.StoredConnection``): the credentials
# as they are stored now, and a way to save the rotated ones. It asks the host.


class ConnectionNotFound(LookupError):
    """The host has no connection under the id a connector was constructed with."""


#: ``finder(connection_id)`` answers the stored connection, or ``None`` when there is none.
ConnectionFinder = Callable[[str], "StoredConnection | None"]


def _no_connections(connection_id: str) -> StoredConnection | None:
    """The default: no host, so no stored connections. A connector works from the credentials it was given."""
    return None


_connection_finder: ConnectionFinder = _no_connections


def install_connection_finder(finder: ConnectionFinder) -> None:
    """Make *finder* the host's way of handing a connector its stored connection."""
    global _connection_finder  # noqa: PLW0603 — the port IS this one module-level slot
    _connection_finder = finder


def reset_connection_finder() -> None:
    """Back to "no stored connections". For a test that installed its own."""
    install_connection_finder(_no_connections)


def stored_connection(connection_id: str) -> StoredConnection:
    """The stored connection for *connection_id*. Asked at call time.

    Raises :class:`ConnectionNotFound` when the host has none under that id: a
    connector constructed for a connection that has since gone must fail loudly,
    not carry on with credentials nobody can rotate.
    """
    found = _connection_finder(connection_id)
    if found is None:
        raise ConnectionNotFound(f"no stored connection {connection_id!r}")
    return found


# ── one stored setting of a connection ───────────────────
# Besides credentials, a host stores a few settings per connection that only its
# connector understands: the id of a custom field the connector writes a status
# into, say. The connector names the setting and the host answers what is
# stored. ``host.config`` is different: that is the host's own configuration,
# one value for every connection.

#: ``reader(connection_id, name, default)`` answers the stored value, else *default*.
ConnectionSettingReader = Callable[[str, str, Any], Any]


def _no_setting(connection_id: str, name: str, default: Any) -> Any:
    """The default: no host, so nothing is stored and every setting is its default."""
    return default


_connection_setting_reader: ConnectionSettingReader = _no_setting


def install_connection_setting_reader(reader: ConnectionSettingReader) -> None:
    """Make *reader* the host's way of answering one stored setting of a connection."""
    global _connection_setting_reader  # noqa: PLW0603 — the port IS this one module-level slot
    _connection_setting_reader = reader


def reset_connection_setting_reader() -> None:
    """Back to "nothing is stored". For a test that installed its own."""
    install_connection_setting_reader(_no_setting)


def connection_setting(connection_id: str, name: str, default: Any = None) -> Any:
    """The value the host stores for *name* on *connection_id*, else *default*. Asked at call time.

    *default* is also the answer when the host does not know the connection or
    has no such setting, so give the cautious one.
    """
    return _connection_setting_reader(connection_id, name, default)


# ── what a memo declares, and what rate a tax category carries ───────────
# Two things a connector's own output depends on and it does not know.
#
# An ERP with no field for a tax fact leaves its users to write the fact in a
# memo. Which words count as a declaration, and when a sentence that contains
# them is a denial, is the host's convention. The connector knows where its
# ERP's memos are and asks what one declares.
#
# An ERP that states no tax per line leaves the connector to work it out from
# the line's tax category. The percentage a category carries is a fact about
# the seller's country, which a connector does not hold.

#: ``reader(what, text)`` answers ``True`` when *text* declares *what*, else ``None``.
DeclarationReader = Callable[[str, str], "bool | None"]


def _nobody_reads_memos(what: str, text: str) -> bool | None:
    """The default: no host, so no memo declares anything."""
    return None


_declaration_reader: DeclarationReader = _nobody_reads_memos


def install_declaration_reader(reader: DeclarationReader) -> None:
    """Make *reader* the host's way of saying what a memo declares.

    Optional and platform-specific: only a host that turns invoices into tax
    documents reads tax declarations out of memos. Any other host leaves the
    default, under which no memo declares anything.
    """
    global _declaration_reader  # noqa: PLW0603 — the port IS this one module-level slot
    _declaration_reader = reader


def reset_declaration_reader() -> None:
    """Back to "no memo declares anything". For a test that installed its own."""
    install_declaration_reader(_nobody_reads_memos)


def declared(what: str, text: str | None) -> bool | None:
    """Whether free *text* declares *what* (``"reverse_charge"``), as the host reads it. Asked at call time.

    ``True`` on a declaration. ``None`` when the text says nothing the host
    recognises, when the host does not know *what*, or when there is no host.
    Silence is not a denial, so a careful host never answers ``False`` from
    the absence of words.
    """
    return _declaration_reader(what, text or "")


#: ``source(country, category)`` answers the percentage, else ``None`` when the host has none on record.
TaxRateSource = Callable[["str | None", "str | None"], "Decimal | None"]


def _no_rate_on_record(country: str | None, category: str | None) -> Decimal | None:
    """The default: no host, so no category has a rate. The caller flags it and guesses nothing."""
    return None


_tax_rate_source: TaxRateSource = _no_rate_on_record


def install_tax_rate_source(source: TaxRateSource) -> None:
    """Make *source* the host's way of saying what rate a tax category carries in a country.

    Optional and platform-specific: only a host that needs a line's tax worked out
    where the ERP states none installs it. Without it the amount is left empty and
    flagged, never guessed.
    """
    global _tax_rate_source  # noqa: PLW0603 — the port IS this one module-level slot
    _tax_rate_source = source


def reset_tax_rate_source() -> None:
    """Back to "no rate on record". For a test that installed its own."""
    install_tax_rate_source(_no_rate_on_record)


def tax_rate(country: str | None, category: str | None) -> Decimal | None:
    """The rate, in percent, tax *category* carries for a seller in *country*. Asked at call time.

    ``None`` when the host has no rate on record for it, or there is no host:
    the caller leaves the amount empty and flags it, never borrows a rate.
    """
    return _tax_rate_source(country, category)


# ── extra fields a host keeps for a record (0.13.0) ──────
# Some things an ERP cannot hold (a field Xero has no place for, a note a Tally ledger
# cannot carry, a file Tally does not store): a host may keep them itself, keyed by the
# record's id in the ERP. Every reader hands them back on the typed record, under
# ``extensions["host"]`` (``records.HOST_EXTENSIONS_KEY``), beside the ERP's own keys and
# never over them. Storage and screens are the host's; the SDK only asks.

#: ``extras(connection_id, kind, source_ref, revision)`` answers the host's values for that
#: record, or ``None``/an empty mapping for none. *revision* is the record's as read now, so a
#: host can tell values it filled in before the ERP's record changed.
RecordExtras = Callable[[str, str, str, str], Mapping[str, Any] | None]


def _no_extras(connection_id: str, kind: str, source_ref: str, revision: str) -> Mapping[str, Any] | None:
    """The default: no host keeps anything, so records are as the ERP holds them."""
    return None


_record_extras: RecordExtras = _no_extras


def install_record_extras(extras: RecordExtras) -> None:
    """Make *extras* the host's way of answering the fields it keeps for a record."""
    global _record_extras  # noqa: PLW0603 — the port IS this one module-level slot
    _record_extras = extras


def reset_record_extras() -> None:
    """Back to "the host keeps nothing". For a test that installed its own."""
    install_record_extras(_no_extras)


def record_extras(connection_id: str, kind: str, source_ref: str, revision: str = "") -> dict[str, Any]:
    """The host's values for one record, asked at call time; ``{}`` when none.

    A host whose store fails answers nothing here, logged: a record read from the ERP is
    never lost to the host's own trouble.
    """
    try:
        found = _record_extras(str(connection_id), kind, source_ref, revision or "")
    except Exception:
        logger.exception("record_extras: the host's port failed for %s %s; read without them", kind, source_ref)
        return {}
    return dict(found) if found else {}


__all__ = [
    "RecordExtras",
    "install_record_extras",
    "record_extras",
    "reset_record_extras",
    "AgentAdvertiser",
    "AgentCommander",
    "Cache",
    "CacheProvider",
    "ChangeTaker",
    "ConfigReader",
    "ConnectionFinder",
    "ConnectionNotFound",
    "ConnectionSettingReader",
    "CredentialKeeper",
    "CredentialSetter",
    "CursorMerge",
    "CursorStore",
    "CursorStoreProvider",
    "DeclarationReader",
    "DocumentHolder",
    "HeldDocument",
    "InProcessCache",
    "InProcessCursorStore",
    "InProcessListStore",
    "InProcessLock",
    "ListStore",
    "ListStoreProvider",
    "Lock",
    "LockFactory",
    "MetricEmitter",
    "OutboundRoute",
    "OutboundRouter",
    "PartyDefaults",
    "PartyResolver",
    "SelfDelivery",
    "SelfDeliveryJudge",
    "TaxRateSource",
    "VersionRecorder",
    "WritebackAuditor",
    "agent_capabilities",
    "agent_command",
    "cache",
    "change_detected",
    "config",
    "connection_setting",
    "cursor_store",
    "declared",
    "held_document",
    "install_agent_advertiser",
    "install_agent_commander",
    "install_cache",
    "install_change_taker",
    "install_config_reader",
    "install_connection_finder",
    "install_connection_setting_reader",
    "install_credential_keeper",
    "install_credential_setter",
    "install_cursor_store",
    "install_declaration_reader",
    "install_document_holder",
    "install_list_store",
    "install_lock_factory",
    "install_metric_emitter",
    "install_outbound_router",
    "install_party_resolver",
    "install_self_delivery_judge",
    "install_tax_rate_source",
    "install_version_recorder",
    "install_writeback_auditor",
    "keep_credential",
    "keep_credentials",
    "lists",
    "lock",
    "metric",
    "outbound_route",
    "party_defaults",
    "reset_agent_advertiser",
    "reset_agent_commander",
    "reset_cache",
    "reset_change_taker",
    "reset_config_reader",
    "reset_connection_finder",
    "reset_connection_setting_reader",
    "reset_credential_keeper",
    "reset_credential_setter",
    "reset_cursor_store",
    "reset_declaration_reader",
    "reset_document_holder",
    "reset_list_store",
    "reset_lock_factory",
    "reset_metric_emitter",
    "reset_outbound_router",
    "reset_party_resolver",
    "reset_self_delivery_judge",
    "reset_tax_rate_source",
    "reset_version_recorder",
    "reset_writeback_auditor",
    "self_delivery",
    "stored_connection",
    "tax_rate",
    "version_recorder",
    "writeback_attempted",
]
