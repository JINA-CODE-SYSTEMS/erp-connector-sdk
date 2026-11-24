"""A per-connection rate limiter for outbound ERP calls.

Each connector type has a ceiling in requests per minute, and a limiter is
keyed by connector type and connection, so two connections never share a
budget and two workers on one connection always do.

Two shapes, and which one runs is the host's choice
---------------------------------------------------
**With a counter store** the limiter is a sliding window: up to the ceiling
pass at once, and the next call waits for the oldest to leave the window. The
store is what makes the budget shared: every worker that claims against the
same store draws on the same window. A host installs one with
:func:`install_store_provider`; a limiter can also be handed one directly.

**With no store** the limiter is even spacing inside one process: one call
every ``60 / rpm`` seconds. This is what a single process on a customer's own
machine gets, and what any host gets while its store is unreachable. It is a
different shape on purpose: an in-memory window would let a burst of
``rpm`` calls through where the spacing lets none, so the default is not a
second window implementation.

The store is one atomic step
----------------------------
:class:`CounterStore` has two methods. ``claim`` must make "drop what left the
window, count, and add one" a single step as seen by any other claimer, or two
workers can both take the last slot. :class:`InMemoryWindowStore` does it under
a lock, for tests and for a host that runs in one process and wants the window
shape.

What a host tells the limiter
-----------------------------
* each connector type's ceiling, with :func:`declare_rpm` (the registry tells
  this module; this module never asks a registry);
* where the counters live, with :func:`install_store_provider`;
* a connection's own configured ceiling, with :func:`install_rpm_resolver`,
  read by :func:`resolve_rpm`.

Each has a do-nothing default, each is read at call time and never captured,
and installing the same thing twice changes nothing.

Usage::

    limiter = RateLimiter("acme", "connection-1", rpm=300)
    limiter.acquire()  # blocks until a slot is free
    session.get(url)
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any, Protocol

from erp_connector_sdk._compat import _UNSET, REMOVED_IN, refuse_removed_keyword, warn_deprecated

logger = logging.getLogger(__name__)

# ── Ceilings a host declares ─────────────────────────────

# Each connector declares its own ceiling on its manifest (``default_rpm``), and
# the host's registry calls :func:`declare_rpm` as each manifest registers.
#
# Told, never asked. Every driver that rate-limits imports this module, and an
# installer ships whatever a driver can import, so an import of the registry
# here would carry the registry and everything behind it onto the customer's
# machine.
_DECLARED_RPM: dict[str, int] = {}


def declare_rpm(connector_type: str, rpm: int | None) -> None:
    """Record the ceiling *connector_type*'s manifest declares. Called by the host's registry.

    A falsy *rpm* forgets the code, so re-registering a connector without a ceiling
    cannot leave a stale one behind.
    """
    if rpm:
        _DECLARED_RPM[connector_type] = rpm
    else:
        _DECLARED_RPM.pop(connector_type, None)


def forget_rpm(connector_type: str) -> None:
    """Drop *connector_type*'s declared ceiling (its manifest was unregistered)."""
    _DECLARED_RPM.pop(connector_type, None)


def _declared_rpm(connector_type: str) -> int | None:
    """The ``default_rpm`` connector *connector_type*'s manifest declares, or ``None``."""
    return _DECLARED_RPM.get(connector_type)


#: Fallback if the connector's manifest declares no ``default_rpm``.
FALLBACK_RATE_LIMIT = 100

#: Window size in seconds (1 minute).
WINDOW_SECONDS = 60

#: Key prefix for a limiter's window in the store.
_KEY_PREFIX = "rl"

#: Maximum retries before giving up (safety valve).
_MAX_RETRIES = 10

#: Adaptive backoff — how much to reduce RPM on 429/503.
_BACKOFF_FACTOR = 0.5

#: How long (seconds) the reduced rate stays in effect.
_BACKOFF_DURATION = 120


# ── The counter store ────────────────────────────────────


class CounterStore(Protocol):
    """Where a sliding window's counters live. One atomic step, and a way to clear."""

    def claim(self, key: str, now: float, window: float, limit: int) -> float:
        """Try to take one slot in *key*'s window.

        Returns ``0.0`` when the slot is taken, else the seconds to wait before
        trying again. Dropping the entries older than ``now - window``, counting
        what is left and adding this one must be a single step as any other
        claimer sees it. May raise when the store is unreachable: the limiter
        then spaces its calls in-process instead.
        """
        ...

    def clear(self, key: str) -> None:
        """Forget *key*'s window."""
        ...


class InMemoryWindowStore:
    """A sliding window held in this process, one lock around every claim.

    For tests, and for a host that runs in one process and wants the window
    shape. It is NOT what a limiter uses when no store is installed: that is
    even spacing (see the module docstring).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._windows: dict[str, deque[float]] = {}

    def claim(self, key: str, now: float, window: float, limit: int) -> float:
        with self._lock:
            taken = self._windows.setdefault(key, deque())
            while taken and taken[0] <= now - window:
                taken.popleft()
            if len(taken) < limit:
                taken.append(now)
                return 0.0
            return max((taken[0] + window) - now + 0.01, 0.05)

    def clear(self, key: str) -> None:
        with self._lock:
            self._windows.pop(key, None)

    def count(self, key: str) -> int:
        """How many claims *key*'s window holds right now (expired ones included until the next claim)."""
        with self._lock:
            return len(self._windows.get(key, ()))


#: ``provider()`` answers the host's store, or ``None`` when it has none right now
#: (its cache is down, or the process is not the host at all).
StoreProvider = Callable[[], "CounterStore | None"]


def _no_store() -> CounterStore | None:
    """The default: no host, so no shared window. The limiter spaces its calls evenly."""
    return None


_store_provider: StoreProvider = _no_store


def install_store_provider(provider: StoreProvider) -> None:
    """Make *provider* the way every limiter in this process finds its counter store.

    The provider is asked on every ``acquire()``, so a host whose store comes and
    goes is followed. Installing the same provider again changes nothing.
    """
    global _store_provider  # noqa: PLW0603 — the port IS this one module-level slot
    _store_provider = provider


def reset_store_provider() -> None:
    """Back to no store. For a test that installed its own."""
    install_store_provider(_no_store)


def store_provider() -> StoreProvider:
    """The provider installed right now. Call it; do not keep it."""
    return _store_provider


# ── A connection's own configured ceiling ────────────────

#: ``resolver(connection_id, default)`` answers the ceiling the host has configured
#: for that one connection, or *default* when it has configured none.
RpmResolver = Callable[[str, int], int]


def _default_rpm(connection_id: str, default: int) -> int:
    """The default: no host, so no per-connection setting."""
    return default


_rpm_resolver: RpmResolver = _default_rpm


def install_rpm_resolver(resolver: RpmResolver) -> None:
    """Make *resolver* the host's way of answering one connection's configured ceiling."""
    global _rpm_resolver  # noqa: PLW0603 — the port IS this one module-level slot
    _rpm_resolver = resolver


def reset_rpm_resolver() -> None:
    """Back to "the default always". For a test that installed its own."""
    install_rpm_resolver(_default_rpm)


def resolve_rpm(connection_id: str | None, default: int) -> int:
    """The ceiling for one connection: the host's configured value, else *default*.

    Never raises into a connector: a host whose database is down answers
    *default*, and the connector's call goes ahead at the declared ceiling.
    """
    if not connection_id:
        return default
    try:
        return _rpm_resolver(connection_id, default)
    except Exception:  # noqa: BLE001 — a port never raises into a connector
        logger.warning("resolve_rpm failed for connection %s — using default %d", connection_id, default, exc_info=True)
        return default


# ── The limiter ──────────────────────────────────────────


class RateLimiter:
    """
    Rate limiter for outbound ERP API calls: a shared sliding window when the
    host has a counter store, even spacing in this process when it has none.

    Parameters
    ----------
    connector_type : str
        The connector's code.
    connection_id : str | None
        The host's id for the connection — limits are per connection; ``None``
        shares the one budget named ``"default"``. Before
        0.4.0 this keyword was ``tenant_connector_id``; that spelling stopped being
        accepted in 0.8.0 (``TypeError``).
    rpm : int | None
        Requests per minute.  Defaults to the ``default_rpm`` the connector's manifest
        declares, else ``FALLBACK_RATE_LIMIT``.
    store : CounterStore | None
        Claim against this store, whatever the host installed. ``None`` (the
        default) asks the installed provider on every ``acquire()``.
    clock, sleep :
        Replace the wall clock and the wait, so a test can drive time by hand.
        Left out, the limiter reads ``time.time`` / ``time.monotonic`` and calls
        ``time.sleep`` at the moment of use.
    """

    def __init__(
        self,
        connector_type: str,
        connection_id: str | None = None,
        *,
        rpm: int | None = None,
        store: CounterStore | None = None,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], None] | None = None,
        tenant_connector_id: Any = _UNSET,
    ) -> None:
        refuse_removed_keyword("connection_id", "tenant_connector_id", tenant_connector_id)
        connection_id = connection_id or "default"
        self.connector_type = connector_type
        self.connection_id = connection_id
        self.rpm = rpm or _declared_rpm(connector_type) or FALLBACK_RATE_LIMIT
        self._key = f"{_KEY_PREFIX}:{connector_type}:{connection_id}"
        self._store = store
        self._clock = clock
        self._sleeper = sleep

        # In-process fallback state
        self._fallback_interval = 60.0 / self.rpm
        self._last_request_ts: float = 0.0

        # Adaptive backoff state
        self._base_rpm = self.rpm
        self._backoff_until: float = 0.0

    @property
    def tenant_connector_id(self) -> str:
        """``connection_id`` under its name before 0.4.0. Deprecated: read ``connection_id``; this goes in 0.9.0."""
        warn_deprecated(
            f"RateLimiter.tenant_connector_id is deprecated and goes in {REMOVED_IN}; read RateLimiter.connection_id instead",
            stacklevel=2,
        )
        return self.connection_id

    # ── time, read at the moment of use ───────────────────

    def _now(self) -> float:
        return self._clock() if self._clock is not None else time.time()

    def _monotonic(self) -> float:
        return self._clock() if self._clock is not None else time.monotonic()

    def _sleep(self, seconds: float) -> None:
        if self._sleeper is not None:
            self._sleeper(seconds)
        else:
            time.sleep(seconds)

    def _current_store(self) -> CounterStore | None:
        if self._store is not None:
            return self._store
        try:
            return _store_provider()
        except Exception as exc:  # noqa: BLE001 — a host's provider must not stop an ERP call
            logger.warning("Rate-limiter store provider failed: %s — falling back", exc)
            return None

    # ── public API ────────────────────────────────────────

    def acquire(self) -> None:
        """Block until a rate-limit slot is available, then claim it."""
        # Restore base RPM once backoff window has elapsed
        now = self._now()
        if self._backoff_until and now >= self._backoff_until:
            self.rpm = self._base_rpm
            self._fallback_interval = 60.0 / self.rpm
            self._backoff_until = 0.0
            logger.info("Rate limiter %s backoff expired — restored to %d rpm.", self._key, self.rpm)
        store = self._current_store()
        if store is None:
            self._fallback_throttle()
            return

        for _attempt in range(_MAX_RETRIES):
            sleep_time = self._try_acquire(store)
            if sleep_time == 0.0:
                return  # slot acquired
            self._sleep(sleep_time)

        # Safety valve — don't block forever
        logger.warning(
            "Rate limiter exhausted retries for %s — proceeding anyway",
            self._key,
        )

    def reset(self) -> None:
        """Clear the rate-limit window (e.g. for testing)."""
        store = self._current_store()
        if store is not None:
            store.clear(self._key)
        self._last_request_ts = 0.0

    @property
    def key(self) -> str:
        """The store key used for this limiter's window."""
        return self._key

    # ── internals ─────────────────────────────────────────

    def _try_acquire(self, store: CounterStore) -> float:
        """Attempt to acquire a slot.  Returns 0.0 on success, or seconds to sleep."""
        try:
            return store.claim(self._key, self._now(), WINDOW_SECONDS, self.rpm)
        except Exception as exc:  # noqa: BLE001 — an unreachable store never blocks the pipeline
            logger.warning("Rate-limiter store error: %s — falling back", exc)
            self._fallback_throttle()
            return 0.0

    def _fallback_throttle(self) -> None:
        """In-process even spacing when there is no store, or it cannot be reached."""
        elapsed = self._monotonic() - self._last_request_ts
        if elapsed < self._fallback_interval:
            self._sleep(self._fallback_interval - elapsed)
        self._last_request_ts = self._monotonic()

    # ── adaptive backoff ──────────────────────────────────

    def notify_rate_limited(self) -> None:
        """Signal that the ERP returned 429 or 503.

        Temporarily reduces ``rpm`` by ``_BACKOFF_FACTOR`` for
        ``_BACKOFF_DURATION`` seconds, then auto-restores the
        base rate on the next ``acquire()`` call.
        """
        reduced = max(1, int(self._base_rpm * _BACKOFF_FACTOR))
        self.rpm = reduced
        self._fallback_interval = 60.0 / self.rpm
        self._backoff_until = self._now() + _BACKOFF_DURATION
        logger.warning(
            "Rate limiter %s backing off: %d → %d rpm for %ds.",
            self._key,
            self._base_rpm,
            reduced,
            _BACKOFF_DURATION,
        )


__all__ = [
    "FALLBACK_RATE_LIMIT",
    "WINDOW_SECONDS",
    "CounterStore",
    "InMemoryWindowStore",
    "RateLimiter",
    "RpmResolver",
    "StoreProvider",
    "declare_rpm",
    "forget_rpm",
    "install_rpm_resolver",
    "install_store_provider",
    "reset_rpm_resolver",
    "reset_store_provider",
    "resolve_rpm",
    "store_provider",
]
