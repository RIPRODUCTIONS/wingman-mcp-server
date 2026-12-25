"""What scrape and seo-audit read from a page, and how much of it they are willing to read."""

import asyncio
import gzip
import socket
import threading
import tracemalloc
import unittest
import zlib
from unittest import mock

import httpx

from services import netguard, scraper, seo
from services.fetch import fetch as fetch_page
from test_ssrf import FakeNet

FETCHERS = {"scrape": scraper.scrape, "seo-audit": seo.audit}
IP = "93.184.216.34"
SNOW, CAFE = "\u26c4".encode(), "Caf\u00e9".encode("latin-1")
PAGE = """<html><head><title>T</title><script type="application/ld+json">{"a": 1}</script></head><body>
<header><h1>Top</h1></header><nav><a href="/nav">nav</a></nav>
<a href="http://[bad">broken</a><img src="http://[bad" alt="x"><img src="i.png" alt="y"><a href="next">next</a>
</body></html>"""


def _html(content, **headers):
    # As a stream: given as content=, httpx would decompress it here, before the server under test sees it.
    stream = httpx.ByteStream(content) if isinstance(content, bytes) else None
    return lambda request: httpx.Response(
        200, headers={"content-type": "text/html", **headers}, request=request,
        **({"stream": stream} if stream else {"content": content}))


def net(**pages):
    return FakeNet(dns={host: [IP] for host in pages}, pages=pages)


class Reading(unittest.IsolatedAsyncioTestCase):
    async def test_one_malformed_link_does_not_fail_the_page(self):
        with net(**{"a.example": _html(PAGE.encode())}):
            page = await scraper.scrape("https://a.example/", ["links", "images"])
            audit = await seo.audit("https://a.example/")
        self.assertEqual([link["href"] for link in page["links"]], ["https://a.example/nav", "https://a.example/next"])
        self.assertEqual([image["src"] for image in page["images"]], ["https://a.example/i.png"])
        self.assertEqual(audit["metadata"]["internal_links_count"], 2)

    async def test_asking_for_text_does_not_empty_the_other_fields(self):
        fields = ["links", "headings", "structured_data"]
        with net(**{"a.example": _html(PAGE.encode())}):
            alone = await scraper.scrape("https://a.example/", fields)
            with_text = await scraper.scrape("https://a.example/", [*fields, "text"])
        self.assertEqual(alone["structured_data"], [{"a": 1}])
        self.assertEqual({f: with_text[f] for f in fields}, {f: alone[f] for f in fields})
        self.assertEqual(with_text["text"], "T broken next")  # control: text is still cleaned

    async def test_links_belong_to_the_site_the_redirect_ended_on(self):
        moved = lambda request: httpx.Response(  # noqa: E731
            301, headers={"location": "https://www.a.example/shop/"}, request=request)
        with net(**{"a.example": moved, "www.a.example": _html(PAGE.encode())}):
            page = await scraper.scrape("https://a.example/", ["links"])
            audit = await seo.audit("https://a.example/")
        self.assertEqual(page["links"][1]["href"], "https://www.a.example/shop/next")
        self.assertEqual(audit["metadata"]["internal_links_count"], 2)
        self.assertEqual(audit["metadata"]["external_links_count"], 0)
        self.assertNotIn("no_internal_links", [issue["code"] for issue in audit["issues"]])

    async def test_a_compressed_page_in_another_charset_is_read(self):
        body = gzip.compress("<html><head><title>caf\u00e9</title></head></html>".encode("latin-1"))
        page = _html(body, **{"content-type": "text/html; charset=latin-1", "content-encoding": "gzip"})
        with net(**{"a.example": page}):
            self.assertEqual((await scraper.scrape("https://a.example/"))["title"], "caf\u00e9")

    async def test_a_charset_meant_for_host_names_is_read_as_utf_8(self):
        for charset in ("punycode", "PUNYCODE", "idna", "no-such-charset"):
            for kind in ("text/html", "text/plain"):
                page = _html("<title>caf\u00e9</title>".encode(), **{"content-type": f"{kind}; charset={charset}"})
                with self.subTest(charset, kind=kind), net(**{"a.example": page}):
                    result = await scraper.scrape("https://a.example/")
                    self.assertIn("caf\u00e9", result.get("title") or result["raw_text"])

    async def test_a_header_that_is_not_ascii_does_not_refuse_the_page(self):
        """wordpress.org sends `x-olaf: \u26c4`."""
        for name, fetch in FETCHERS.items():
            for value in ("\u26c4".encode(), "Caf\u00e9".encode("latin-1")):
                def page(request, value=value):
                    headers = [(b"content-type", b"text/html"), (b"x-olaf", value), (b"set-cookie", b"city=" + value)]
                    return httpx.Response(200, headers=headers, stream=httpx.ByteStream(PAGE.encode()), request=request)

                with self.subTest(name, value=value), net(**{"a.example": page}):
                    result = await fetch("https://a.example/")
                    self.assertEqual(result.get("title") or result["metadata"]["title"], "T")

    async def test_a_redirect_to_an_address_that_is_not_ascii_is_followed(self):
        def page(request):
            if request.url.path == "/":
                return httpx.Response(302, headers=[(b"location", "/plain?q=caf\u00e9".encode())], request=request)
            return _html(PAGE.encode())(request)

        for name, fetch in FETCHERS.items():
            with self.subTest(name), net(**{"a.example": page}):
                self.assertEqual((await fetch("https://a.example/"))["url"], "https://a.example/plain?q=caf%C3%A9")

    async def test_a_content_encoding_that_is_no_compression_is_ignored(self):
        for label in ("UTF-8", "none", "identity"):
            with self.subTest(label), net(**{"a.example": _html(PAGE.encode(), **{"content-encoding": label})}):
                self.assertEqual((await scraper.scrape("https://a.example/"))["title"], "T")

    async def test_a_fault_in_handling_the_answer_is_not_blamed_on_the_url(self):
        def broken(request):
            raise ValueError("something of ours")

        for name, fetch in FETCHERS.items():
            with self.subTest(name), net(**{"a.example": broken}), self.assertRaises(RuntimeError) as caught:
                await fetch("https://a.example/")
            self.assertEqual(caught.exception.code, "site_failed")


class HeadersOnTheWire(unittest.IsolatedAsyncioTestCase):
    """The other tests hand httpx finished responses. Here a local server sends raw bytes, so httpx's own parser reads them."""

    READ = {
        "plain (control)": [(b"X-A", b"a")],
        "utf-8": [(b"X-A", SNOW)],
        "latin-1": [(b"X-A", CAFE)],
        "both": [(b"X-A", SNOW), (b"X-B", CAFE)],
        "every high byte": [(b"X-A", bytes(range(0x80, 0x100)))],
        "empty": [(b"X-A", b"")],
        "very long": [(b"X-A", SNOW * 20_000)],
        "repeated": [(b"Set-Cookie", b"c%d=" % i + SNOW) for i in range(50)],
        "repeated, one empty": [(b"X-A", CAFE), (b"X-A", b""), (b"X-A", SNOW)],
        "file name": [(b"Content-Disposition", b'inline; filename="' + CAFE + b'.html"')],
    }

    def setUp(self):
        self.reply = b""
        server = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{server.getsockname()[1]}/"
        thread = threading.Thread(target=self.serve, args=(server,))
        thread.start()

        def stop():
            self.reply = None
            socket.create_connection(server.getsockname()).close()  # wakes accept()
            thread.join(10)
            server.close()

        self.addCleanup(stop)
        # The server is on loopback, which the guard rightly refuses: let it through for this class only.
        allow = mock.patch.object(netguard, "is_blocked", return_value=False)
        allow.start()
        self.addCleanup(allow.stop)

    def serve(self, server):
        while True:
            connection, _ = server.accept()
            with connection:
                if self.reply is None:
                    return
                try:
                    asked = b""
                    while b"\r\n\r\n" not in asked and (part := connection.recv(65536)):
                        asked += part
                    connection.sendall(self.page() if asked.startswith(b"GET /moved") else self.reply)
                except OSError:  # the client gave up first, as it does on headers without end
                    pass

    @staticmethod
    def page(headers=(), status=b"200 OK", body=PAGE.encode()):
        lines = [(b"Content-Type", b"text/html"), (b"Content-Length", b"%d" % len(body)), (b"Connection", b"close"), *headers]
        return b"HTTP/1.1 " + status + b"\r\n" + b"".join(b"%s: %s\r\n" % line for line in lines) + b"\r\n" + body

    async def test_any_header_a_server_sends_is_read_and_kept(self):
        for name, headers in self.READ.items():
            self.reply = self.page(headers)
            with self.subTest(name):
                got = (await fetch_page(self.url, {})).headers.raw
                names = {n.lower() for n, _ in headers}
                self.assertEqual([(n.lower(), v) for n, v in got if n.lower() in names], [(n.lower(), v) for n, v in headers])
                self.assertEqual((await scraper.scrape(self.url))["title"], "T")
                self.assertEqual((await seo.audit(self.url))["metadata"]["title"], "T")

    async def test_a_redirect_is_followed_in_either_encoding(self):
        for encoding in ("utf-8", "latin-1"):
            self.reply = self.page([(b"Location", "/moved?q=caf\u00e9".encode(encoding))], b"302 Found", b"")
            for name, fetch in FETCHERS.items():
                with self.subTest(name, encoding=encoding):
                    self.assertEqual((await fetch(self.url))["url"], self.url + "moved?q=caf%C3%A9")

    async def test_headers_without_end_are_the_sites_fault(self):
        self.reply = self.page([(b"X-A", b"a" * 500_000)])
        for name, fetch in FETCHERS.items():
            with self.subTest(name), self.assertRaises(RuntimeError) as caught:
                await fetch(self.url)
            self.assertEqual(caught.exception.code, "site_failed")


class Limits(unittest.IsolatedAsyncioTestCase):
    async def test_an_endless_page_is_cut_off(self):
        for name, fetch in FETCHERS.items():
            sent = 0

            async def endless():
                nonlocal sent
                while sent < 40_000_000:  # so that a server without a limit fails here instead of hanging
                    sent += 1_000_000
                    yield b"x" * 1_000_000

            with self.subTest(name), net(**{"a.example": _html(endless(), **{"content-type": "text/plain"})}):
                with self.assertRaisesRegex(ValueError, "more than 5000000 bytes"):
                    await fetch("https://a.example/")
                self.assertLessEqual(sent, 6_000_000)

    async def test_a_small_compressed_reply_cannot_fill_the_memory(self):
        """Checked by what was allocated: the size check alone came after a whole chunk had expanded."""
        once = gzip.compress(b"x" * 60_000_000)
        bombs = {"gzip": once, "deflate": zlib.compress(b"x" * 60_000_000), "gzip, gzip": gzip.compress(once)}
        for name, fetch in FETCHERS.items():
            for encoding, body in bombs.items():
                page = _html(body, **{"content-encoding": encoding})
                with self.subTest(name, encoding=encoding), net(**{"a.example": page}):
                    tracemalloc.start()
                    try:
                        with self.assertRaises((ValueError, RuntimeError)):
                            await fetch("https://a.example/")
                        self.assertLess(tracemalloc.get_traced_memory()[1], 20_000_000)
                    finally:
                        tracemalloc.stop()

    async def test_the_body_of_a_redirect_is_limited_too(self):
        """httpx reads it on its own, before following."""
        def redirect(content, **headers):
            return lambda request: httpx.Response(
                302, headers={"location": "https://b.example/", **headers}, stream=httpx.ByteStream(content), request=request)

        big = {"plain": redirect(b"x" * 6_000_000),
               "gzip": redirect(gzip.compress(b"x" * 60_000_000), **{"content-encoding": "gzip"})}
        for name, fetch in FETCHERS.items():
            for kind, hop in big.items():
                with self.subTest(name, kind=kind), net(**{"a.example": hop, "b.example": _html(b"<p>end")}):
                    with self.assertRaisesRegex(ValueError, "more than 5000000 bytes"):
                        await fetch("https://a.example/")

    async def test_every_form_of_deflate_is_read(self):
        page = b"<html><head><title>T</title></head></html>"
        bare = zlib.compressobj(wbits=-zlib.MAX_WBITS)
        for body in (zlib.compress(page), bare.compress(page) + bare.flush()):
            with net(**{"a.example": _html(body, **{"content-encoding": "deflate"})}):
                self.assertEqual((await scraper.scrape("https://a.example/"))["title"], "T")

    async def test_a_page_that_drips_is_given_up(self):
        async def drip():
            for _ in range(40):
                await asyncio.sleep(0.05)
                yield b"x"

        for name, fetch in FETCHERS.items():
            with self.subTest(name), net(**{"a.example": _html(drip())}):
                with mock.patch("services.fetch.TOTAL_SECONDS", 0.2), self.assertRaisesRegex(RuntimeError, "timed out"):
                    await fetch("https://a.example/")


if __name__ == "__main__":
    unittest.main()
