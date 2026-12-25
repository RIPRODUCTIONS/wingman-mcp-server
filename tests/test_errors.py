"""When a call fails the caller gets a plain sentence, and the detail is in the log only."""

import re
import sys
import unittest
from pathlib import Path
from unittest import mock

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from app_under_test import StubFacilitator, start  # noqa: E402

SECRET = "internal-host.lan:4000 key=UPSTREAM-SECRET"
BODIES = {
    "/api/generate-image": {"prompt": "a red bicycle"},
    "/api/chat": {"messages": [{"role": "user", "content": "hi"}]},
    "/api/scrape": {"url": "https://a.example"},
    "/api/seo-audit": {"url": "https://a.example"},
    "/api/generate-content": {"type": "email", "topic": "bread"},
}


class Failures(unittest.TestCase):
    def setUp(self):
        self.server, self.client = start(self, StubFacilitator(), REQUIRE_PAYMENT="false")

    def upstream(self, handler):
        """Every outside call of every service is answered by handler(request)."""
        async def on_the_wire(_transport, request):
            await request.aread()
            return handler(request)

        for patch in (
            mock.patch.object(httpx.AsyncHTTPTransport, "handle_async_request", on_the_wire),
            mock.patch("socket.getaddrinfo", lambda host, port, *a, **k: [(2, 1, 6, "", ("93.184.216.34", port))]),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def call(self, path, body=None):
        with self.assertLogs("mcp_server", "INFO") as logs:
            response = self.client.post(path, json=body or BODIES[path])
        return response, "\n".join(logs.output)

    def test_no_exception_text_reaches_the_caller_and_all_of_it_reaches_the_log(self):
        targets = {
            "/api/generate-image": (self.server.image_gen, "generate_image", (RuntimeError, KeyError)),
            "/api/chat": (self.server.llm_service, "chat", (RuntimeError, KeyError)),
            "/api/scrape": (self.server.scraper, "scrape", (ValueError, RuntimeError, KeyError)),
            "/api/seo-audit": (self.server.seo, "audit", (ValueError, RuntimeError, KeyError)),
            "/api/generate-content": (self.server.content_service, "generate", (ValueError, RuntimeError, KeyError)),
        }
        status = {ValueError: 400, RuntimeError: 503, KeyError: 500}
        for path, (module, name, kinds) in targets.items():
            for kind in kinds:
                with self.subTest(path, kind=kind.__name__):
                    with mock.patch.object(module, name, mock.AsyncMock(side_effect=kind(SECRET))):
                        response, logged = self.call(path)
                    self.assertEqual(response.status_code, status[kind])
                    self.assertNotIn("SECRET", response.text)
                    self.assertTrue(response.json()["error"])
                    self.assertIn(SECRET, logged)

    def test_a_mistake_of_ours_in_the_worker_can_be_found_with_the_log(self):
        self.upstream(lambda request: httpx.Response(200, html="<p>x", request=request))
        for path in ("/api/scrape", "/api/seo-audit"):
            module = self.server.scraper if path == "/api/scrape" else self.server.seo
            with self.subTest(path), mock.patch.object(module, "_READER", "tests.stand_ins:our_mistake"):
                response, logged = self.call(path)
                self.assertEqual((response.status_code, response.json()), (500, {"error": "Internal error"}))
                self.assertIn("KeyError: 'ours'", logged)
                self.assertRegex(logged, r'stand_ins\.py", line \d+, in our_mistake')

    def test_backends_that_are_down_are_not_located_for_the_caller(self):
        for path in ("/api/generate-image", "/api/chat", "/api/generate-content"):
            with self.subTest(path):
                response, logged = self.call(path)
                self.assertEqual(response.status_code, 503)
                self.assertIn("not reachable", response.json()["error"])
                self.assertNotIn("127.0.0.1", response.text)
                self.assertIn("127.0.0.1", logged)

    def test_an_upstream_error_page_is_not_passed_on(self):
        self.upstream(lambda request: httpx.Response(401, text=SECRET, request=request))
        for path in ("/api/generate-image", "/api/chat", "/api/generate-content"):
            with self.subTest(path):
                response, logged = self.call(path)
                self.assertEqual(response.status_code, 503)
                self.assertNotIn("SECRET", response.text)
                self.assertIn(SECRET, logged)

    def test_a_model_or_message_the_backend_refuses_is_named_as_the_thing_to_check(self):
        self.upstream(lambda request: httpx.Response(404, text=SECRET, request=request))
        response, _ = self.call("/api/chat")
        self.assertIn("`model`", response.json()["error"])
        self.assertNotIn("SECRET", response.text)

    def test_a_broken_connection_is_a_503_not_an_internal_error(self):
        def broken(request):
            raise httpx.ReadError(SECRET, request=request)

        self.upstream(broken)
        for path in BODIES:
            with self.subTest(path):
                response, logged = self.call(path)
                self.assertEqual(response.status_code, 503)
                self.assertNotIn("SECRET", response.text)
                self.assertIn(SECRET, logged)

    def test_an_unreadable_model_answer_is_not_blamed_on_the_caller(self):
        self.upstream(lambda request: httpx.Response(200, text="<html>", request=request))
        for path in ("/api/chat", "/api/generate-content", "/api/generate-image"):
            with self.subTest(path):
                self.assertEqual(self.call(path)[0].status_code, 503)

    def test_a_model_answer_that_cannot_be_decompressed_is_a_503(self):
        def garbled(request):
            return httpx.Response(200, headers={"content-encoding": "gzip"}, stream=httpx.ByteStream(b"no"), request=request)

        self.upstream(garbled)
        self.assertEqual(self.call("/api/chat")[0].status_code, 503)

    def test_a_refused_request_says_every_value_that_works(self):
        content, scraper = self.server.content_service, self.server.scraper
        email = BODIES["/api/generate-content"]
        for path, body, allowed in (
            ("/api/generate-content", {**email, "type": "poem"}, content._TYPE_CONFIG),
            ("/api/generate-content", {**email, "length": "huge"}, content._VALID_LENGTHS),
            ("/api/scrape", {"url": "https://a.example", "extract_fields": ["colour"]}, scraper._ALLOWED_FIELDS),
        ):
            with self.subTest(body=body):
                response, _ = self.call(path, body)
                self.assertEqual(response.status_code, 400)
                named = set(re.findall(r"\w+", response.json()["error"]))
                self.assertLessEqual(set(allowed), named)

    def test_a_url_that_cannot_be_fetched_is_a_400_that_says_so(self):
        for url in ("ftp://a.example/", "http://a.example:99999/", "http://[bad/", "https:///path", f"http://{'a' * 70}.example/"):
            for path in ("/api/scrape", "/api/seo-audit"):
                with self.subTest(path, url=url):
                    response, _ = self.call(path, {"url": url})
                    self.assertEqual(response.status_code, 400)
                    self.assertIn("http:// or https://", response.json()["error"])

    def test_a_request_that_cannot_be_recorded_is_logged(self):
        with mock.patch.object(self.server.config, "DB_PATH", "/dev/null/requests.db"):
            with self.assertLogs("mcp_server.db", "ERROR") as logs:
                self.server.db.log_request("scrape", 200, "0xpayer", 0.03, 5)
        self.assertIn("0xpayer", logs.output[0])


if __name__ == "__main__":
    unittest.main()
