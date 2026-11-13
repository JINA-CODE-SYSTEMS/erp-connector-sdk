"""#3973 — two more ports: the host's cache, and where a connection's sync cursors are kept.

A connector asks ``erp_connector_sdk.host`` and never learns where either is. With
no host each has an in-process default, which is the whole requirement for one
process on a customer's own machine. These cases hold the defaults and the port
rules: read at call time, installing twice changes nothing.
"""

from __future__ import annotations

import logging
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
    credential_keeper = host._credential_keeper
    credential_setter = host._credential_setter
    writeback_auditor = host._writeback_auditor
    document_holder = host._document_holder
    self_delivery_judge = host._self_delivery_judge
    agent_commander, agent_advertiser = host._agent_commander, host._agent_advertiser
    metric_emitter = host._metric_emitter
    change_taker = host._change_taker
    list_provider = host._list_store_provider
    party_resolver = host._party_resolver
    connection_finder = host._connection_finder
    setting_reader = host._connection_setting_reader
    declaration_reader, tax_rate_source = host._declaration_reader, host._tax_rate_source
    host.reset_cache()
    host.reset_cursor_store()
    host.reset_lock_factory()
    host.reset_config_reader()
    host.reset_outbound_router()
    host.reset_credential_keeper()
    host.reset_credential_setter()
    host.reset_writeback_auditor()
    host.reset_document_holder()
    host.reset_self_delivery_judge()
    host.reset_agent_commander()
    host.reset_agent_advertiser()
    host.reset_metric_emitter()
    host.reset_change_taker()
    host.reset_list_store()
    host.reset_party_resolver()
    host.reset_connection_finder()
    host.reset_connection_setting_reader()
    host.reset_declaration_reader()
    host.reset_tax_rate_source()
    try:
        yield
    finally:
        host.install_cache(cache_provider)
        host.install_cursor_store(cursor_provider)
        host.install_lock_factory(lock_factory)
        host.install_config_reader(config_reader)
        host.install_outbound_router(outbound_router)
        host.install_credential_keeper(credential_keeper)
        host.install_credential_setter(credential_setter)
        host.install_writeback_auditor(writeback_auditor)
        host.install_document_holder(document_holder)
        host.install_self_delivery_judge(self_delivery_judge)
        host.install_agent_commander(agent_commander)
        host.install_agent_advertiser(agent_advertiser)
        host.install_metric_emitter(metric_emitter)
        host.install_change_taker(change_taker)
        host.install_list_store(list_provider)
        host.install_party_resolver(party_resolver)
        host.install_connection_finder(connection_finder)
        host.install_connection_setting_reader(setting_reader)
        host.install_declaration_reader(declaration_reader)
        host.install_tax_rate_source(tax_rate_source)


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


# ── a counter in the cache (#3974) ────────────────────────


def test_the_default_cache_counts_and_refuses_a_key_it_does_not_hold():
    """``incr`` behaves as a shared cache's does: it adds to a held key, and a missing one is the caller's to start."""
    now = [0.0]
    cache = InProcessCache(clock=lambda: now[0])

    with pytest.raises(ValueError):
        cache.incr("calls:today")  # never set: the caller sets its starting value and timeout
    cache.set("calls:today", 1, timeout=60)
    assert cache.incr("calls:today") == 2
    assert cache.incr("calls:today", 5) == 7
    assert cache.get("calls:today") == 7

    # Counting does not extend the life the key was set with.
    now[0] += 59.0
    assert cache.incr("calls:today") == 8
    now[0] += 1.5
    with pytest.raises(ValueError):
        cache.incr("calls:today")  # expired: gone, not restarted at one
    assert cache.get("calls:today") is None

    # Two threads counting on one key lose nothing.
    import threading

    cache.set("shared", 0)
    workers = [threading.Thread(target=lambda: [cache.incr("shared") for _ in range(500)]) for _ in range(8)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    assert cache.get("shared") == 4000


# ── refreshed credentials (#3974) ─────────────────────────


def test_refreshed_credentials_are_kept_nowhere_until_a_host_keeps_them(no_host):
    """With no host the connector is told nothing kept them; a host installed later is the one asked."""
    fresh = {"access_token": "new", "refresh_token": "rotated"}
    assert host.keep_credentials("conn-1", fresh) is False

    kept: list[tuple[str, dict]] = []

    def keeper(connection_id: str, credentials: dict) -> bool:
        kept.append((connection_id, dict(credentials)))
        return True

    # Installed after this module (and any connector) was imported, and twice.
    host.install_credential_keeper(keeper)
    host.install_credential_keeper(keeper)
    assert host.keep_credentials("conn-1", fresh) is True
    assert kept == [("conn-1", fresh)], "asked once, with the whole fresh set"

    host.reset_credential_keeper()
    assert host.keep_credentials("conn-1", fresh) is False


# ── metrics (#3974) ───────────────────────────────────────


def test_a_metric_is_a_log_line_until_a_host_records_it(no_host, caplog):
    """With no host a metric is one ``metric.<name> k=v`` line, WARNING on a breach; a host installed later gets it."""
    with caplog.at_level("INFO", logger="erp_connector_sdk.metrics"):
        host.metric("acme_token_refresh", org="o1", success=True)
        host.metric("acme_rate_limited", breach=True, org="o1", retry_after=2.5)
        host.metric("acme_bare")
    lines = [(r.levelname, r.getMessage()) for r in caplog.records if r.name == "erp_connector_sdk.metrics"]
    assert lines == [
        ("INFO", "metric.acme_token_refresh org=o1 success=True"),
        ("WARNING", "metric.acme_rate_limited org=o1 retry_after=2.5"),
        ("INFO", "metric.acme_bare"),
    ]

    seen: list[tuple[str, bool, dict]] = []
    recorder = lambda name, breach, fields: seen.append((name, breach, dict(fields)))  # noqa: E731
    # Installed after this module (and any connector) was imported, and twice.
    host.install_metric_emitter(recorder)
    host.install_metric_emitter(recorder)
    host.metric("acme_writeback", breach=True, kind="status")
    assert seen == [("acme_writeback", True, {"kind": "status"})], (
        "asked once, with the name, the breach flag and the fields"
    )


# ── add, and a detected change (#3974) ────────────────────


def test_the_default_cache_adds_only_when_absent():
    """``add`` is set-if-absent as one step: of two adders of a key, exactly one is told it was kept."""
    now = [0.0]
    cache = InProcessCache(clock=lambda: now[0])

    assert cache.add("poll-lock:realm-1", "first", timeout=600) is True
    assert cache.add("poll-lock:realm-1", "second", timeout=600) is False
    assert cache.get("poll-lock:realm-1") == "first", "the loser changes nothing"
    assert cache.add("poll-lock:realm-2", "other") is True, "another key is another lock"

    # Released, or expired, it can be taken again.
    cache.delete("poll-lock:realm-1")
    assert cache.add("poll-lock:realm-1", "third", timeout=600) is True
    now[0] += 600.5
    assert cache.add("poll-lock:realm-1", "fourth", timeout=600) is True
    assert cache.get("poll-lock:realm-1") == "fourth"

    # Many threads adding one key: one winner.
    import threading

    won: list[int] = []
    workers = [threading.Thread(target=lambda i=i: won.append(i) if cache.add("once", i) else None) for i in range(32)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    assert len(won) == 1 and cache.get("once") == won[0]


def test_a_detected_change_goes_nowhere_until_a_host_takes_it(no_host):
    host.change_detected("acme", entity_type="Invoice", entity_id="17")  # nobody to tell; not an error

    taken: list[tuple[str, dict]] = []
    taker = lambda source, fields: taken.append((source, dict(fields)))  # noqa: E731
    # Installed after this module (and any connector) was imported, and twice.
    host.install_change_taker(taker)
    host.install_change_taker(taker)
    host.change_detected("acme", entity_type="Invoice", entity_id="17", operation="Update")
    assert taken == [("acme", {"entity_type": "Invoice", "entity_id": "17", "operation": "Update"})]


# ── a list the host keeps (#3974) ─────────────────────────


def test_the_default_list_store_is_a_capped_first_in_first_out_list():
    from erp_connector_sdk.host import InProcessListStore

    store = InProcessListStore()
    assert store.length("q") == 0 and store.pop("q") is None and store.items("q") == []

    assert store.push_capped("q", "first", 3) == 1
    assert store.push_capped("q", "second", 3) == 2
    assert store.push_capped("q", "third", 3) == 3
    assert store.push_capped("q", "fourth", 3) == -1, "at the cap the push is refused"
    assert store.length("q") == 3 and store.items("q") == ["third", "second", "first"], "listed newest first"

    assert store.pop("q") == "first", "popped oldest first"
    assert store.push_capped("q", "fourth", 3) == 3, "a pop makes room"
    assert [store.pop("q"), store.pop("q"), store.pop("q"), store.pop("q")] == ["second", "third", "fourth", None]

    # Another key is another list, and deleting one leaves the other.
    store.push_capped("a", "x", 5)
    store.push_capped("b", "y", 5)
    store.delete("a")
    store.delete("never-held")  # not an error
    assert store.length("a") == 0 and store.items("b") == ["y"]
    # A refused push against a cap of zero leaves no empty list behind.
    assert store.push_capped("z", "v", 0) == -1 and store.length("z") == 0


def test_concurrent_pushes_never_exceed_the_cap():
    """#710 as the port's rule: the cap-check and the push are one step, so the cap is a hard bound."""
    import threading

    from erp_connector_sdk.host import InProcessListStore

    store = InProcessListStore()
    results: list[int] = []
    start = threading.Barrier(32)

    def produce(i: int) -> None:
        start.wait()
        results.append(store.push_capped("q", f"item-{i}", 1))

    workers = [threading.Thread(target=produce, args=(i,)) for i in range(32)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    assert sorted(results) == [-1] * 31 + [1], "exactly one push was kept"
    assert store.length("q") == 1

    # And with room for five, five are kept, whoever they are.
    results.clear()
    store.delete("q")
    start = threading.Barrier(32)
    workers = [
        threading.Thread(
            target=lambda i=i: (start.wait(), results.append(store.push_capped("q", str(i), 5))), daemon=True
        )
        for i in range(32)
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    assert store.length("q") == 5 and sorted(r for r in results if r != -1) == [1, 2, 3, 4, 5]


def test_the_list_port_is_asked_at_call_time(no_host):
    from erp_connector_sdk.host import InProcessListStore

    assert isinstance(host.lists(), InProcessListStore)
    host.lists().push_capped("q", "in-process", 5)

    mine = InProcessListStore()
    # Installed after this module (and any connector) was imported, and twice.
    host.install_list_store(lambda: mine)
    host.install_list_store(lambda: mine)
    assert host.lists() is mine and host.lists().length("q") == 0, "the host's store, not the default"
    host.lists().push_capped("q", "hosted", 5)
    assert mine.items("q") == ["hosted"]

    host.reset_list_store()
    assert host.lists().length("q") == 0, "the default comes back emptied"


# ── the party a connection issues for (#3975) ─────────────


def test_party_defaults_are_unknown_until_a_host_answers(no_host):
    """With no host nothing is known beyond what the ERP says; a host installed later is the one asked."""
    assert host.party_defaults("conn-1") is None
    assert host.party_defaults("conn-1", company_id="2", per_company=True) is None

    asked: list[tuple[str, str | None, bool]] = []

    def resolver(connection_id: str, company_id: str | None, per_company: bool) -> host.PartyDefaults:
        asked.append((connection_id, company_id, per_company))
        return host.PartyDefaults(name="Acme", tax_id=" 123 ", country="ae", company_matched=company_id != "999")

    # Installed after this module (and any connector) was imported, and twice.
    host.install_party_resolver(resolver)
    host.install_party_resolver(resolver)
    party = host.party_defaults("conn-1", company_id="2", per_company=True)
    assert asked == [("conn-1", "2", True)]
    assert party is not None and (party.name, party.tax_id, party.country) == ("Acme", " 123 ", "ae")
    assert party.company_matched and dict(party.address) == {} and dict(party.company) == {}
    # The values are the host's as stored: the port trims and cases nothing.
    unmatched = host.party_defaults("conn-1", company_id="999", per_company=True)
    assert unmatched is not None and unmatched.company_matched is False

    # A party is a value: it cannot be changed after the host answered.
    with pytest.raises(AttributeError):
        party.tax_id = "other"


# ── the stored connection, by its id (#3975) ──────────────


def test_a_stored_connection_is_not_found_until_a_host_hands_one_over(no_host):
    """With no host there are no stored connections; one the host does not know is refused loudly."""
    with pytest.raises(host.ConnectionNotFound):
        host.stored_connection("conn-1")
    assert issubclass(host.ConnectionNotFound, LookupError)

    class _Connection:
        pk = id = "conn-1"
        auth_credentials = "{}"
        erp_tenant_id = "company-9"
        credential_rotated_at = None

        def save(self, *args: object, **kwargs: object) -> None: ...

        def refresh_from_db(self, *args: object, **kwargs: object) -> None: ...

    held = _Connection()
    asked: list[str] = []

    def finder(connection_id: str):
        asked.append(connection_id)
        return held if connection_id == "conn-1" else None

    # Installed after this module (and any connector) was imported, and twice.
    host.install_connection_finder(finder)
    host.install_connection_finder(finder)
    assert host.stored_connection("conn-1") is held
    with pytest.raises(host.ConnectionNotFound, match="conn-2"):
        host.stored_connection("conn-2")
    assert asked == ["conn-1", "conn-2"], "asked at each call, never kept"


# ── one stored setting of a connection (#3975) ────────────


def test_a_connection_setting_is_its_default_until_a_host_answers(no_host):
    assert host.connection_setting("conn-1", "status_field_id") is None
    assert host.connection_setting("conn-1", "status_field_id", "") == ""
    assert host.connection_setting("conn-1", "mode", "sandbox") == "sandbox", "the cautious answer is the default"

    stored = {("conn-1", "status_field_id"): "2000000001234", ("conn-1", "empty"): ""}
    asked: list[tuple[str, str]] = []

    def reader(connection_id: str, name: str, default: object) -> object:
        asked.append((connection_id, name))
        return stored.get((connection_id, name), default)

    # Installed after this module (and any connector) was imported, and twice.
    host.install_connection_setting_reader(reader)
    host.install_connection_setting_reader(reader)
    assert host.connection_setting("conn-1", "status_field_id", "") == "2000000001234"
    assert host.connection_setting("conn-1", "empty", "fallback") == "", "a stored empty value is the answer"
    assert host.connection_setting("conn-2", "status_field_id", "fallback") == "fallback"
    assert asked == [("conn-1", "status_field_id"), ("conn-1", "empty"), ("conn-2", "status_field_id")]


# ── a write-back the connector attempted (#3975) ──────────


def test_a_writeback_attempt_is_logged_until_a_host_listens(no_host, caplog):
    with caplog.at_level(logging.INFO, logger="erp_connector_sdk.audit"):
        host.writeback_attempted("conn-1", "INV-7", "example.write_status outcome=success", actor="example-adapter")
        host.writeback_attempted(None, "INV-8", "example.write_error outcome=failure reason=timeout")
    lines = [record.getMessage() for record in caplog.records]
    assert lines == [
        "writeback connection=conn-1 document=INV-7 actor=example-adapter example.write_status outcome=success",
        "writeback connection= document=INV-8 actor= example.write_error outcome=failure reason=timeout",
    ]

    heard: list[tuple[str, str, str, str]] = []
    host.install_writeback_auditor(lambda *told: heard.append(told))
    host.install_writeback_auditor(lambda *told: heard.append(told))  # installing again replaces, never stacks
    host.writeback_attempted("conn-1", "INV-7", "example.write_status outcome=success", actor="example-adapter")
    host.writeback_attempted(None, "INV-8", "detail")
    assert heard == [
        ("conn-1", "INV-7", "example.write_status outcome=success", "example-adapter"),
        ("", "INV-8", "detail", ""),
    ]

    # A host that fails is the caller's to wrap: the port does not swallow.
    def broken(*told):
        raise RuntimeError("audit store down")

    host.install_writeback_auditor(broken)
    with pytest.raises(RuntimeError):
        host.writeback_attempted("conn-1", "INV-7", "detail")

    host.reset_writeback_auditor()
    host.writeback_attempted("conn-1", "INV-9", "detail")
    assert len(heard) == 2


# ── a document the host already holds (#3975) ─────────────


def test_no_document_is_held_until_a_host_holds_one(no_host):
    assert host.held_document("conn-1", "INV-1") is None
    assert host.held_document(None, "INV-1", pointer="row:7") is None

    asked: list[tuple[str, str, str]] = []
    kept = host.HeldDocument(payload={"invoice_number": "INV-1"}, context={"seller": {"name": "Acme"}})

    def holder(connection_id, document_id, pointer):
        asked.append((connection_id, document_id, pointer))
        return kept if document_id == "INV-1" else None

    host.install_document_holder(holder)
    host.install_document_holder(holder)  # installing twice changes nothing
    assert host.held_document("conn-1", "INV-1") is kept
    assert host.held_document(None, "INV-1", pointer="row:7") is kept
    assert host.held_document("conn-1", "INV-2") is None
    # The holder is always handed strings: no connection and no pointer are empty, never None.
    assert asked == [("conn-1", "INV-1", ""), ("", "INV-1", "row:7"), ("conn-1", "INV-2", "")]

    assert host.HeldDocument(payload={}).context == {}
    with pytest.raises(AttributeError):
        kept.payload = {}

    host.reset_document_holder()
    assert host.held_document("conn-1", "INV-1") is None


# ── a document the ERP delivers itself (#3977) ────────────


def test_nothing_else_delivers_until_a_host_judges(no_host):
    # No host: no network to deliver twice on, so nothing is blocked, whatever the ERP says.
    verdict = host.self_delivery("example", {"registered": True})
    assert verdict == host.SelfDelivery(blocked=False, reason="", unavailable=False)
    assert verdict.may_dispatch is True

    asked: list[tuple[str, dict]] = []

    def judge(source, facts):
        asked.append((source, dict(facts)))
        if facts.get("registered"):
            return host.SelfDelivery(blocked=True, reason="the ERP is registered itself")
        return host.SelfDelivery(unavailable=True, reason="the register could not be reached")

    host.install_self_delivery_judge(judge)
    host.install_self_delivery_judge(judge)  # installing twice changes nothing
    blocked = host.self_delivery("example", {"registered": True})
    assert (blocked.blocked, blocked.may_dispatch, blocked.reason) == (True, False, "the ERP is registered itself")
    # A check the host could not make is reported, and does not block by itself.
    unsure = host.self_delivery("example", {"registered": False})
    assert (unsure.blocked, unsure.may_dispatch, unsure.unavailable) == (False, True, True)
    # The judge is handed the connector's code and the ERP's values exactly as given.
    assert asked == [("example", {"registered": True}), ("example", {"registered": False})]

    with pytest.raises(AttributeError):
        blocked.blocked = False

    host.reset_self_delivery_judge()
    assert host.self_delivery("example", {"registered": True}).may_dispatch is True


# ── what a memo declares, and a tax category's rate (#3977) ──


def test_nobody_reads_memos_or_knows_rates_until_a_host_does(no_host):
    from decimal import Decimal

    # No host: no memo declares anything, and no category has a rate. Never a guess.
    assert host.declared("reverse_charge", "[RC] import service") is None
    assert host.declared("reverse_charge", None) is None
    assert host.tax_rate("AE", "S") is None
    assert host.tax_rate(None, None) is None

    read: list[tuple[str, str]] = []
    asked: list[tuple[str | None, str | None]] = []

    def reader(what, text):
        read.append((what, text))
        return True if "[RC]" in text else None

    def rates(country, category):
        asked.append((country, category))
        return Decimal("15.00") if (country, category) == ("SA", "S") else None

    host.install_declaration_reader(reader)
    host.install_declaration_reader(reader)  # installing twice changes nothing
    host.install_tax_rate_source(rates)
    assert host.declared("reverse_charge", "[RC] import service") is True
    assert host.declared("reverse_charge", "an ordinary memo") is None
    # A missing memo is handed over as empty text, so a reader never meets ``None``.
    assert host.declared("self_billing", None) is None
    assert read == [
        ("reverse_charge", "[RC] import service"),
        ("reverse_charge", "an ordinary memo"),
        ("self_billing", ""),
    ]
    # The rate comes back exactly as the host gave it, and the question is passed on as asked.
    assert host.tax_rate("SA", "S") == Decimal("15.00")
    assert host.tax_rate("", "S") is None
    assert asked == [("SA", "S"), ("", "S")]

    # The host is asked at call time: a later host answers the next call.
    host.install_declaration_reader(lambda what, text: True)
    assert host.declared("reverse_charge", "an ordinary memo") is True

    host.reset_declaration_reader()
    host.reset_tax_rate_source()
    assert host.declared("reverse_charge", "[RC]") is None
    assert host.tax_rate("SA", "S") is None


# ── a command for an edge agent (#3979) ───────────────────


def test_no_host_dispatches_agent_commands(no_host):
    from erp_connector_sdk.agent_protocol import AgentDispatchError, AgentOfflineError, CommandType

    # No host: the agent cannot be reached, and the caller is told so. Nothing is dropped quietly.
    with pytest.raises(AgentOfflineError, match="agent-1"):
        host.agent_command("agent-1", CommandType.HEALTH_CHECK, {})
    assert host.agent_capabilities("agent-1", "sftp") == []

    sent: list[tuple[str, str, dict, float]] = []

    def commander(agent_id, command, payload, timeout):
        sent.append((agent_id, command, payload, timeout))
        if command == "write_status":
            raise AgentDispatchError("agent timed out")
        return {"status": "healthy"}

    host.install_agent_commander(commander)
    host.install_agent_commander(commander)  # installing twice changes nothing
    assert host.agent_command("agent-1", CommandType.HEALTH_CHECK, {"k": 1}, timeout=5.0) == {"status": "healthy"}
    # The command reaches the host as its wire value, a plain string, with the default timeout when none is given.
    assert host.agent_command("agent-1", "fetch_invoice", {"document_id": "INV-1"}) == {"status": "healthy"}
    assert sent == [
        ("agent-1", "health_check", {"k": 1}, 5.0),
        ("agent-1", "fetch_invoice", {"document_id": "INV-1"}, 30.0),
    ]
    assert type(sent[0][1]) is str
    # The host's errors reach the caller as they are: it decides what an unanswered command means.
    with pytest.raises(AgentDispatchError, match="timed out"):
        host.agent_command("agent-1", CommandType.WRITE_STATUS, {})

    host.install_agent_advertiser(lambda agent_id, connector: ("fetch", "poll") if connector == "sftp" else ())
    assert host.agent_capabilities("agent-1", "sftp") == ["fetch", "poll"]
    assert host.agent_capabilities("agent-1", "tally") == []

    host.reset_agent_commander()
    host.reset_agent_advertiser()
    with pytest.raises(AgentOfflineError):
        host.agent_command("agent-1", CommandType.HEALTH_CHECK, {})
    assert host.agent_capabilities("agent-1", "sftp") == []
