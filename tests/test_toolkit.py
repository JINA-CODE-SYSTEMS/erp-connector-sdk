"""The connector toolkit: the helpers a connector leans on to reach its ERP.

The TLS-pinned HTTP helpers, the generic OAuth2 handler, the rate limiter with
its counter store as an interface, the GraphQL transport, the credential-blob
parser and the older client interface.

The one policy these helpers exist for is held here: nothing below TLS 1.2,
certificates verified, hostnames checked.
"""

from __future__ import annotations

import ssl
from collections.abc import Iterator

import pytest


def test_secure_session_keeps_its_tls_floor():
    from erp_connector_sdk.toolkit.http import _TLS12Adapter, secure_session, secure_urllib_context

    session = secure_session()
    adapter = session.get_adapter("https://erp.example.test/api")
    assert isinstance(adapter, _TLS12Adapter), "HTTPS is no longer mounted on the TLS-pinning adapter"
    pool_context = adapter.poolmanager.connection_pool_kw["ssl_context"]
    assert pool_context.minimum_version == ssl.TLSVersion.TLSv1_2
    assert pool_context.verify_mode == ssl.CERT_REQUIRED

    context = secure_urllib_context()
    assert context.minimum_version == ssl.TLSVersion.TLSv1_2
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


def test_the_oauth2_handler_reads_secure_session_from_the_toolkit():
    """The handler must take its session from the TLS-pinned helper, by the name a test can patch.

    ``connectors/base/tests/test_oauth2.py`` patches
    ``erp_connector_sdk.toolkit.oauth2.secure_session``. If the handler read the
    helper some other way, those patches would silently stop reaching it and the
    tests would make real calls or pass for the wrong reason.
    """
    from erp_connector_sdk.toolkit import http, oauth2

    assert oauth2.secure_session is http.secure_session


# ── The rate limiter (part 2) ─────────────────────────────


class _Clock:
    """Time driven by hand. ``sleep`` moves it forward and records the wait; nothing really sleeps."""

    def __init__(self, start: float = 1_000.0) -> None:
        self.now = start
        self.waits: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds


@pytest.fixture
def no_host() -> Iterator[None]:
    """The limiter as a process with no host sees it: no store, no resolver. Restores what was installed."""
    from erp_connector_sdk.toolkit import rate_limiter

    provider, resolver = rate_limiter._store_provider, rate_limiter._rpm_resolver
    rate_limiter.reset_store_provider()
    rate_limiter.reset_rpm_resolver()
    try:
        yield
    finally:
        rate_limiter.install_store_provider(provider)
        rate_limiter.install_rpm_resolver(resolver)


def test_rate_limiter_holds_its_ceiling_with_the_default_store():
    """The window shape, on the SDK's own store: N calls pass at once, call N+1 waits for the oldest to leave.

    "The default store" is ``InMemoryWindowStore``, the one the SDK ships. It is
    handed to the limiter here, because a limiter with NO store keeps even spacing
    (the next case): the rate limiter's module docstring says why they are different shapes.
    """
    from erp_connector_sdk.toolkit.rate_limiter import WINDOW_SECONDS, InMemoryWindowStore, RateLimiter

    clock, store = _Clock(), InMemoryWindowStore()
    limiter = RateLimiter("acme", "c-1", rpm=5, store=store, clock=clock, sleep=clock.sleep)

    for _ in range(5):
        limiter.acquire()
    assert clock.waits == [], "the first N calls pass at once"
    assert store.count(limiter.key) == 5

    started = clock.now
    limiter.acquire()
    assert len(clock.waits) == 1, "call N+1 waits once, for the oldest claim to leave the window"
    assert clock.now - started == pytest.approx(WINDOW_SECONDS + 0.01)
    assert store.count(limiter.key) == 1, "the five claims left the window together; the sixth took a slot"

    # A full window that never drains does not block forever: the safety valve lets the call go.
    stuck = RateLimiter("acme", "c-stuck", rpm=1, store=store, clock=lambda: 5.0, sleep=clock.sleep)
    stuck.acquire()
    stuck.acquire()
    assert store.count(stuck.key) == 1, "the valve let the call through without a second claim"

    limiter.reset()
    assert store.count(limiter.key) == 0


def test_no_store_installed_keeps_even_spacing(no_host):
    """No store is not a second window: one call every 60/rpm seconds, never a burst."""
    from erp_connector_sdk.toolkit.rate_limiter import RateLimiter, store_provider

    assert store_provider()() is None
    clock = _Clock()
    limiter = RateLimiter("acme", "c-1", rpm=6, clock=clock, sleep=clock.sleep)  # one call every 10 seconds

    for _ in range(4):
        limiter.acquire()
    assert clock.waits == pytest.approx([10.0, 10.0, 10.0]), "every call after the first waits its interval"

    # A caller that was idle for longer than the interval does not wait at all.
    clock.now += 25.0
    limiter.acquire()
    assert len(clock.waits) == 3


def test_two_limiters_on_one_store_share_a_budget():
    """Two workers on one connection: across both, no more than the ceiling passes in one window."""
    from erp_connector_sdk.toolkit.rate_limiter import InMemoryWindowStore, RateLimiter

    clock, store = _Clock(), InMemoryWindowStore()
    waits_a: list[float] = []
    waits_b: list[float] = []

    def stop(waits: list[float]):
        def refuse(seconds: float) -> None:
            waits.append(seconds)
            raise _WouldWait

        return refuse

    a = RateLimiter("acme", "c-1", rpm=4, store=store, clock=clock, sleep=stop(waits_a))
    b = RateLimiter("acme", "c-1", rpm=4, store=store, clock=clock, sleep=stop(waits_b))
    other = RateLimiter("acme", "c-2", rpm=4, store=store, clock=clock, sleep=stop([]))

    # Driven alternately, one clock: a, b, a, b take the four slots between them.
    passed = 0
    for limiter in (a, b, a, b):
        limiter.acquire()
        passed += 1
        clock.now += 1.0
    assert passed == 4 and store.count(a.key) == 4

    # The fifth call is refused whichever worker makes it.
    for limiter, waits in ((a, waits_a), (b, waits_b)):
        with pytest.raises(_WouldWait):
            limiter.acquire()
        assert len(waits) == 1 and waits[0] > 0
    assert store.count(a.key) == 4, "a refused claim takes no slot"

    # Another connection has its own budget on the same store.
    other.acquire()
    assert store.count(other.key) == 1

    # When the oldest claim leaves the window, exactly one more passes.
    clock.now = 1_000.0 + 60.0 + 0.5
    b.acquire()
    with pytest.raises(_WouldWait):
        a.acquire()


class _WouldWait(Exception):
    """Raised by a test's ``sleep`` so a refused claim is seen without waiting."""


def test_a_store_that_fails_never_blocks_the_call(no_host):
    """An unreachable store, or a provider that raises, falls back to even spacing; the ERP call goes ahead."""
    from erp_connector_sdk.toolkit import rate_limiter
    from erp_connector_sdk.toolkit.rate_limiter import RateLimiter

    class _Down:
        def claim(self, key: str, now: float, window: float, limit: int) -> float:
            raise ConnectionError("store is down")

        def clear(self, key: str) -> None:
            raise ConnectionError("store is down")

    clock = _Clock()
    limiter = RateLimiter("acme", "c-1", rpm=6, store=_Down(), clock=clock, sleep=clock.sleep)
    limiter.acquire()
    limiter.acquire()
    assert clock.waits == pytest.approx([10.0]), "spaced in-process, as with no store"

    def broken_provider():
        raise RuntimeError("the host's provider is broken")

    rate_limiter.install_store_provider(broken_provider)
    asked = RateLimiter("acme", "c-2", rpm=6, clock=clock, sleep=clock.sleep)
    asked.acquire()
    asked.acquire()
    assert len(clock.waits) == 2


def test_the_limiter_asks_the_host_at_call_time(no_host):
    """A store or a resolver installed after a limiter was built is the one it uses; installing twice is once."""
    from erp_connector_sdk.toolkit import rate_limiter
    from erp_connector_sdk.toolkit.rate_limiter import InMemoryWindowStore, RateLimiter, resolve_rpm

    clock = _Clock()
    limiter = RateLimiter("acme", "c-1", rpm=3, clock=clock, sleep=clock.sleep)
    store = InMemoryWindowStore()
    provider = lambda: store  # noqa: E731
    rate_limiter.install_store_provider(provider)
    rate_limiter.install_store_provider(provider)
    for _ in range(3):
        limiter.acquire()
    assert clock.waits == [] and store.count(limiter.key) == 3, "the window shape, from the store installed later"

    # A connection's own ceiling: the default with no host, the host's answer once installed,
    # the default again when the host's lookup raises. Never an exception into the connector.
    assert resolve_rpm("c-1", 200) == 200
    rate_limiter.install_rpm_resolver(lambda connection_id, default: 42 if connection_id == "c-1" else default)
    assert resolve_rpm("c-1", 200) == 42 and resolve_rpm("c-2", 200) == 200
    assert resolve_rpm(None, 200) == 200 and resolve_rpm("", 200) == 200

    def raises(connection_id: str, default: int) -> int:
        raise RuntimeError("database is down")

    rate_limiter.install_rpm_resolver(raises)
    assert resolve_rpm("c-1", 200) == 200


def test_the_toolkit_loads_without_django():
    """Part 2's modules import in a process with no settings and pull in no web framework."""
    import json
    import os
    import subprocess
    import sys
    from pathlib import Path

    probe = (
        "import json, sys\n"
        "import erp_connector_sdk.toolkit.rate_limiter as rl\n"
        "import erp_connector_sdk.toolkit.graphql, erp_connector_sdk.toolkit.credentials, erp_connector_sdk.toolkit.client\n"
        "limiter = rl.RateLimiter('acme', rpm=600, sleep=lambda s: None)\n"
        "limiter.acquire(); limiter.acquire()\n"
        "bad = [m for m in sys.modules if m.split('.')[0] in "
        "('django', 'rest_framework', 'celery', 'connectors', 'core', 'infra', 'handoff')]\n"
        "print(json.dumps({'bad': sorted(bad), 'store': rl.store_provider()() is None}))\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "DJANGO_SETTINGS_MODULE"}
    out = subprocess.run(  # noqa: S603 — our own interpreter, our own script
        [sys.executable, "-c", probe],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode == 0, out.stderr
    result = json.loads(out.stdout.strip().splitlines()[-1])
    assert result == {"bad": [], "store": True}


def test_country_code_reads_names_aliases_and_codes():
    """A country as an ERP holds it, read as alpha-2. The mapping engine's transform is the same function."""
    from erp_connector_sdk.toolkit.countries import COUNTRY_ALIASES, country_code

    reads = {
        "United Arab Emirates": "AE",
        "  united arab emirates ": "AE",
        "UAE": "AE",
        "uk": "GB",
        "Deutschland": "DE",
        "Türkiye": "TR",
        "ARE": "AE",
        "276": "DE",
        276: "DE",
        "ae": "AE",
        "NL": "NL",
        "Netherlands": "NL",
        "Germany": "DE",  # never the first two letters: that is Georgia
    }
    for value, code in reads.items():
        assert country_code(value) == code, value
    for nothing in (None, "", "   ", "Atlantis", "ZZ9"):
        assert country_code(nothing) is None, nothing
    assert all(country_code(alias) == code for alias, code in COUNTRY_ALIASES.items())


# ── a token endpoint's refusal never carries its body (0.10.1) ──


class _Refusal:
    def __init__(self, status_code: int, body: object, text: str = "") -> None:
        self.status_code, self._body, self.text = status_code, body, text

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def _oauth(monkeypatch, answer):
    from erp_connector_sdk.toolkit import oauth2

    class Session:
        def post(self, *args, **kwargs):
            if isinstance(answer, Exception):
                raise answer
            return answer

    monkeypatch.setattr(oauth2, "secure_session", lambda: Session())
    config = oauth2.OAuth2ProviderConfig(
        provider="madeup", token_url="https://erp.example.test/token", grant_type="client_credentials"
    )
    return oauth2, oauth2.GenericOAuth2Auth(config)


SECRET = "made-up-client-secret-0001"


def test_a_refused_token_request_names_the_status_and_the_oauth_code_only(monkeypatch, caplog):
    echo = f"client_secret {SECRET} is not valid for this client"
    body = {"error": "invalid_client", "error_description": echo}
    oauth2, auth = _oauth(monkeypatch, _Refusal(401, body, text=str(body)))
    with caplog.at_level("ERROR"), pytest.raises(oauth2.OAuth2Error) as refused:
        auth.authenticate({"client_id": "made-up-id", "client_secret": SECRET})
    assert str(refused.value) == "madeup: token endpoint returned HTTP 401 (invalid_client)"
    assert SECRET not in caplog.text and "not valid" not in caplog.text
    assert "401" in caplog.text and "invalid_client" in caplog.text


@pytest.mark.parametrize(
    "body",
    [
        ValueError("not JSON"),
        ["invalid_client"],
        {"error": {"code": SECRET}},
        {"error": f"bad secret {SECRET}"},
        {"error": "x" * 65},
        {"message": SECRET},
    ],
)
def test_a_refusal_that_is_not_a_plain_oauth_code_names_the_status_alone(monkeypatch, caplog, body):
    oauth2, auth = _oauth(monkeypatch, _Refusal(400, body, text=f"<html>{SECRET}</html>"))
    with caplog.at_level("ERROR"), pytest.raises(oauth2.OAuth2Error) as refused:
        auth.authenticate({"client_id": "made-up-id", "client_secret": SECRET})
    assert str(refused.value) == "madeup: token endpoint returned HTTP 400"
    assert SECRET not in caplog.text


def test_a_token_request_that_got_no_answer_names_the_exceptions_type_only(monkeypatch, caplog):
    import requests

    failure = requests.ConnectionError(f"could not post client_secret={SECRET}")
    oauth2, auth = _oauth(monkeypatch, failure)
    with caplog.at_level("ERROR"), pytest.raises(oauth2.OAuth2Error) as refused:
        auth.authenticate({"client_id": "made-up-id", "client_secret": SECRET})
    assert str(refused.value) == "madeup: token request failed (ConnectionError)"
    assert refused.value.__cause__ is failure, "still chained: a host tells an outage from a refusal by it"
    assert SECRET not in caplog.text
