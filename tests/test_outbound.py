"""The outbound address rules: one table of cases, every case both earlier copies of the rules were tested with.

The rules lived in two consumers of this package before 0.6.0, each with its own
tests. Their cases are merged here; where the two copies answered differently, the
stricter answer is the one written down (see ``STRICTER`` below for each). Nothing
here uses the network: names go to a resolver the test hands in, and the peer check
connects to a listener on this machine's loopback.
"""

from __future__ import annotations

import ipaddress
import socket
import subprocess
import sys
import threading

import pytest

from erp_connector_sdk import outbound
from erp_connector_sdk.outbound import OutboundRefused, address_refusal, check_host, check_peer, check_url

PUBLIC = "93.184.215.14"
METADATA = "a cloud metadata address"
UNSPECIFIED = "the unspecified address"
MULTICAST = "a multicast address"
LOOPBACK = "a loopback address"
LINK_LOCAL = "a link-local address"
SHARED = "a shared (carrier-grade NAT) address"
PRIVATE = "a private address"
RESERVED = "a reserved address"
NOT_PUBLIC = "not a public address"


def _teredo(ipv4: str) -> str:
    """A Teredo address whose client is *ipv4* (stored inverted, as Teredo does)."""
    client = int(ipaddress.IPv4Address(ipv4)) ^ 0xFFFFFFFF
    return str(ipaddress.IPv6Address((0x20010000 << 96) | (0x4136E378 << 64) | (0x800063BF << 32) | client))


# ── one address: (address, strict answer, relaxed answer); None is "may be called" ──

ADDRESSES: list[tuple[str, str | None, str | None]] = [
    # Cloud metadata, in every form an IPv6 address can carry it: refused in both modes.
    ("169.254.169.254", METADATA, METADATA),
    ("169.254.169.253", METADATA, METADATA),
    ("169.254.42.42", METADATA, METADATA),
    ("169.254.170.2", METADATA, METADATA),
    ("169.254.170.23", METADATA, METADATA),
    ("169.254.0.23", METADATA, METADATA),
    ("168.63.129.16", METADATA, METADATA),
    ("100.100.100.200", METADATA, METADATA),
    ("192.0.0.192", METADATA, METADATA),
    ("fd00:ec2::254", METADATA, METADATA),
    ("fd00:ec2::23", METADATA, METADATA),
    ("fd20:ce::254", METADATA, METADATA),
    ("fd00:ec2::253", METADATA, METADATA),
    ("fd00:42::42", METADATA, METADATA),
    ("fd00:c1::a9fe:a9fe", METADATA, METADATA),
    ("fd00:a9fe:a9fe::1", METADATA, METADATA),
    ("fe80::a9fe:a9fe", METADATA, METADATA),
    ("fd99:1:2::a9fe:a9fe", METADATA, METADATA),
    ("fe80::1:a9fe:a9fe", METADATA, METADATA),
    # Local-use NAT64 may carry the IPv4 address at any RFC 6052 position.
    ("64:ff9b:1:a9fe:a9:fe00::", METADATA, METADATA),
    ("64:ff9b:1:a9:fe:a9fe::", METADATA, METADATA),
    ("64:ff9b:1:0:a9:fea9:fe00:0", METADATA, METADATA),
    ("64:ff9b:1:a83f:81:1000::", METADATA, METADATA),
    ("64:ff9b:1:64:64:64c8::", METADATA, METADATA),
    ("fd00:ec2::254%3", METADATA, METADATA),
    ("fd00:ec2::254%eth0", METADATA, METADATA),
    ("::ffff:169.254.169.254", METADATA, METADATA),
    ("64:ff9b::a9fe:a9fe", METADATA, METADATA),
    ("64:ff9b:1::a9fe:a9fe", METADATA, METADATA),
    ("2002:a9fe:a9fe::1", METADATA, METADATA),
    ("::a9fe:a9fe", METADATA, METADATA),
    (_teredo("169.254.169.254"), METADATA, METADATA),
    # The unspecified address and multicast: refused in both modes.
    ("0.0.0.0", UNSPECIFIED, UNSPECIFIED),
    ("::", UNSPECIFIED, UNSPECIFIED),
    ("::ffff:0.0.0.0", UNSPECIFIED, UNSPECIFIED),
    ("224.0.0.1", MULTICAST, MULTICAST),
    ("239.255.255.250", MULTICAST, MULTICAST),
    ("ff02::1", MULTICAST, MULTICAST),
    ("::ffff:224.0.0.1", MULTICAST, MULTICAST),
    # Loopback, link-local, shared and private: refused when strict, allowed when relaxed.
    ("127.0.0.1", LOOPBACK, None),
    ("127.8.9.10", LOOPBACK, None),
    ("::1", LOOPBACK, None),
    ("::ffff:127.0.0.1", LOOPBACK, None),
    ("169.254.1.1", LINK_LOCAL, None),
    ("169.254.10.1", LINK_LOCAL, None),
    ("fe80::1", LINK_LOCAL, None),
    ("fe80::1%eth0", LINK_LOCAL, None),
    ("100.64.0.1", SHARED, None),
    ("100.127.255.254", SHARED, None),
    ("10.0.0.5", PRIVATE, None),
    ("10.1.2.3", PRIVATE, None),
    ("172.16.0.1", PRIVATE, None),
    ("172.16.3.4", PRIVATE, None),
    ("172.31.255.254", PRIVATE, None),
    ("192.168.1.1", PRIVATE, None),
    ("fc00::1", PRIVATE, None),
    ("fd12::5", PRIVATE, None),
    ("::ffff:10.0.0.1", PRIVATE, None),
    ("::ffff:10.0.0.5", PRIVATE, None),
    ("64:ff9b::a00:5", PRIVATE, None),
    ("2002:a00:5::1", PRIVATE, None),
    # Every other special-purpose block: refused in both modes.
    ("0.1.2.3", RESERVED, RESERVED),
    ("192.0.0.8", RESERVED, RESERVED),
    ("192.0.2.1", RESERVED, RESERVED),
    ("192.88.99.1", RESERVED, RESERVED),
    # Not public, but a customer's network may route through them (fake-IP proxies, local NAT64).
    ("198.18.0.1", RESERVED, None),
    ("198.19.255.254", RESERVED, None),
    ("64:ff9b:1::a00:5", RESERVED, None),
    ("64:ff9b:1::3400:203", RESERVED, None),
    ("198.51.100.7", RESERVED, RESERVED),
    ("203.0.113.9", RESERVED, RESERVED),
    ("240.0.0.1", RESERVED, RESERVED),
    ("255.255.255.255", RESERVED, RESERVED),
    ("::a00:5", RESERVED, RESERVED),
    ("::ffff:0:a00:5", RESERVED, RESERVED),
    ("100::1", RESERVED, RESERVED),
    ("2001::1", RESERVED, RESERVED),
    (_teredo("10.0.0.5"), RESERVED, RESERVED),
    ("2001:db8::1", RESERVED, RESERVED),
    ("3fff::1", RESERVED, RESERVED),
    ("5f00::1", RESERVED, RESERVED),
    ("fec0::1", RESERVED, RESERVED),
    ("4000::1", RESERVED, RESERVED),
    # Public addresses, also when an IPv6 address carries one: allowed in both modes.
    (PUBLIC, None, None),
    ("8.8.8.8", None, None),
    ("1.1.1.1", None, None),
    ("2606:4700:4700::1111", None, None),
    ("2606:4700::1111", None, None),
    ("::ffff:93.184.215.14", None, None),
    ("64:ff9b::5db8:d70e", None, None),
    ("2002:5db8:d70e::1", None, None),
    # Not an address at all.
    ("erp.example.com", "not an IP address", "not an IP address"),
    ("", "not an IP address", "not an IP address"),
]


@pytest.mark.parametrize(("address", "strict", "relaxed"), ADDRESSES)
def test_each_address_in_each_mode(address, strict, relaxed):
    assert address_refusal(address, allow_private=False) == strict
    assert address_refusal(address, allow_private=True) == relaxed


def test_strict_is_the_default_and_only_the_boolean_true_relaxes():
    assert address_refusal("10.0.0.5") == PRIVATE
    for answer in ("true", "false", 1, "yes", None, [1]):
        assert address_refusal("10.0.0.5", allow_private=answer) == PRIVATE, answer  # type: ignore[arg-type]
    assert address_refusal("10.0.0.5", allow_private=True) is None


def test_an_address_object_is_judged_like_its_text():
    assert address_refusal(ipaddress.ip_address("169.254.169.254"), allow_private=True) == METADATA
    assert address_refusal(ipaddress.ip_address(PUBLIC)) is None


def test_the_answer_does_not_depend_on_the_interpreter():
    """The blocks are written out, so a Python whose ``ipaddress`` tables differ answers the same."""
    probe = (
        "from erp_connector_sdk.outbound import address_refusal as r;"
        "print([r(a) for a in ('fec0::1','3fff::1','192.0.2.1','198.18.0.1','2001:db8::1','8.8.8.8')])"
    )
    answers = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True).stdout
    assert answers.strip() == str([RESERVED, RESERVED, RESERVED, RESERVED, RESERVED, None])


# ── a URL: (URL, what its host resolves to, mode, expected refusal or None) ──


def _answers(*addresses: str):
    def resolver(host: str, port: int) -> list[str]:
        return list(addresses)

    return resolver


def _never(host: str, port: int) -> list[str]:
    raise AssertionError(f"the resolver was asked about {host!r}")


#: ``None`` for what it resolves to: a resolver must never be asked (an IP literal, or a refusal before the host).
URLS: list[tuple[object, tuple[str, ...] | None, bool, str | None]] = [
    # The shape, in both earlier copies.
    ("ftp://erp.example.test/x", (PUBLIC,), False, "is not an http or https address"),
    ("file:///etc/passwd", (PUBLIC,), False, "is not an http or https address"),
    ("gopher://erp.example.test/", (PUBLIC,), False, "is not an http or https address"),
    ("//erp.example.test/x", (PUBLIC,), False, "is not an http or https address"),
    ("erp.example.test", (PUBLIC,), False, "is not an http or https address"),
    ("", (PUBLIC,), False, "is not an http or https address"),
    ("https://user:secret@erp.example.test/", (PUBLIC,), False, "carries a user name or password"),
    ("http://admin:pw@10.0.0.5", None, True, "carries a user name or password"),
    ("https://erp.example.test /x", (PUBLIC,), False, "holds a space, a control character or a backslash"),
    ("https://erp.example.test:443@127.0.0.1", (PUBLIC,), False, "carries a user name or password"),
    ("http:///nohost", (PUBLIC,), False, "does not name a host"),
    ("https://", (PUBLIC,), False, "does not name a host"),
    ("https://erp.example.test:99999/", (PUBLIC,), False, "has a port that is not a number from 1 to 65535"),
    ("https://erp.example.test:65536/", (PUBLIC,), False, "has a port that is not a number from 1 to 65535"),
    ("https://erp.example.test:70000/", (PUBLIC,), False, "has a port that is not a number from 1 to 65535"),
    ("https://erp.example.test:65535/", (PUBLIC,), False, None),
    ("https://erp.example.test:http", (PUBLIC,), False, "has a port that is not a number from 1 to 65535"),
    ("https://erp.example.test/a b", (PUBLIC,), False, "holds a space, a control character or a backslash"),
    ("https://erp.exa\tmple.test/", (PUBLIC,), False, "holds a space, a control character or a backslash"),
    ("https://erp.example.test\\@10.0.0.1/", (PUBLIC,), False, "holds a space, a control character or a backslash"),
    ("https://erp_example.test", (PUBLIC,), False, "does not name a host"),
    ("https://-erp.example.test", (PUBLIC,), False, "does not name a host"),
    ("https://erp-.example.test", (PUBLIC,), False, "does not name a host"),
    ("https://erp..example.test", (PUBLIC,), False, "does not name a host"),
    ("https://.erp.example.test", (PUBLIC,), False, "does not name a host"),
    ("https://erp.example.test*", (PUBLIC,), False, "does not name a host"),
    ("https://érp.example.test", (PUBLIC,), False, "does not name a host"),
    ("https://" + "a" * 64 + ".example.test", (PUBLIC,), False, "does not name a host"),
    ("HTTPS://ERP.Example.TEST:8443/x?y=1#z", (PUBLIC,), False, None),
    ("http://erp.example.test/", (PUBLIC,), False, None),
    ("https://xn--rp-9ia.example.test/", (PUBLIC,), False, None),
    ("https://" + "a" * 63 + ".example.test", (PUBLIC,), False, None),
    ("https://erp.example.test./", (PUBLIC,), False, None),
    # An IP literal is judged as written; a resolver is never asked about it.
    ("http://169.254.169.254/latest/meta-data/", None, False, "resolves to a cloud metadata address"),
    ("http://169.254.169.254/latest/meta-data/", None, True, "resolves to a cloud metadata address"),
    ("http://[::ffff:a9fe:a9fe]/", None, True, "resolves to a cloud metadata address"),
    ("http://[2002:a9fe:a9fe::1]/", None, True, "resolves to a cloud metadata address"),
    ("http://[::1]:8080/", None, False, "resolves to a loopback address"),
    ("http://[::1]:8080/", None, True, None),
    ("http://10.0.0.5:8069", None, True, None),
    ("https://[fd12::5]:50000", None, True, None),
    ("https://93.184.215.14/", None, False, None),
    ("https://127.0.0.1", None, False, "resolves to a loopback address"),
    ("https://127.0.0.1:8069", None, True, None),
    ("https://10.20.30.40", None, False, "resolves to a private address"),
    ("https://10.0.0.8:8069", None, False, "resolves to a private address"),
    ("https://127.0.0.1#@erp.example.test", None, False, "resolves to a loopback address"),
    ("https://127.0.0.1?@erp.example.test", None, False, "resolves to a loopback address"),
    # Where the two copies answered differently, the stricter answer (STRICTER below says why).
    ("https://erp.example.test:0", (PUBLIC,), False, "has a port that is not a number from 1 to 65535"),
    ("https://smp_x.example.test/", (PUBLIC,), False, "does not name a host"),
    ("https://erp.example.test../", (PUBLIC,), False, "does not name a host"),
    (" https://erp.example.test", (PUBLIC,), False, "holds a space, a control character or a backslash"),
    ("https://erp.example.test\t", (PUBLIC,), False, "holds a space, a control character or a backslash"),
    ("https://erp.example.test\n", (PUBLIC,), False, "holds a space, a control character or a backslash"),
    ("https://erp.example.test/\x9b", (PUBLIC,), False, "holds a space, a control character or a backslash"),
    ("https://[fe80::1%25eth0]/", None, True, "names a network interface (an IPv6 zone)"),
    ("https://[fe80::1%eth0]/", None, True, "names a network interface (an IPv6 zone)"),
    ("https://[::1%lo]/", None, False, "names a network interface (an IPv6 zone)"),
    ("https://[fd00:ec2::254%251]/", None, True, "names a network interface (an IPv6 zone)"),
    ("https://[::ffff:169.254.169.254%25lo]/", None, True, "names a network interface (an IPv6 zone)"),
    ("https://127.1/", (PUBLIC,), False, "does not name a host"),
    ("https://2130706433/", (PUBLIC,), False, "does not name a host"),
    ("https://0x7f.1/", (PUBLIC,), False, "does not name a host"),
    ("https://[::1/", None, False, "is not a URL that can be read"),
    (None, None, False, "is not a URL"),
    (b"https://erp.example.test", None, False, "is not a URL"),
    # A name is judged by every address it resolves to.
    ("https://erp.example.test", ("10.9.8.7",), False, "resolves to a private address"),
    ("https://erp.example.test", ("10.9.8.7",), True, None),
    ("https://erp.example.test", (PUBLIC, "10.1.2.3"), False, "resolves to a private address"),
    ("https://erp.example.test", (PUBLIC, "10.1.2.3"), True, None),
    ("https://erp.example.test", ("172.20.0.3",), False, "resolves to a private address"),
    ("https://erp.example.test", ("127.0.0.1",), False, "resolves to a loopback address"),
    ("https://erp.example.test", ("100.64.0.1",), False, "resolves to a shared (carrier-grade NAT) address"),
    ("https://erp.example.test", ("169.254.169.254",), False, "resolves to a cloud metadata address"),
    ("https://erp.example.test", ("169.254.169.254",), True, "resolves to a cloud metadata address"),
    ("https://erp.example.test", ("fd00:ec2::254",), True, "resolves to a cloud metadata address"),
    ("https://erp.example.test", (PUBLIC, "2606:4700::1111"), False, None),
    ("http://localhost:8080/x", ("127.0.0.1", "::1"), False, "resolves to a loopback address"),
    ("http://localhost:8080/x", ("127.0.0.1", "::1"), True, None),
    # A name that does not resolve is let through; its connection is judged by its peer.
    ("https://nowhere.example.test", (), False, None),
]

#: Each case above where the two earlier copies answered differently, and why the answer is the stricter one.
STRICTER = {
    "port 0": "one copy read ':0' as the default port; a port is a number from 1 to 65535",
    "underscore": "one copy allowed '_' in a label; a host name has none",
    "two trailing dots": "both copies stripped every trailing dot; a host name has at most one",
    "surrounding space": "one copy stripped the value first; the rules refuse it, a caller may strip a typed value",
    "zone id": "one copy let a scoped literal through when the resolver could not parse the zone",
    "numeric names": "both copies handed '127.1' to the resolver; it is an address written oddly, not a name",
    "unreadable URL": "both copies let urlsplit's ValueError escape as a bare ValueError",
}


@pytest.mark.parametrize(("url", "resolves_to", "relaxed", "refusal"), URLS)
def test_each_url(url, resolves_to, relaxed, refusal):
    resolver = _never if resolves_to is None else _answers(*resolves_to)
    if refusal is None:
        check_url(url, what="the server address", allow_private=relaxed, resolver=resolver)  # type: ignore[arg-type]
        return
    with pytest.raises(OutboundRefused) as refused:
        check_url(url, what="the server address", allow_private=relaxed, resolver=resolver)  # type: ignore[arg-type]
    assert refused.value.reason == refusal
    assert str(refused.value) == f"the server address {refusal}"
    for address in resolves_to or ():
        assert address not in str(refused.value), "the address a name led to is never echoed"


def test_a_resolver_is_handed_the_lower_cased_name_and_the_port():
    asked = []
    check_url("https://ERP.Example.test:8443/x", what="u", resolver=lambda h, p: asked.append((h, p)) or [PUBLIC])
    check_url("http://erp.example.test/x", what="u", resolver=lambda h, p: asked.append((h, p)) or [PUBLIC])
    assert asked == [("erp.example.test", 8443), ("erp.example.test", 80)]


def test_the_default_resolver_asks_getaddrinfo_when_called(monkeypatch):
    seen = []

    def getaddrinfo(host, port, *args, **kwargs):
        seen.append((host, port))
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.9", port))]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    with pytest.raises(OutboundRefused, match="resolves to a private address"):
        check_url("https://erp.example.test", what="u")
    assert seen == [("erp.example.test", 443)]

    def fails(*args, **kwargs):
        raise socket.gaierror("no such name")

    monkeypatch.setattr(socket, "getaddrinfo", fails)
    assert outbound.resolve("erp.example.test", 443) == []
    check_url("https://erp.example.test", what="u")  # let through: the connection is judged instead


def test_importing_the_module_resolves_nothing():
    probe = (
        "import socket\n"
        "def refuse(*a, **k): raise AssertionError('resolved at import')\n"
        "socket.getaddrinfo = refuse\n"
        "socket.create_connection = refuse\n"
        "import erp_connector_sdk.outbound\n"
    )
    subprocess.run([sys.executable, "-c", probe], check=True)


# ── a host name alone ─────────────────────────────────────


def test_a_host_is_held_to_the_same_rules():
    check_host("ERP.example.test", 443, what="host", resolver=_answers(PUBLIC))
    check_host("10.0.0.5", 443, what="host", allow_private=True, resolver=_never)
    for literal, reason in (("127.0.0.1", LOOPBACK), ("10.0.0.1", PRIVATE), ("169.254.169.254", METADATA)):
        with pytest.raises(OutboundRefused, match=f"resolves to {reason}"):
            check_host(literal, 443, what="host", resolver=_never)
    with pytest.raises(OutboundRefused, match="an IPv6 zone"):
        check_host("fe80::1%eth0", 443, what="host", allow_private=True, resolver=_never)
    for bad in (
        "https://erp.example.test",
        "erp.example.test:443",
        "user@erp.example.test",
        "erp.example.test/x",
        "",
        " erp.example.test ",
        "erp.example.test\n",
        "127.0.0.1\n",
        "evil\n.example.test",
    ):
        with pytest.raises(OutboundRefused, match="does not name a host"):
            check_host(bad, 443, what="host", resolver=_answers(PUBLIC))
    with pytest.raises(OutboundRefused) as refused:
        check_host("fa-1.example.test", 443, what="host", purpose="Some ERP", resolver=_answers("100.64.0.1"))
    assert str(refused.value) == "Some ERP: host refused: resolves to a shared (carrier-grade NAT) address"


@pytest.mark.parametrize(
    ("name", "is_name"),
    [
        ("erp.example.test", True),
        ("localhost", True),
        ("erp.example.test.", True),
        ("1234567-sb1.example.test", True),
        ("erp.example.test..", False),
        ("erp.example.test\n", False),
        ("127.0.0.1\n", False),
        ("evil\n.example.test", False),
        ("erp_x.example.test", False),
        ("ERP.example.test", False),
        ("127.1", False),
        ("10.0.0.5", False),
        ("", False),
        ("a" * 254, False),
    ],
)
def test_what_a_host_name_is(name, is_name):
    assert outbound.is_host_name(name) is is_name


# ── the refusal ───────────────────────────────────────────


def test_a_refusal_names_the_caller_and_the_value_and_is_a_value_error():
    with_purpose = OutboundRefused("Some ERP", "site_url", "resolves to a private address")
    assert str(with_purpose) == "Some ERP: site_url refused: resolves to a private address"
    assert (with_purpose.purpose, with_purpose.field, with_purpose.reason) == (
        "Some ERP",
        "site_url",
        "resolves to a private address",
    )
    assert str(OutboundRefused("", "the server address", "is not a URL")) == "the server address is not a URL"
    assert isinstance(with_purpose, ValueError)


def test_a_refusal_survives_pickling_and_copying():
    """A host may carry a refusal across processes (a worker pool, a result store)."""
    import copy
    import pickle

    refusal = OutboundRefused("Some ERP", "site_url", "resolves to a private address")
    for twin in (pickle.loads(pickle.dumps(refusal)), copy.copy(refusal), copy.deepcopy(refusal)):
        assert type(twin) is OutboundRefused
        assert (twin.purpose, twin.field, twin.reason, str(twin)) == (
            refusal.purpose,
            refusal.field,
            refusal.reason,
            str(refusal),
        )


def test_an_unresolved_name_is_logged_with_its_caller_and_never_an_address(caplog):
    with caplog.at_level("INFO", logger="erp_connector_sdk.outbound"):
        check_url("https://nowhere.example.test", what="site_url", purpose="Some ERP", resolver=_answers())
    assert "Some ERP: site_url did not resolve" in caplog.text


# ── the peer a connection reached ─────────────────────────


@pytest.fixture
def connected():
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    accepted = []
    thread = threading.Thread(target=lambda: accepted.append(server.accept()[0]), daemon=True)
    thread.start()
    client = socket.create_connection(server.getsockname(), timeout=3)
    thread.join(3)
    yield client
    client.close()
    for sock in accepted:
        sock.close()
    server.close()


def test_a_peer_inside_is_refused_and_its_socket_closed(connected):
    with pytest.raises(OutboundRefused) as refused:
        check_peer(connected)
    assert str(refused.value) == "the address connected to is a loopback address"
    assert connected.fileno() == -1


def test_a_refused_peer_names_the_caller(connected):
    with pytest.raises(OutboundRefused) as refused:
        check_peer(connected, purpose="Some ERP")
    assert str(refused.value) == "Some ERP: the address connected to refused: is a loopback address"


def test_a_peer_inside_is_allowed_when_relaxed(connected):
    check_peer(connected, allow_private=True)
    assert connected.fileno() != -1


def test_a_peer_that_cannot_be_read_is_refused():
    sock = socket.socket()
    with pytest.raises(OutboundRefused, match="could not be read from the connection"):
        check_peer(sock, allow_private=True)
    assert sock.fileno() == -1


@pytest.mark.parametrize(
    ("address", "translated"),
    [
        ("::ffff:10.0.0.1", True),
        ("::a00:1", True),
        ("64:ff9b::a00:1", True),
        ("64:ff9b:1::a00:1", True),
        ("2002:a00:1::1", True),
        (_teredo("10.0.0.5"), True),
        ("fd12::5", False),
        ("::1", False),
        ("10.0.0.1", False),
        ("2606:4700::1111", False),
        ("not an address", False),
    ],
)
def test_which_ipv6_addresses_reach_an_ipv4_host_through_a_translator(address, translated):
    assert outbound.is_ipv4_translated(address) is translated


def test_the_module_imports_the_standard_library_only():
    probe = (
        "import sys, erp_connector_sdk.outbound\n"
        "loaded = [m for m in ('requests', 'urllib3', 'httpx', 'pydantic') if m in sys.modules]\n"
        "assert not loaded, loaded\n"
    )
    subprocess.run([sys.executable, "-c", probe], check=True)
