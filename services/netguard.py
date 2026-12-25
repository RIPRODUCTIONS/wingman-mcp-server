"""Keeps scrape and seo-audit on the public internet.

Both endpoints fetch a URL the caller chose. Left alone that makes the server a
proxy into whatever it can reach and the caller cannot: loopback services, the
cloud metadata address, the LAN.

PublicOnlyTransport is the one place that is enforced. httpx calls a transport
once per request, redirect hops included, and the transport resolves the host
itself, refuses any answer that is not a public address, and connects to the
address it checked. It does not hand the name back to the resolver, so a DNS
record that changes between the check and the connect cannot swap in a private
address. The Host header and the TLS server name stay the original host name, so
virtual hosting and certificate checks behave as before.

Every host gets a connection pool of its own. httpcore keys its pool by the address it
connects to, not by the TLS server name, so with one shared pool a redirect from a.example
to b.example (both behind the same address, as on any CDN or shared host) would reuse the
connection that was verified for a.example: b.example would get no handshake of its own, no
server name and no certificate check. With a pool per host name an idle connection can only be
reused by a request to the same name, so each hop is resolved, pinned and verified for the
name it asks for.

The host is looked up, and sent as the TLS server name, in its ASCII (IDNA) form.
httpx's url.host is the Unicode form, and the resolver would re-encode that with
the older IDNA rules, which turn ß into ss: xn--fa-hia.de would be looked up as
fass.de, a different domain.

Handing httpx.AsyncClient a transport also turns off HTTP(S)_PROXY from the
environment: these fetches always go out directly.
"""
import asyncio
import ipaddress
import socket

import httpx

from .errors import Refused

_NAT64 = ipaddress.ip_network("64:ff9b::/96")

# IANA has handed out only 2000::/3 as global unicast. Everything else (::/96, ::ffff:0:0:0/96,
# fec0::/10, 5f00::/16, ...) is not a public internet address, whether or not this Python knows it.
_GLOBAL_UNICAST_V6 = ipaddress.ip_network("2000::/3")

# Listed on top of ipaddress.is_global so the answer does not change with the Python version.
_BLOCKED = tuple(
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
        "172.16.0.0/12", "192.0.0.0/24", "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15",
        "224.0.0.0/4", "240.0.0.0/4",
        "::/128", "::1/128", "100::/64", "2001::/32", "2001:20::/28", "2002::/16",
        "3fff::/20", "fc00::/7", "fe80::/10", "ff00::/8",
    )
)

# Redirects a caller's client may follow. Each hop is a fresh lookup, a fresh connect and a pool of
# its own, so the chain is bounded here rather than left to httpx's default of 20.
MAX_REDIRECTS = 10

# While other checked addresses are still untried, one silent address (a broken IPv6 route drops
# packets) may hold the connect for this long. The caller's own connect timeout bounds the total.
_ATTEMPT_SECONDS = 5.0


def is_blocked(ip) -> bool:
    """True unless ip is a public unicast address."""
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in _NAT64:  # an IPv4 address behind a NAT64 gateway: judge the IPv4 address
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        elif ip not in _GLOBAL_UNICAST_V6:
            return True
    return not ip.is_global or ip.is_multicast or any(ip in net for net in _BLOCKED)


async def _resolve_public(host: str, port: int) -> list[str]:
    """Every address host resolves to, or Refused if any of them is not public."""
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise httpx.ConnectError(f"cannot resolve {host}: {e}") from e
    except UnicodeError as e:  # an empty or overlong label: no such name can exist
        raise Refused("bad_url", f"{host!r} is not a host name: {e}") from e
    addresses: list[str] = []
    for *_, sockaddr in infos:
        address = sockaddr[0]
        if is_blocked(ipaddress.ip_address(address.split("%")[0])):
            raise Refused("private_address", "Refusing to fetch a URL that resolves to a non-public address")
        if address not in addresses:
            addresses.append(address)
    return addresses


class PublicOnlyTransport(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        # One pool per (scheme, host name, port), made on first use. A pool never serves another
        # host name, so a connection verified for one name cannot carry a request for another.
        self._pools: dict[tuple[str, str, int], httpx.AsyncHTTPTransport] = {}

    def _pool(self, scheme: str, host: str, port: int) -> httpx.AsyncHTTPTransport:
        key = (scheme, host.lower(), port)
        if key not in self._pools:
            self._pools[key] = httpx.AsyncHTTPTransport()
        return self._pools[key]

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        host = url.raw_host.decode("ascii")  # the IDNA form; url.host is the Unicode form
        port = url.port or (443 if url.scheme == "https" else 80)
        addresses = await _resolve_public(host, port)
        pool = self._pool(url.scheme, host, port)
        addresses.sort(key=lambda a: ":" in a)  # IPv4 first (stable): a dead IPv6 route costs nothing
        extensions = dict(request.extensions)
        if url.scheme == "https":
            extensions["sni_hostname"] = host  # certificate is checked against the name, not the IP
        timeouts = dict(extensions.get("timeout") or {})
        now = asyncio.get_running_loop().time
        deadline = None if timeouts.get("connect") is None else now() + timeouts["connect"]
        error: httpx.ConnectError | httpx.ConnectTimeout | None = None
        for position, address in enumerate(addresses):  # the first may be unreachable or silent
            budget = None if deadline is None else deadline - now()
            if position < len(addresses) - 1:  # others still to try: this one may not use it all
                budget = _ATTEMPT_SECONDS if budget is None else min(budget, _ATTEMPT_SECONDS)
            if error is not None and budget is not None and budget <= 0:
                break
            pinned = httpx.Request(
                request.method,
                url.copy_with(host=address),
                headers=request.headers,  # keeps the original Host header
                stream=request.stream,
                extensions={**extensions, "timeout": {**timeouts, "connect": budget}},
            )
            try:
                return await pool.handle_async_request(pinned)
            except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                error = e
        raise error or httpx.ConnectError(f"no address for {host}")

    async def aclose(self) -> None:
        pools, self._pools = list(self._pools.values()), {}
        for pool in pools:
            await pool.aclose()
