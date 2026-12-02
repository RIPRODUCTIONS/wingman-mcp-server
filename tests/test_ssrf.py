"""scrape and seo-audit fetch a URL the caller chose, so they must refuse private ones.

The server often sits next to things only it can reach: loopback services, the
cloud metadata address, the LAN. These tests drive the real scraper.scrape and
seo.audit and fail if either one reaches such an address, directly, through DNS,
or through a redirect.

Two controls sit beside every refusal: a public address that must still be
fetched, and a public redirect that must still be followed. A guard that refused
everything would pass the refusals alone.
"""

import http.server
import ipaddress
import socket
import threading
import unittest
from unittest import mock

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
    """

    def __init__(self, dns=None, pages=None):
        self.dns = {k: [v] if v and isinstance(v[0], str) else list(v) for k, v in (dns or {}).items()}
        self.pages = pages or {}
        self.lookups = []
        self.connected = []  # (host the socket goes to, Host header, TLS server name)

    def getaddrinfo(self, host, port, *args, **kwargs):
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

    def answer(self, request):
        host_header = request.headers["host"]
        self.connected.append((request.url.host, host_header, request.extensions.get("sni_hostname")))
        handler = self.pages.get(host_header) or _page("REACHED " + host_header)
        return handler(request)

    def __enter__(self):
        async def on_the_wire(_transport, request):
            return self.answer(request)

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


class AddressTable(unittest.TestCase):
    """The same classification, without a fetch around it, for the spellings a URL cannot carry."""

    def test_classification(self):
        from services import netguard

        blocked = ["::ffff:7f00:1", "64:ff9b::a00:1", "2001:db8::1", "fc00::1", "198.51.100.1", "240.0.0.1"]
        public = ["8.8.8.8", "2001:4860:4860::8888", "64:ff9b::808:808"]
        for text in blocked:
            with self.subTest(blocked=text):
                self.assertTrue(netguard.is_blocked(ipaddress.ip_address(text)))
        for text in public:
            with self.subTest(public=text):
                self.assertFalse(netguard.is_blocked(ipaddress.ip_address(text)))


if __name__ == "__main__":
    unittest.main()
