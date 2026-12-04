"""scrape and seo-audit fetch a URL the caller chose, so they must refuse private ones.

The server often sits next to things only it can reach: loopback services, the
cloud metadata address, the LAN. These tests drive the real scraper.scrape and
seo.audit and fail if either one reaches such an address, directly, through DNS,
or through a redirect.

Two controls sit beside every refusal: a public address that must still be
fetched, and a public redirect that must still be followed. A guard that refused
everything would pass the refusals alone.
"""

import asyncio
import http.server
import ipaddress
import socket
import threading
import unittest
from unittest import mock

import httpcore
import httpx

from services import scraper, seo

_real_getaddrinfo = socket.getaddrinfo  # FakeNet replaces socket.getaddrinfo, so keep the real one

FETCHERS = {"scrape": scraper.scrape, "seo-audit": seo.audit}


def _page(title):
    html = f"<html><head><title>{title}</title></head><body><h1>{title}</h1></body></html>"
    return lambda request: httpx.Response(
        200, headers={"content-type": "text/html"}, content=html.encode(), request=request
    )


def _redirect(location):
    return lambda request: httpx.Response(
        302, headers={"location": location}, content=b"", request=request
    )


def _title(result):
    return result.get("title") or result["metadata"]["title"]


class FakeNet:
    """Stands in for DNS and for the wire, and records what was actually connected to.

    dns:   host name -> one answer (list of IPs) or a list of answers, one per lookup
    pages: Host header, as sent -> handler(request) -> Response
    down:  address -> the connect error raised when it is dialled (httpx.ConnectTimeout for a
           silent one, httpx.ConnectError for a refusal)
    hold:  a silent address keeps the caller waiting for the whole connect timeout it was given,
           as a dropped SYN does on the real wire
    """

    def __init__(self, dns=None, pages=None, down=None, hold=False):
        self.dns = {k: [v] if v and isinstance(v[0], str) else list(v) for k, v in (dns or {}).items()}
        self.pages = pages or {}
        self.down = down or {}
        self.hold = hold
        self.lookups = []  # the name exactly as the resolver is handed it
        self.attempts = []  # (address dialled, connect timeout it was given), failed ones included
        self.connected = []  # (host the socket goes to, Host header, TLS server name)

    def getaddrinfo(self, host, port, *args, **kwargs):
        host = host.encode("idna").decode("ascii")  # what socket.getaddrinfo does with a str host
        self.lookups.append(host)
        answers = self.dns.get(host)
        if answers is not None:
            ips = answers.pop(0) if len(answers) > 1 else answers[0]
            return [
                (socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
                for ip in ips
            ]
        # Numeric hosts (including 127.1 and 2130706433) go to the real resolver; names never do.
        return _real_getaddrinfo(host, port, type=socket.SOCK_STREAM, flags=socket.AI_NUMERICHOST)

    async def answer(self, request):
        connect = (request.extensions.get("timeout") or {}).get("connect")
        self.attempts.append((request.url.host, connect))
        if request.url.host in self.down:
            if self.hold:
                await asyncio.sleep(connect)
            raise self.down[request.url.host]("no answer from " + request.url.host)
        host_header = request.headers["host"]
        self.connected.append((request.url.host, host_header, request.extensions.get("sni_hostname")))
        handler = self.pages.get(host_header) or _page("REACHED " + host_header)
        return handler(request)

    def __enter__(self):
        async def on_the_wire(_transport, request):
            return await self.answer(request)

        self._patches = [
            mock.patch("socket.getaddrinfo", self.getaddrinfo),
            mock.patch.object(httpx.AsyncHTTPTransport, "handle_async_request", on_the_wire),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in self._patches:
            p.stop()


class LoopbackService(unittest.IsolatedAsyncioTestCase):
    """The reported defect, with nothing mocked: a service bound to 127.0.0.1 only."""

    def setUp(self):
        class Internal(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = b"<html><head><title>INTERNAL-ONLY-MARKER</title></head><body><h1>x</h1></body></html>"
                self.send_response(200)
                self.send_header("content-type", "text/html")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Internal)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    async def test_loopback_service_is_refused(self):
        for name, fetch in FETCHERS.items():
            with self.subTest(name), self.assertRaises(ValueError):
                await fetch(f"http://127.0.0.1:{self.port}/")

    async def test_localhost_by_name_is_refused(self):
        for name, fetch in FETCHERS.items():
            with self.subTest(name), self.assertRaises(ValueError):
                await fetch(f"http://localhost:{self.port}/")


class AddressLiterals(unittest.IsolatedAsyncioTestCase):
    BLOCKED = (
        "127.0.0.1", "127.1", "2130706433", "0x7f.0.0.1",   # loopback, short and numeric spellings
        "10.1.2.3", "172.16.0.5", "172.31.255.254", "192.168.0.1",   # RFC 1918
        "169.254.169.254", "100.100.100.200",   # cloud metadata (link-local, CGNAT)
        "100.64.0.1", "0.0.0.0", "198.18.0.1", "224.0.0.1",
        "[::1]", "[::]", "[fe80::1]", "[fd00:ec2::254]", "[ff02::1]",
        "[::ffff:127.0.0.1]", "[::ffff:10.0.0.1]",   # IPv4 inside IPv6
        "[64:ff9b::7f00:1]", "[64:ff9b::a9fe:a9fe]",   # NAT64 of 127.0.0.1 and of 169.254.169.254
        "[2002:7f00:1::]", "[2001:0:4136:e378:8000:63bf:3fff:fdd2]",   # 6to4, Teredo
        "[::7f00:1]", "[::a9fe:a9fe]",   # IPv4-compatible (::/96) of 127.0.0.1 and 169.254.169.254
        "[::ffff:0:7f00:1]", "[::ffff:0:a9fe:a9fe]",   # IPv4-translated (::ffff:0:0:0/96) of the same
        "[fec0::1]", "[5f00::1]", "[100:0:0:1::1]", "[64:ff9b:1::7f00:1]",   # site-local, SRv6, dummy, local NAT64
        "192.88.99.1", "[2001:20::1]",   # 6to4 relay anycast, ORCHIDv2
    )
    PUBLIC = ("93.184.216.34", "1.1.1.1", "[2606:4700:4700::1111]", "[64:ff9b::101:101]")

    async def test_private_addresses_are_refused_before_any_connection(self):
        for name, fetch in FETCHERS.items():
            for host in self.BLOCKED:
                with self.subTest(fetcher=name, host=host):
                    with FakeNet() as net, self.assertRaises(ValueError):
                        await fetch(f"http://{host}/")
                    self.assertEqual(net.connected, [])

    async def test_public_addresses_are_still_fetched(self):
        for name, fetch in FETCHERS.items():
            for host in self.PUBLIC:
                with self.subTest(fetcher=name, host=host):
                    with FakeNet(pages={host: _page("PUBLIC")}) as net:
                        result = await fetch(f"http://{host}/")
                    self.assertEqual(_title(result), "PUBLIC")
                    self.assertEqual(len(net.connected), 1)


class HostNames(unittest.IsolatedAsyncioTestCase):
    async def test_name_that_resolves_to_a_private_address_is_refused(self):
        for name, fetch in FETCHERS.items():
            with self.subTest(name):
                with FakeNet(dns={"internal.example": ["10.0.0.5"]}) as net, self.assertRaises(ValueError):
                    await fetch("http://internal.example/")
                self.assertEqual(net.connected, [])

    async def test_one_private_answer_among_public_ones_refuses_the_name(self):
        for name, fetch in FETCHERS.items():
            with self.subTest(name):
                with FakeNet(dns={"mixed.example": ["93.184.216.34", "10.0.0.5"]}) as net, self.assertRaises(ValueError):
                    await fetch("http://mixed.example/")
                self.assertEqual(net.connected, [])

    async def test_public_name_is_fetched_at_the_address_that_was_checked(self):
        for name, fetch in FETCHERS.items():
            with self.subTest(name):
                with FakeNet(
                    dns={"public.example": ["93.184.216.34"]}, pages={"public.example": _page("PUBLIC")}
                ) as net:
                    result = await fetch("http://public.example/")
                self.assertEqual(_title(result), "PUBLIC")
                self.assertEqual(net.connected, [("93.184.216.34", "public.example", None)])

    async def test_https_keeps_the_host_name_for_the_certificate_check(self):
        for name, fetch in FETCHERS.items():
            with self.subTest(name):
                with FakeNet(
                    dns={"public.example": ["93.184.216.34"]}, pages={"public.example": _page("PUBLIC")}
                ) as net:
                    await fetch("https://public.example/")
                self.assertEqual(net.connected, [("93.184.216.34", "public.example", "public.example")])

    async def test_a_second_dns_answer_cannot_swap_in_a_private_address(self):
        """DNS rebinding: public on the check, loopback on the connect. One lookup, pinned."""
        for name, fetch in FETCHERS.items():
            with self.subTest(name):
                with FakeNet(
                    dns={"rebind.example": [["93.184.216.34"], ["127.0.0.1"]]},
                    pages={"rebind.example": _page("PUBLIC")},
                ) as net:
                    result = await fetch("http://rebind.example/")
                self.assertEqual(_title(result), "PUBLIC")
                self.assertEqual(net.lookups, ["rebind.example"])
                self.assertEqual(net.connected, [("93.184.216.34", "rebind.example", None)])


class InternationalNames(unittest.IsolatedAsyncioTestCase):
    async def test_an_idna_name_is_looked_up_and_verified_under_its_ascii_form(self):
        """xn--fa-hia.de is faß.de, a different domain from fass.de (what the older IDNA rules make of ß).

        FakeNet.getaddrinfo re-encodes a str host the way the real resolver does, so a lookup of the
        Unicode form shows up in net.lookups as fass.de.
        """
        for name, fetch in FETCHERS.items():
            for spelling in ("xn--fa-hia.de", "faß.de"):
                with self.subTest(fetcher=name, spelling=spelling):
                    with FakeNet(
                        dns={"xn--fa-hia.de": ["144.76.59.138"], "fass.de": ["78.46.121.40"]},
                        pages={"xn--fa-hia.de": _page("SHARP S")},
                    ) as net:
                        result = await fetch(f"https://{spelling}/")
                    self.assertEqual(_title(result), "SHARP S")
                    self.assertEqual(net.lookups, ["xn--fa-hia.de"])
                    self.assertEqual(
                        net.connected, [("144.76.59.138", "xn--fa-hia.de", "xn--fa-hia.de")]
                    )


class ConnectFallback(unittest.IsolatedAsyncioTestCase):
    """The address that was checked first may be unreachable, or silent. The next one must still be tried."""

    PAIR = ("93.184.216.34", "1.1.1.1")

    async def test_a_silent_address_does_not_stop_the_next_one_being_tried(self):
        for name, fetch in FETCHERS.items():
            with self.subTest(name):
                with FakeNet(
                    dns={"flaky.example": self.PAIR},
                    pages={"flaky.example": _page("SECOND")},
                    down={self.PAIR[0]: httpx.ConnectTimeout},
                ) as net:
                    result = await fetch("http://flaky.example/")
                self.assertEqual(_title(result), "SECOND")
                self.assertEqual([a for a, _ in net.attempts], list(self.PAIR))
                self.assertEqual(net.connected, [("1.1.1.1", "flaky.example", None)])

    async def test_a_refused_address_does_not_stop_the_next_one_being_tried(self):
        for name, fetch in FETCHERS.items():
            with self.subTest(name):
                with FakeNet(
                    dns={"flaky.example": self.PAIR},
                    pages={"flaky.example": _page("SECOND")},
                    down={self.PAIR[0]: httpx.ConnectError},
                ) as net:
                    result = await fetch("http://flaky.example/")
                self.assertEqual(_title(result), "SECOND")
                self.assertEqual([a for a, _ in net.attempts], list(self.PAIR))

    async def test_a_silent_address_cannot_use_the_whole_connect_timeout_while_others_wait(self):
        """The services pass timeout=20.0. A first address may hold the connect for 5 s, the last gets the rest."""
        for name, fetch in FETCHERS.items():
            with self.subTest(name):
                with FakeNet(
                    dns={"flaky.example": self.PAIR},
                    down={self.PAIR[0]: httpx.ConnectTimeout},
                ) as net:
                    await fetch("http://flaky.example/")
                first, last = net.attempts[0][1], net.attempts[-1][1]
                self.assertLessEqual(first, 5.0)
                self.assertGreater(first, 0)
                self.assertGreater(last, 15.0)
                self.assertLessEqual(last, 20.0)

    async def test_a_single_address_keeps_the_callers_whole_connect_timeout(self):
        for name, fetch in FETCHERS.items():
            with self.subTest(name):
                with FakeNet(dns={"solo.example": ["93.184.216.34"]}) as net:
                    await fetch("http://solo.example/")
                self.assertGreater(net.attempts[0][1], 15.0)

    async def test_every_address_silent_is_the_same_timeout_the_caller_always_got(self):
        for name, fetch in FETCHERS.items():
            with self.subTest(name):
                with FakeNet(
                    dns={"dead.example": self.PAIR}, down={a: httpx.ConnectTimeout for a in self.PAIR}
                ) as net, self.assertRaises(RuntimeError) as caught:
                    await fetch("http://dead.example/")
                self.assertIn("timed out", str(caught.exception))
                self.assertEqual([a for a, _ in net.attempts], list(self.PAIR))

    async def test_all_attempts_together_stay_inside_the_callers_connect_timeout(self):
        """Silent addresses each wait out their budget. Four of them must not add up to more than the caller's."""
        from services import netguard

        addresses = ["93.184.216.34", "1.1.1.1", "8.8.8.8", "9.9.9.9"]
        request = httpx.Request(
            "GET", "http://dead.example/", extensions={"timeout": {"connect": 0.12, "read": 1.0, "write": 1.0, "pool": 1.0}}
        )
        with mock.patch.object(netguard, "_ATTEMPT_SECONDS", 0.05), FakeNet(
            dns={"dead.example": addresses}, down={a: httpx.ConnectTimeout for a in addresses}, hold=True
        ) as net, self.assertRaises(httpx.ConnectTimeout):
            await netguard.PublicOnlyTransport().handle_async_request(request)
        budgets = [budget for _, budget in net.attempts]
        self.assertLessEqual(max(budgets), 0.05)
        self.assertLessEqual(sum(budgets), 0.12 + 1e-6)  # each wait lasted its whole budget, so this is the time spent

    async def test_ipv4_is_tried_before_ipv6(self):
        """A broken IPv6 route is the usual silent address. Trying IPv4 first means nobody waits for it."""
        v6, v4 = "2606:4700:4700::1111", "93.184.216.34"
        for name, fetch in FETCHERS.items():
            with self.subTest(name, case="both work"):
                with FakeNet(dns={"dual.example": [v6, v4]}) as net:
                    await fetch("http://dual.example/")
                self.assertEqual([a for a, _ in net.attempts], [v4])
            with self.subTest(name, case="IPv4 down"):
                with FakeNet(dns={"dual.example": [v6, v4]}, down={v4: httpx.ConnectError}) as net:
                    await fetch("http://dual.example/")
                self.assertEqual([a for a, _ in net.attempts], [v4, v6])
                self.assertEqual(net.connected[0][0], v6)


class Redirects(unittest.IsolatedAsyncioTestCase):
    def net(self, location):
        return FakeNet(
            dns={
                "public.example": ["93.184.216.34"],
                "other.example": ["1.1.1.1"],
                "internal.example": ["10.0.0.5"],
            },
            pages={"public.example": _redirect(location), "other.example": _page("OTHER")},
        )

    async def test_redirect_to_loopback_is_refused(self):
        for name, fetch in FETCHERS.items():
            with self.subTest(name):
                with self.net("http://127.0.0.1:8080/admin") as net, self.assertRaises(ValueError):
                    await fetch("http://public.example/")
                self.assertEqual([c[1] for c in net.connected], ["public.example"])

    async def test_redirect_to_the_metadata_address_is_refused(self):
        for name, fetch in FETCHERS.items():
            with self.subTest(name):
                with self.net("http://169.254.169.254/latest/meta-data/") as net, self.assertRaises(ValueError):
                    await fetch("http://public.example/")
                self.assertEqual([c[1] for c in net.connected], ["public.example"])

    async def test_redirect_to_a_name_that_resolves_privately_is_refused(self):
        for name, fetch in FETCHERS.items():
            with self.subTest(name):
                with self.net("http://internal.example/") as net, self.assertRaises(ValueError):
                    await fetch("http://public.example/")
                self.assertEqual([c[1] for c in net.connected], ["public.example"])

    async def test_redirect_to_another_public_site_is_followed(self):
        for name, fetch in FETCHERS.items():
            with self.subTest(name):
                with self.net("http://other.example/page") as net:
                    result = await fetch("http://public.example/")
                self.assertEqual(_title(result), "OTHER")
                self.assertEqual(result["url"], "http://other.example/page")  # not the pinned IP
                self.assertEqual(len(net.connected), 2)

    async def test_every_redirect_hop_is_fetched_at_its_own_checked_address(self):
        for name, fetch in FETCHERS.items():
            with self.subTest(name):
                with self.net("http://other.example/page") as net:
                    await fetch("http://public.example/")
                self.assertEqual(
                    net.connected,
                    [("93.184.216.34", "public.example", None), ("1.1.1.1", "other.example", None)],
                )


def _serialize(response):
    """An httpx.Response as the bytes an HTTP/1.1 server puts on the wire."""
    lines = [f"HTTP/1.1 {response.status_code} {response.reason_phrase}".encode()]
    headers = list(response.headers.raw)
    if not any(k.lower() == b"content-length" for k, _ in headers):
        headers.append((b"content-length", str(len(response.content)).encode()))
    lines += [k + b": " + v for k, v in headers]
    return b"\r\n".join(lines) + b"\r\n\r\n" + response.content


class _WireStream(httpcore.AsyncNetworkStream):
    """One connection. The fake server answers every request written to it, keep-alive, by Host header."""

    def __init__(self, wire, connection, address, server_name=None):
        self.wire, self.connection, self.address, self.server_name = wire, connection, address, server_name
        self._written = self._unread = b""

    async def write(self, buffer, timeout=None):
        self._written += buffer  # h11 writes the head and then an empty end-of-message
        if b"\r\n\r\n" not in self._written:
            return
        head, self._written = self._written.split(b"\r\n\r\n", 1)  # requests here are bodiless GETs
        request_line, *header_lines = head.decode("latin-1").split("\r\n")
        method, target, _ = request_line.split(" ")
        headers = dict(line.split(": ", 1) for line in header_lines)
        host_header = {k.lower(): v for k, v in headers.items()}["host"]
        self.wire.served.append((self.connection, self.address, self.server_name, host_header))
        scheme = "http" if self.server_name is None else "https"
        request = httpx.Request(method, f"{scheme}://{host_header}{target}", headers=headers)
        handler = self.wire.pages.get(host_header) or _page("REACHED " + host_header)
        self._unread += _serialize(handler(request))

    async def read(self, max_bytes, timeout=None):
        chunk, self._unread = self._unread[:max_bytes], self._unread[max_bytes:]
        return chunk

    async def aclose(self):
        self.wire.closed.add(self.connection)

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        self.wire.handshakes.append((self.address, server_hostname))
        valid_for = self.wire.certs.get(self.address)  # no entry: a certificate for any name
        if valid_for is not None and server_hostname not in valid_for:
            raise httpcore.ConnectError(
                f"[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: Hostname mismatch, "
                f"certificate is not valid for '{server_hostname}'"
            )
        return _WireStream(self.wire, self.connection, self.address, server_name=server_hostname)

    def get_extra_info(self, info):
        return None


class _WireBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, wire):
        self.wire = wire

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.wire.dialled.append((host, port))
        return _WireStream(self.wire, len(self.wire.dialled), host)

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise NotImplementedError

    async def sleep(self, seconds):
        await asyncio.sleep(seconds)


class FakeWire(FakeNet):
    """DNS, and the network below httpx's own connection pool, which is left real.

    FakeNet replaces AsyncHTTPTransport.handle_async_request, so a request never reaches httpcore's
    pool and nothing that depends on how the pool keeps connections can show up. FakeWire fakes only
    the network backend httpcore opens connections with, so the pool, its keep-alive reuse and the
    TLS server name it hands to start_tls are the real ones.

    certs:     address -> the host names its certificate is valid for (start_tls raises for any other
               name, as a failed certificate check does); an address with no entry accepts any name
    dialled:   (address, port) of every TCP connection opened
    handshakes: (address, TLS server name) of every start_tls
    served:    (connection number, address, TLS server name of that connection, Host header) of every
               request answered; a connection that carries a request for a name it was not opened and
               verified for shows up here with the two names different
    closed:    the connection numbers that were closed
    """

    def __init__(self, dns=None, pages=None, certs=None):
        super().__init__(dns=dns, pages=pages)
        self.certs = certs or {}
        self.dialled, self.handshakes, self.served, self.closed = [], [], [], set()

    def __enter__(self):
        backend, original = _WireBackend(self), httpcore.AsyncConnectionPool.__init__

        def with_the_fake_network(pool, *args, **kwargs):
            original(pool, *args, **{**kwargs, "network_backend": backend})

        self._patches = [
            mock.patch("socket.getaddrinfo", self.getaddrinfo),
            mock.patch.object(httpcore.AsyncConnectionPool, "__init__", with_the_fake_network),
        ]
        for p in self._patches:
            p.start()
        return self


def _hopper(hosts, last):
    """Page for every name in hosts: /n redirects to the next name, round and round, until /last."""

    def page(request):
        n = int(request.url.path.strip("/") or 0)
        if n >= last:
            return _page("END")(request)
        return _redirect(f"https://{hosts[(n + 1) % len(hosts)]}/{n + 1}")(request)

    return page


class RedirectsThroughTheRealPool(unittest.IsolatedAsyncioTestCase):
    """A hop to another host name is fetched over a connection of its own, verified for that name.

    httpcore keeps idle connections by the address they were opened to. Two names behind one address
    (a CDN, a shared host) therefore share a connection unless the transport keeps them apart: the
    second name would get no handshake, no server name and no certificate check.
    FakeNet cannot see this and Redirects.net() puts the second name on another address, which is
    why every test there passed on a head that had the defect.
    """

    SHARED = "93.184.216.34"  # a.example and b.example are both served from here

    def wire(self, certs=None, **pages):
        s = self.SHARED
        return FakeWire(
            dns={
                "a.example": [s], "b.example": [s], "c.example": ["1.1.1.1"],
                "own.example": ["9.9.9.9"], "internal.example": ["10.0.0.5"],
                "mixed.example": [s, "10.0.0.5"],
            },
            pages={"a.example": _redirect("https://b.example/"), "b.example": _page("B"), **pages},
            certs=certs,
        )

    async def test_a_redirect_to_another_name_at_the_same_address_is_verified_under_its_own_name(self):
        s = self.SHARED
        for name, fetch in FETCHERS.items():
            with self.subTest(name):
                with self.wire() as wire:
                    result = await fetch("https://a.example/")
                self.assertEqual(_title(result), "B")
                self.assertEqual(wire.handshakes, [(s, "a.example"), (s, "b.example")])
                self.assertEqual(
                    [(address, server_name, host) for _, address, server_name, host in wire.served],
                    [(s, "a.example", "a.example"), (s, "b.example", "b.example")],
                )
                self.assertEqual(len({connection for connection, *_ in wire.served}), 2)

    async def test_a_redirect_to_a_name_the_certificate_does_not_cover_is_refused(self):
        """The same server, same address, certificate for a.example only: b.example must not be served."""
        s = self.SHARED
        cases = {
            "same address as the first host": ({s: {"a.example"}}, {}),
            "an address of its own (control: never depended on the pool)": (
                {s: {"a.example"}, "9.9.9.9": {"other.example"}},
                {"a.example": _redirect("https://own.example/"), "own.example": _page("OWN")},
            ),
        }
        for label, (certs, pages) in cases.items():
            for name, fetch in FETCHERS.items():
                with self.subTest(label, fetcher=name):
                    with self.wire(certs=certs, **pages) as wire, self.assertRaises(RuntimeError) as caught:
                        await fetch("https://a.example/")
                    self.assertIn("CERTIFICATE_VERIFY_FAILED", str(caught.exception))
                    self.assertEqual([host for *_, host in wire.served], ["a.example"])

    async def test_a_redirect_within_one_host_still_reuses_its_connection(self):
        """Control: keeping hosts apart must not cost the keep-alive a host's own redirects use."""
        def page(request):
            return _redirect("/next")(request) if request.url.path == "/" else _page("NEXT")(request)

        for name, fetch in FETCHERS.items():
            with self.subTest(name):
                with self.wire(**{"a.example": page}) as wire:
                    result = await fetch("https://a.example/")
                self.assertEqual(_title(result), "NEXT")
                self.assertEqual(wire.handshakes, [(self.SHARED, "a.example")])
                self.assertEqual({connection for connection, *_ in wire.served}, {1})
                self.assertEqual(len(wire.served), 2)

    async def test_a_redirect_to_a_private_address_is_refused_while_the_first_connection_is_open(self):
        """A control that passes on fa2a316 too: the guard already ran on every hop. This keeps it so through the real pool."""
        s = self.SHARED
        targets = (
            "http://127.0.0.1:8080/admin", "http://169.254.169.254/latest/meta-data/", "http://[::1]/",
            "http://[::ffff:10.0.0.1]/", "https://internal.example/", "https://mixed.example/",
        )
        for location in targets:
            for name, fetch in FETCHERS.items():
                with self.subTest(location, fetcher=name):
                    with self.wire(**{"a.example": _redirect(location)}) as wire, self.assertRaises(ValueError):
                        await fetch("https://a.example/")
                    self.assertEqual(wire.dialled, [(s, 443)])  # only the first host was ever dialled
                    self.assertEqual([host for *_, host in wire.served], ["a.example"])

    async def test_a_private_address_is_refused_on_a_later_hop_too(self):
        """Also a control: passes on fa2a316, where both hops share one connection."""
        s = self.SHARED
        for name, fetch in FETCHERS.items():
            with self.subTest(name):
                with self.wire(**{"b.example": _redirect("http://10.0.0.5/")}) as wire, self.assertRaises(ValueError):
                    await fetch("https://a.example/")  # a.example -> b.example (same address) -> 10.0.0.5
                self.assertEqual({address for address, _ in wire.dialled}, {s})  # 10.0.0.5 was never dialled
                self.assertEqual([host for *_, host in wire.served], ["a.example", "b.example"])

    async def test_a_chain_inside_the_cap_is_followed(self):
        hosts = ("a.example", "b.example", "c.example")
        for name, fetch in FETCHERS.items():
            with self.subTest(name):
                with self.wire(**{h: _hopper(hosts, 5) for h in hosts}) as wire:
                    result = await fetch("https://a.example/0")
                self.assertEqual(_title(result), "END")
                self.assertEqual(len(wire.served), 6)  # the request and five redirects

    async def test_a_redirect_loop_is_cut_off_at_the_cap(self):
        """At most 10 redirects are followed, then the same RuntimeError the callers map to 503.

        Left to httpx's default a loop ran 20 hops and raised httpx.TooManyRedirects, which neither
        service caught, so it came back as a 500 with a stack trace in the log.
        """
        for hosts in (("a.example",), ("a.example", "b.example", "c.example")):
            for name, fetch in FETCHERS.items():
                with self.subTest(hosts=len(hosts), fetcher=name):
                    pages = {h: _hopper(hosts, 10**6) for h in hosts}
                    with self.wire(**pages) as wire, self.assertRaises(Exception) as caught:
                        await fetch("https://a.example/0")
                    self.assertLessEqual(len(wire.served), 10 + 1)  # the request and ten redirects
                    self.assertGreater(len(wire.served), 5)  # a cap, not a refusal to follow any
                    self.assertIsInstance(caught.exception, RuntimeError)
                    self.assertIn("redirects", str(caught.exception))

    async def test_closing_the_client_closes_every_connection_it_opened(self):
        """A control on the per-host pools: each has to be closed, not only the last one made."""
        for name, fetch in FETCHERS.items():
            with self.subTest(name):
                with self.wire() as wire:
                    await fetch("https://a.example/")
                self.assertEqual(wire.closed, set(range(1, len(wire.dialled) + 1)))


class AddressTable(unittest.TestCase):
    """The same classification, without a fetch around it, for the spellings a URL cannot carry."""

    def test_classification(self):
        from services import netguard

        blocked = [
            "::ffff:7f00:1", "64:ff9b::a00:1", "2001:db8::1", "fc00::1", "198.51.100.1", "240.0.0.1",
            # IPv4-compatible and IPv4-translated: the IPv4 address inside is not judged, the range is refused
            "::7f00:1", "::a9fe:a9fe", "::808:808", "::ffff:0:7f00:1", "::ffff:0:808:808",
            "fec0::1", "feff::1", "5f00::1", "100:0:0:1::1", "64:ff9b:1::1", "3fff::1",
            "192.88.99.1", "192.88.99.255", "2001:20::1", "2001:2f:ffff::1",
        ]
        public = [
            "8.8.8.8", "2001:4860:4860::8888", "64:ff9b::808:808", "2606:4700:4700::1111",
            # special-purpose ranges IANA marks globally reachable (anycast services): left to ipaddress.is_global
            "192.31.196.1", "192.52.193.1", "192.175.48.1", "2001:1::1", "2001:3::1", "2001:4:112::1", "2620:4f:8000::1",
        ]
        for text in blocked:
            with self.subTest(blocked=text):
                self.assertTrue(netguard.is_blocked(ipaddress.ip_address(text)))
        for text in public:
            with self.subTest(public=text):
                self.assertFalse(netguard.is_blocked(ipaddress.ip_address(text)))


if __name__ == "__main__":
    unittest.main()
