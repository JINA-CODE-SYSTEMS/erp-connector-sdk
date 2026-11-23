"""Which addresses an outbound call may reach, when someone else chose the address.

A connector often calls an address it did not choose: a site URL or a host name a
customer typed, a reference a remote service published, a redirect. Unchecked,
such a value can make a program running in a cloud call an address inside that
cloud's own network: an instance metadata service that hands out credentials, an
internal API. This module holds the rules every such call is judged by, once, with
the standard library only. It opens no connection and imports no HTTP library;
each consumer keeps its own transport and calls :func:`check_peer` from it.

**Two modes.** *Strict* (``allow_private=False``, the default): only a public
address may be called. *Relaxed* (``allow_private=True``, exactly the boolean
``True``; anything else is strict): a program on a customer's own machine may also
call that customer's own network, so loopback, private (RFC 1918, IPv6 unique
local), link-local and shared (100.64.0.0/10) addresses are allowed as well, and
so are two blocks a local network may route through a translator: benchmarking
(198.18.0.0/15, where fake-IP proxies answer every name) and the local-use NAT64
prefix (64:ff9b:1::/48). In both modes these are always refused: a cloud metadata
address (also when an IPv6 address carries it), the unspecified address,
multicast, and every other special-purpose block (documentation, reserved,
broadcast, protocol assignments, IPv4-compatible and IPv4-translated forms).

**What is judged.**

* :func:`address_refusal`: one IP address. Each special-purpose block is written
  out here and decides first; :mod:`ipaddress`'s ``is_reserved`` and ``is_global``,
  whose answers changed between Python patch releases, are only the last fallback
  for blocks not listed. An IPv6 address carrying an IPv4 one
  (IPv4-mapped, NAT64 ``64:ff9b::/96``, 6to4) is judged as the IPv4 address it
  carries; an IPv6 zone (``%eth0``) is ignored when the address is judged.
* :func:`check_host`: a host name or an IP literal. The name's syntax (letters,
  digits and dashes between dots, at most one trailing dot, a last label that is
  not all digits); a literal judged as written and never handed to a resolver; a
  literal with a zone refused; and every address a name resolves to.
* :func:`check_url`: an ``http`` or ``https`` URL. No space, control character
  (C0 or C1) or backslash anywhere, no user name or password, a port from 1 to 65535, then its
  host through :func:`check_host`. Which schemes, paths and queries a caller
  accepts beyond that is the caller's own rule.
* :func:`check_peer`: the address a socket is actually connected to, right after
  the TCP connect and before a TLS handshake or a byte of the request. A name can
  resolve differently the second time; this is the check that cannot be talked
  round, and a transport calls it for every direct connection it makes.

A refusal is :class:`OutboundRefused` (a ``ValueError``). Its message names what
was refused and why, and never the address a name resolved to.

**The resolver** is a function ``(host, port) -> list of addresses``. The default,
:func:`resolve`, asks ``socket.getaddrinfo`` at call time; a caller passes its own
as ``resolver=``. A name that does not resolve when it is checked is let through
(and logged): the request cannot connect without resolving it again, and that
connection is judged by :func:`check_peer`.

**What is not covered.** A request sent through a forward proxy (``HTTPS_PROXY``
and friends) connects to the proxy, so the peer a transport sees is the proxy's
address, and the proxy resolves the name itself. The name is still checked before
the request, but a DNS answer that changes between that check and the proxy's own
lookup is not seen here. An egress proxy should refuse internal addresses itself.
A name that does not resolve when it is checked is let through, as above, so a
consumer that checks a name must also check the peer of every connection it makes.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import socket
from collections.abc import Callable, Iterable
from urllib.parse import urlsplit

__all__ = [
    "METADATA_ADDRESSES",
    "OutboundRefused",
    "Resolver",
    "address_refusal",
    "check_host",
    "check_peer",
    "check_url",
    "is_host_name",
    "is_ipv4_translated",
    "resolve",
]

logger = logging.getLogger(__name__)

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

#: ``(host, port) -> the addresses host resolves to``; empty when it does not resolve.
Resolver = Callable[[str, int], list[str]]

#: The cloud providers' instance metadata and task-credential services. Refused in both modes:
#: an ERP is never one of them.
METADATA_ADDRESSES: frozenset[IPAddress] = frozenset(
    ipaddress.ip_address(a)
    for a in (
        "169.254.169.254",  # AWS, GCP, Azure, Oracle Cloud, DigitalOcean, OpenStack
        "169.254.169.253",  # AWS's resolver
        "169.254.42.42",  # Scaleway
        "169.254.170.2",  # AWS ECS task credentials
        "169.254.170.23",  # AWS EKS pod identity
        "169.254.0.23",  # Tencent Cloud
        "168.63.129.16",  # Azure WireServer (a public address, so named here)
        "100.100.100.200",  # Alibaba Cloud
        "192.0.0.192",  # Oracle Cloud Classic
        "fd00:ec2::254",  # AWS, over IPv6
        "fd00:ec2::253",  # AWS's resolver, over IPv6
        "fd00:ec2::23",  # AWS EKS pod identity, over IPv6
        "fd20:ce::254",  # GCP, over IPv6
        "fd00:42::42",  # Scaleway, over IPv6
        "fd00:c1::a9fe:a9fe",  # Oracle Cloud, over IPv6
        "fd00:a9fe:a9fe::1",  # Akamai (Linode), over IPv6
        "fe80::a9fe:a9fe",  # OpenStack, over IPv6
    )
)


def _networks(*cidrs: str) -> tuple[IPNetwork, ...]:
    return tuple(ipaddress.ip_network(c) for c in cidrs)


_UNSPECIFIED = _networks("0.0.0.0/32", "::/128")
_MULTICAST = _networks("224.0.0.0/4", "ff00::/8")
_LOOPBACK = _networks("127.0.0.0/8", "::1/128")
_LINK_LOCAL = _networks("169.254.0.0/16", "fe80::/10")
_SHARED = _networks("100.64.0.0/10")  # carrier-grade NAT, RFC 6598
_PRIVATE = _networks("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
#: Not public, but a customer's own network may route through them: allowed when relaxed.
_LOCAL_TRANSLATION = _networks(
    "198.18.0.0/15",  # benchmarking, where fake-IP proxies (a TUN device) answer every name
    "64:ff9b:1::/48",  # local-use IPv4/IPv6 translation
)
#: Every other special-purpose block (the IANA registries), refused in both modes. A block is
#: refused whole, with the few globally reachable anycast services inside it that no ERP is.
_RESERVED = _networks(
    "0.0.0.0/8",  # "this network"
    "192.0.0.0/24",  # IETF protocol assignments
    "192.0.2.0/24",  # documentation
    "192.88.99.0/24",  # 6to4 relay anycast, deprecated
    "198.51.100.0/24",  # documentation
    "203.0.113.0/24",  # documentation
    "240.0.0.0/4",  # reserved
    "255.255.255.255/32",  # limited broadcast
    "::/96",  # IPv4-compatible, deprecated
    "::ffff:0:0:0/96",  # IPv4-translated (SIIT)
    "100::/64",  # discard-only
    "2001::/23",  # IETF protocol assignments, Teredo included
    "2001:db8::/32",  # documentation
    "3fff::/20",  # documentation
    "5f00::/16",  # segment routing identifiers
    "fec0::/10",  # site-local, deprecated
)
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_LOCAL_NAT64 = ipaddress.ip_network("64:ff9b:1::/48")
_TO_IPV4 = _networks(
    "::/96",  # IPv4-compatible
    "::ffff:0:0/96",  # IPv4-mapped
    "::ffff:0:0:0/96",  # IPv4-translated (SIIT)
    "64:ff9b::/96",  # NAT64
    "64:ff9b:1::/48",  # local-use NAT64
    "2001::/32",  # Teredo
    "2002::/16",  # 6to4
)


def _rfc6052(raw: int, prefix: int) -> ipaddress.IPv4Address:
    """The IPv4 address an RFC 6052 translated address of *prefix* bits carries (bits 64 to 71 are skipped)."""
    value, position, taken = 0, prefix, 0
    while taken < 32:
        if not 64 <= position < 72:
            value = (value << 1) | ((raw >> (127 - position)) & 1)
            taken += 1
        position += 1
    return ipaddress.IPv4Address(value)


_LABEL = re.compile(r"(?!-)[a-z0-9-]{1,63}(?<!-)")
_DEFAULT_PORTS = {"https": 443, "http": 80}


class OutboundRefused(ValueError):
    """An address, or a value naming one, that may not be called.

    ``purpose`` names the caller or the call (empty when the caller names none),
    ``field`` the value refused, ``reason`` what is wrong with it. The message is
    ``"<purpose>: <field> refused: <reason>"``, or ``"<field> <reason>"`` with no
    purpose. It never echoes a credential nor the address a name resolved to.
    """

    def __init__(self, purpose: str, field: str, reason: str) -> None:
        self.purpose = purpose
        self.field = field
        self.reason = reason
        super().__init__(f"{purpose}: {field} refused: {reason}" if purpose else f"{field} {reason}")

    def __reduce__(self) -> tuple[type[OutboundRefused], tuple[str, str, str]]:
        return (type(self), (self.purpose, self.field, self.reason))


def _in(ip: IPAddress, networks: Iterable[IPNetwork]) -> bool:
    return any(ip.version == net.version and ip in net for net in networks)


def _without_zone(ip: IPAddress) -> IPAddress:
    if isinstance(ip, ipaddress.IPv6Address) and ip.scope_id is not None:
        return ipaddress.IPv6Address(int(ip))
    return ip


def _unwrapped(ip: IPAddress) -> IPAddress:
    """The IPv4 address an IPv6 address carries (mapped, NAT64, 6to4), else *ip* itself."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return ip.ipv4_mapped
        if ip in _NAT64:
            return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if ip.sixtofour is not None:
            return ip.sixtofour
    return ip


def _carries_metadata(raw: IPAddress, ip: IPAddress) -> bool:
    if raw in METADATA_ADDRESSES or ip in METADATA_ADDRESSES:
        return True
    if isinstance(raw, ipaddress.IPv6Address):
        # Forms judged as reserved anyway, named here so the reason is the one that matters.
        teredo = raw.teredo
        embedded = ipaddress.IPv4Address(int(raw) & 0xFFFFFFFF)
        if teredo is not None and teredo[1] in METADATA_ADDRESSES:
            return True
        if embedded in METADATA_ADDRESSES and (
            _in(raw, _RESERVED) or _in(raw, _PRIVATE) or _in(raw, _LINK_LOCAL) or _in(raw, _LOCAL_TRANSLATION)
        ):
            return True
        if raw in _LOCAL_NAT64 and any(_rfc6052(int(raw), n) in METADATA_ADDRESSES for n in (48, 56, 64, 96)):
            return True
    return False


def is_ipv4_translated(address: str | IPAddress) -> bool:
    """Whether *address* is an IPv6 address that reaches an IPv4 host through a translator or a tunnel.

    IPv4-compatible, IPv4-mapped and -translated, NAT64 (both prefixes), Teredo and
    6to4. :func:`address_refusal` judges such an address by the IPv4 address it
    carries; a caller that must connect to exactly the host it judged (one that pins
    the address) refuses these instead.
    """
    try:
        ip = _without_zone(ipaddress.ip_address(address))
    except ValueError:
        return False
    return (
        isinstance(ip, ipaddress.IPv6Address)
        and _in(ip, _TO_IPV4)
        and not (_in(ip, _LOOPBACK) or _in(ip, _UNSPECIFIED))  # ::1 and :: are not IPv4-compatible
    )


def address_refusal(address: str | IPAddress, *, allow_private: bool = False) -> str | None:
    """Why *address* may not be called, or ``None`` when it may.

    Always refused: a cloud metadata address (also when an IPv6 address carries it),
    the unspecified address, multicast, and the reserved and special-purpose blocks.
    Strict (the default): anything else that is not a public address. Relaxed
    (*allow_private* is ``True``): loopback, private, link-local and shared addresses
    are allowed too. The answer is one of a fixed set of phrases ("a private
    address", "a cloud metadata address", ...), never the address itself.
    """
    try:
        raw = _without_zone(ipaddress.ip_address(address))
    except ValueError:
        return "not an IP address"
    ip = _unwrapped(raw)
    if _carries_metadata(raw, ip):
        return "a cloud metadata address"
    if _in(ip, _UNSPECIFIED):
        return "the unspecified address"
    if _in(ip, _MULTICAST):
        return "a multicast address"
    if allow_private is True and any(
        _in(ip, block) for block in (_LOOPBACK, _LINK_LOCAL, _SHARED, _PRIVATE, _LOCAL_TRANSLATION)
    ):
        return None
    if _in(ip, _LOOPBACK):
        return "a loopback address"
    if _in(ip, _LINK_LOCAL):
        return "a link-local address"
    if _in(ip, _SHARED):
        return "a shared (carrier-grade NAT) address"
    if _in(ip, _PRIVATE):
        return "a private address"
    if _in(ip, _LOCAL_TRANSLATION) or _in(ip, _RESERVED) or ip.is_reserved:
        return "a reserved address"
    if not ip.is_global:
        return "not a public address"
    return None


def resolve(host: str, port: int) -> list[str]:
    """The addresses *host* resolves to, through ``socket.getaddrinfo`` asked at call time; empty when it does not."""
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        return []
    return [str(info[4][0]) for info in infos]


def is_host_name(name: str) -> bool:
    """Whether *name* is a host name: lower-case letters, digits and dashes between dots.

    At most one trailing dot, labels of 1 to 63 characters that neither start nor
    end with a dash, 253 characters in all, and a last label that is not all digits
    (``127.1`` and ``2130706433`` are addresses written oddly, not names).
    """
    if not 0 < len(name) <= 253:
        return False
    labels = (name[:-1] if name.endswith(".") else name).split(".")
    return all(_LABEL.fullmatch(label) for label in labels) and not labels[-1].isdigit()


def _literal(name: str) -> IPAddress | None:
    try:
        return ipaddress.ip_address(name)
    except ValueError:
        return None


def check_host(
    host: str,
    port: int,
    *,
    what: str,
    allow_private: bool = False,
    purpose: str = "",
    resolver: Resolver | None = None,
) -> None:
    """Refuse *host* unless it is a host name or an IP literal, and every address it leads to may be called.

    A literal is judged as written (an IPv6 one without brackets) and a literal with
    a zone is refused; only a name is handed to *resolver* (default :func:`resolve`).
    *what* names the value in the refusal, *purpose* the caller.
    """
    name = host.lower() if isinstance(host, str) else ""
    literal = _literal(name)
    if literal is None and not is_host_name(name):
        raise OutboundRefused(purpose, what, "does not name a host")
    if isinstance(literal, ipaddress.IPv6Address) and literal.scope_id is not None:
        raise OutboundRefused(purpose, what, "names a network interface (an IPv6 zone)")
    if literal is not None:
        addresses = [name]
    else:
        addresses = (resolver or resolve)(name, port)
        if not addresses:
            logger.info(
                "%s: %s did not resolve when checked; its connection is checked instead", purpose or "a call", what
            )
    for address in addresses:
        reason = address_refusal(address, allow_private=allow_private)
        if reason is not None:
            raise OutboundRefused(purpose, what, f"resolves to {reason}")


def check_url(
    url: str,
    *,
    what: str,
    allow_private: bool = False,
    purpose: str = "",
    resolver: Resolver | None = None,
) -> None:
    """Refuse *url* unless it is an ``http`` or ``https`` URL whose host may be called.

    No space, control character or backslash anywhere, no user name or password, a
    port from 1 to 65535, and a host that passes :func:`check_host`. A path, a query
    and a fragment are the caller's to judge. *what* names the URL in the refusal
    ("the server address", "a redirect"), *purpose* the caller.
    """
    if not isinstance(url, str):
        raise OutboundRefused(purpose, what, "is not a URL")
    if any(c.isspace() or ord(c) < 32 or 127 <= ord(c) <= 159 or c == "\\" for c in url):
        raise OutboundRefused(purpose, what, "holds a space, a control character or a backslash")
    try:
        parts = urlsplit(url)
    except ValueError:
        raise OutboundRefused(purpose, what, "is not a URL that can be read") from None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS:
        raise OutboundRefused(purpose, what, "is not an http or https address")
    if "@" in parts.netloc:
        raise OutboundRefused(purpose, what, "carries a user name or password")
    try:
        port = parts.port
    except ValueError:
        port = 0
    if port == 0:
        raise OutboundRefused(purpose, what, "has a port that is not a number from 1 to 65535")
    check_host(
        parts.hostname or "",
        port or _DEFAULT_PORTS[scheme],
        what=what,
        allow_private=allow_private,
        purpose=purpose,
        resolver=resolver,
    )


_PEER = "the address connected to"


def check_peer(sock: socket.socket, *, allow_private: bool = False, purpose: str = "") -> None:
    """Close *sock* and refuse unless the address it is connected to may be called.

    An address that cannot be read from the socket is refused too.
    """
    try:
        address = str(sock.getpeername()[0])
    except (OSError, IndexError, TypeError):
        sock.close()
        raise OutboundRefused(purpose, _PEER, "could not be read from the connection") from None
    reason = address_refusal(address, allow_private=allow_private)
    if reason is not None:
        sock.close()
        raise OutboundRefused(purpose, _PEER, f"is {reason}")
