"""One caller cannot take the whole server: every limit, asked for over real connections to a real started server."""

import asyncio
import concurrent.futures
import contextlib
import http.client
import http.server
import json
import socket
import threading
import time
import unittest
from unittest import mock

from eth_account import Account
from x402 import x402ClientSync
from x402.http.utils import decode_payment_required_header, encode_payment_signature_header
from x402.mechanisms.evm.exact import register_exact_evm_client

from app_under_test import StubFacilitator, serve, start

CHAT = {"messages": [{"role": "user", "content": "hi"}]}
CALLS = {
    "/api/chat": CHAT,
    "/api/generate-content": {"type": "email", "topic": "bread"},
    "/api/generate-image": {"prompt": "a red bicycle"},
    "/api/scrape": {"url": "https://a.example"},
    "/api/seo-audit": {"url": "https://a.example"},
}


class Backend:
    """A model and image service on a real port, that answers a job only when it is let go."""

    def __init__(self, test_case):
        self.asked, self.go = [], threading.Event()
        backend = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                backend.asked.append((self.path, body))
                backend.go.wait(20)
                self.answer({"choices": [{"message": {"content": "hello"}}]} if "chat" in self.path else {"prompt_id": "job-1"})

            def do_GET(self):
                self.answer({})  # the image is not ready yet

            def answer(self, body):
                data = json.dumps(body).encode()
                with contextlib.suppress(OSError):
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        test_case.addCleanup(self.httpd.server_close)
        test_case.addCleanup(self.httpd.shutdown)
        test_case.addCleanup(self.go.set)


class Limits(unittest.TestCase):
    def begin(self, **settings):
        self.server, _ = start(self, self.facilitator, **{"REQUIRE_PAYMENT": "false", **settings})
        self.backend = Backend(self)
        for name in ("LITELLM_URL", "OLLAMA_URL", "COMFYUI_URL"):
            patch = mock.patch.object(self.server.config, name, self.backend.url)
            patch.start()
            self.addCleanup(patch.stop)
        self.port = serve(self, self.server)
        self.pool = concurrent.futures.ThreadPoolExecutor(20)
        self.addCleanup(self.pool.shutdown)
        self.addCleanup(self.backend.go.set)

    def setUp(self):
        self.facilitator = StubFacilitator()

    def post(self, path="/api/chat", body=CHAT, caller="203.0.113.1", raw=None, payment=None):
        """(status, answer, headers). uvicorn takes the caller's address from a proxy on this machine."""
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        with contextlib.closing(connection):
            data = raw if raw is not None else json.dumps(body).encode()
            headers = {"Content-Type": "application/json", "X-Forwarded-For": caller}
            connection.request("POST", path, data, headers | ({"PAYMENT-SIGNATURE": payment} if payment else {}))
            response = connection.getresponse()
            return response.status, json.loads(response.read()), response.headers

    def running(self, count, **call):
        """Starts calls and returns them when all of them are at work."""
        before = len(self.backend.asked)
        started = [self.pool.submit(self.post, **call) for _ in range(count)]
        self.wait_for(lambda: len(self.backend.asked) == before + count)
        return started

    def wait_for(self, condition):
        deadline = time.monotonic() + 10
        while not condition():
            self.assertLess(time.monotonic(), deadline, "waited 10 seconds in vain")
            time.sleep(0.01)

    def test_one_caller_has_a_few_calls_at_once_and_leaves_room_for_others(self):
        self.begin(MAX_CALLS="5", MAX_CALLS_PER_CALLER="2")
        first = self.running(2)
        for path, body in CALLS.items():  # whatever the tool
            with self.subTest(path):
                status, answer, headers = self.post(path, body)
                self.assertEqual((status, answer["error_code"], headers["Retry-After"]), (429, "too_many_calls", "5"))
                self.assertIn("2 calls from your address are already running", answer["error"])
        self.assertEqual(len(self.backend.asked), 2)  # nothing of the refused calls ran
        other = self.running(1, caller="203.0.113.2")  # control: another caller is served
        self.backend.go.set()
        self.assertEqual([call.result()[0] for call in first + other], [200] * 3)
        self.assertEqual(self.post()[0], 200)  # and so is the first one again

    def test_all_callers_together_have_a_limit_too(self):
        self.begin(MAX_CALLS="3", MAX_CALLS_PER_CALLER="2")
        first = self.running(2) + self.running(1, caller="203.0.113.2")
        status, answer, _ = self.post(caller="203.0.113.3")
        self.assertEqual((status, answer["error_code"]), (429, "too_many_calls"))
        self.assertIn("runs 3 calls at once", answer["error"])
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        connection.request("GET", "/health")
        self.assertEqual(connection.getresponse().status, 200)  # what costs nothing is not limited
        connection.close()
        self.backend.go.set()
        self.assertEqual([call.result()[0] for call in first], [200] * 3)
        self.assertEqual(self.post(caller="203.0.113.3")[0], 200)

    def test_every_tool_takes_a_turn(self):
        self.begin(MAX_CALLS="1", MAX_CALLS_PER_CALLER="1")
        go = threading.Event()

        async def page(**_):
            self.backend.asked.append("a page")
            while not go.is_set():
                await asyncio.sleep(0.01)
            return {}

        with mock.patch.object(self.server.scraper, "scrape", page), mock.patch.object(self.server.seo, "audit", page), \
                mock.patch.object(self.server.image_gen, "IMAGE_SECONDS", 0):
            for path, body in CALLS.items():
                with self.subTest(path):
                    go.clear(), self.backend.go.clear()
                    call = self.running(1, path=path, body=body)[0]
                    self.assertEqual(self.post(caller="203.0.113.9")[0], 429)
                    go.set(), self.backend.go.set()
                    self.assertNotEqual(call.result()[0], 429)

    def test_a_turn_comes_back_after_every_kind_of_end(self):
        self.begin(MAX_CALLS="1", MAX_CALLS_PER_CALLER="1")
        self.backend.go.set()
        for name, call in {
            "an answer": {}, "not valid": {"body": {}}, "no JSON": {"raw": b"{"}, "refused": {"body": {**CHAT, "model": "x"}},
        }.items():
            with self.subTest(name):
                self.assertNotEqual(self.post(**call)[0], 429)
                self.assertEqual(self.post()[0], 200)
        with mock.patch.object(self.server.llm_service, "chat", side_effect=KeyError("ours")):
            self.assertEqual(self.post()[0], 500)
        self.assertEqual(self.post()[0], 200)
        # A caller who hangs up: the turn is over when the work is.
        self.backend.go.clear()
        with socket.create_connection(("127.0.0.1", self.port)) as gone:
            data = json.dumps(CHAT).encode()
            gone.sendall(b"POST /api/chat HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                         b"Content-Length: %d\r\n\r\n%s" % (len(data), data))
            asked = len(self.backend.asked)
            self.wait_for(lambda: len(self.backend.asked) > asked or self.server.calls._running)
        self.backend.go.set()
        self.wait_for(lambda: not self.server.calls._running)
        self.assertEqual(self.post()[0], 200)

    def test_a_body_that_does_not_arrive_takes_no_turn_and_is_given_up(self):
        self.begin(MAX_CALLS="1", MAX_CALLS_PER_CALLER="1")
        self.backend.go.set()
        with mock.patch("mcp_server.limits.BODY_SECONDS", 1.0), \
                socket.create_connection(("127.0.0.1", self.port), timeout=10) as slow:
            slow.sendall(b"POST /api/chat HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: 50\r\n\r\n{")
            self.assertEqual(self.post()[0], 200)  # meanwhile
            self.assertIn(b" 408 ", slow.recv(200))

    def test_a_request_that_is_too_large_is_refused_with_a_sentence(self):
        self.begin()
        self.backend.go.set()
        most = 64_000 + 12 * 32_000
        for size in (most + 1, 3 * most):
            with self.subTest(size):
                status, answer, _ = self.post("/api/scrape", raw=b" " * size)
                self.assertEqual((status, answer["error_code"]), (413, "body_too_large"))
                self.assertIn(f"larger than {most} bytes", answer["error"])
        self.assertEqual(self.post("/api/scrape", raw=b" " * most)[0], 422)  # control: read, and found not to be a call
        # Without a length in advance, as a stream of chunks
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        connection.request("POST", "/api/scrape", iter([b" " * 100_000] * 5), {"Content-Type": "application/json"}, encode_chunked=True)
        self.assertEqual(connection.getresponse().status, 413)
        connection.close()

    def test_a_chat_has_a_longest_size(self):
        self.begin(MAX_CHAT_CHARACTERS="1000")
        self.backend.go.set()
        frame = len(json.dumps([{"role": "user", "content": ""}]))
        for text, status in (("x" * (1000 - frame), 200), ("x" * (1001 - frame), 413), ("\U0001f600" * (1000 - frame), 200)):
            with self.subTest(length=len(text)):
                answer = self.post(body={"messages": [{"role": "user", "content": text}]})
                self.assertEqual(answer[0], status)
        many = self.post(body={"messages": [{"role": "user", "content": ""}] * 100})
        self.assertEqual(many[0], 413)  # many short ones count as well
        self.assertIn("this server takes 1000", many[1]["error"])
        self.assertEqual(len(self.backend.asked), 2)

    def test_a_deeply_nested_body_is_an_ordinary_refusal(self):
        self.begin()
        self.backend.go.set()
        for depth in (500, 5_000, 100_000):
            raw = b'{"messages": [{"role": "user", "content": ' + b"[" * depth + b"]" * depth + b"}]}"
            with self.subTest(depth):
                self.assertIn(self.post(raw=raw)[0], (200, 400, 413, 422))
        self.assertEqual(self.post()[0], 200)

    def test_only_the_owners_models_are_used(self):
        self.begin(CHAT_MODELS="qwen3:4b, other/mistral:7b", DEFAULT_LLM_MODEL="llama3.1:8b")
        self.backend.go.set()
        for named, used in ((None, "llama3.1-8b"), ("", "llama3.1-8b"), ("llama3.1:8b", "llama3.1-8b"), ("llama3.1-8b", "llama3.1-8b"),
                            ("ollama/qwen3:4b", "qwen3-4b"), ("mistral:7b", "mistral-7b")):
            with self.subTest(named):
                self.assertEqual(self.post(body={**CHAT, "model": named})[0], 200)
                self.assertEqual(self.backend.asked[-1][1]["model"], used)
        asked = len(self.backend.asked)
        for named in ("llama3.1:70b", "gpt-9", "qwen3", "LLAMA3.1:8B", "../llama3.1:8b "):
            with self.subTest(named):
                status, answer, _ = self.post(body={**CHAT, "model": named})
                self.assertEqual(status, 400)
                self.assertIn("use one of: llama3.1:8b, qwen3:4b, other/mistral:7b.", answer["error"])
        self.assertEqual(len(self.backend.asked), asked)

    def test_an_image_given_up_does_not_stay_in_the_queue(self):
        self.begin()
        self.backend.go.set()
        with mock.patch.object(self.server.image_gen, "IMAGE_SECONDS", 0):
            self.assertEqual(self.post("/api/generate-image", {"prompt": "x"})[0], 503)
        self.assertEqual([path for path, _ in self.backend.asked], ["/prompt", "/queue"])
        self.assertEqual(self.backend.asked[-1][1], {"delete": ["job-1"]})

    def test_a_refused_call_is_refused_before_its_payment_is_looked_at(self):
        self.begin(REQUIRE_PAYMENT="true", MAX_CALLS="1", MAX_CALLS_PER_CALLER="1")
        self.backend.go.set()
        status, _, headers = self.post()
        self.assertEqual(status, 402)
        buyer = register_exact_evm_client(x402ClientSync(), Account.create())
        signed = buyer.create_payment_payload(decode_payment_required_header(headers["PAYMENT-REQUIRED"]))
        payment = encode_payment_signature_header(signed)
        self.assertIsNone(self.server.calls.begin("someone"))  # a call that takes a while
        status, answer, _ = self.post(payment=payment)
        self.assertEqual(status, 429)
        self.assertIn("Nothing was charged", answer["error"])
        self.assertEqual((self.facilitator.verified, self.facilitator.settled), ([], []))
        self.server.calls.end("someone")
        self.assertEqual(self.post(payment=payment)[0], 200)  # the same payment is still good, and is taken once
        self.assertEqual((len(self.facilitator.verified), len(self.facilitator.settled)), (1, 1))

    def test_who_counts_as_one_caller(self):
        self.begin()
        for one, other, same in (
            ("203.0.113.1", "203.0.113.2", False), ("::ffff:203.0.113.1", "203.0.113.1", True),
            ("2001:db8:1:2::1", "2001:db8:1:2:ffff::9", True), ("2001:db8:1:2::1", "2001:db8:1:3::1", False), (None, "", True),
        ):
            with self.subTest(one=one, other=other):
                self.assertEqual(self.server.caller(one) == self.server.caller(other), same)


if __name__ == "__main__":
    unittest.main()
