"""An agent's first session: discover, call, read the 402, pay, get the result.

The payment is signed by the real x402 client with a throwaway key. Only the
facilitator (the service that checks and settles it) is a stub.
"""

import asyncio
import base64
import http.server
import json
import sys
import threading
import unittest
from unittest import mock

import httpx
from eth_account import Account
from fastapi.testclient import TestClient
from x402 import x402ClientSync
from x402.http import HTTPFacilitatorClient
from x402.http.utils import decode_payment_required_header, encode_payment_signature_header
from x402.mechanisms.evm.exact import register_exact_evm_client
from x402.schemas import SettleResponse, VerifyResponse

import config
from app_under_test import PAY_TO, StubFacilitator, start

UNITS = {  # config.PRICES in USDC units (6 decimals)
    "/api/generate-image": "100000",
    "/api/chat": "2000",
    "/api/scrape": "30000",
    "/api/seo-audit": "50000",
    "/api/generate-content": "10000",
}
SEPOLIA = "eip155:84532"
TX = "0x" + "ab" * 32
GOOD = {"url": "https://example.com"}
PAGE = {"url": "https://example.com/", "title": "Example Domain"}


class FirstCall(unittest.TestCase):
    def setUp(self):
        self.facilitator = StubFacilitator()
        self.server, self.client = start(self, self.facilitator)
        self.buyer = Account.create()

    def fetches(self, **behaviour):
        """Replace the scraper's outside fetch; the route, validation and gate stay real."""
        patch = mock.patch.object(self.server.scraper, "scrape", mock.AsyncMock(**behaviour))
        self.addCleanup(patch.stop)
        return patch.start()

    def pay(self, unpaid):
        signer = register_exact_evm_client(x402ClientSync(), self.buyer)
        required = decode_payment_required_header(unpaid.headers["PAYMENT-REQUIRED"])
        return {"PAYMENT-SIGNATURE": encode_payment_signature_header(signer.create_payment_payload(required))}

    def test_every_paid_route_asks_its_published_price_in_the_right_token(self):
        for path, units in UNITS.items():
            with self.subTest(path=path):
                response = self.client.post(path, json={})
                self.assertEqual(response.status_code, 402)
                required = json.loads(base64.b64decode(response.headers["PAYMENT-REQUIRED"]))
                self.assertEqual(required["x402Version"], 2)
                (accepts,) = required["accepts"]
                self.assertEqual(accepts["amount"], units)
                self.assertEqual(accepts["network"], "eip155:84532")
                self.assertEqual(accepts["asset"].lower(), config.USDC_ADDRESSES["base-sepolia"].lower())
                self.assertEqual(accepts["payTo"], PAY_TO)

    def test_a_path_prefix_does_not_open_the_gate(self):
        """uvicorn --root-path /mcp: the router drops the prefix, so the gate must too."""
        fetch = self.fetches(return_value=dict(PAGE))
        behind_prefix = TestClient(self.server.app, root_path="/mcp")
        for path, units in UNITS.items():
            with self.subTest(path=path):
                response = behind_prefix.post("/mcp" + path, json={"url": "https://example.com"})
                self.assertEqual(response.status_code, 402)
                required = json.loads(base64.b64decode(response.headers["PAYMENT-REQUIRED"]))
                self.assertEqual(required["accepts"][0]["amount"], units)
        fetch.assert_not_awaited()
        with mock.patch.object(self.server.config, "REQUIRE_PAYMENT", False):  # control: the route is reachable
            self.assertEqual(behind_prefix.post("/mcp/api/scrape", json={"url": "https://a.example"}).status_code, 200)

    def test_the_402_body_says_what_to_do_next(self):
        body = self.client.post("/api/seo-audit", json={}).json()
        self.assertEqual(body["error_code"], "payment_required")
        self.assertEqual(body["price"], "$0.05")
        self.assertIn("PAYMENT-SIGNATURE", body["next_step"])
        self.assertEqual(body["example_body"], {"url": "https://example.com"})

    def test_a_paid_call_returns_the_result_and_settles_once(self):
        self.fetches(return_value=dict(PAGE))
        body = {"url": "https://example.com"}
        response = self.client.post("/api/scrape", json=body, headers=self.pay(self.client.post("/api/scrape", json=body)))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["title"], "Example Domain")
        self.assertIn("PAYMENT-RESPONSE", response.headers)
        self.assertEqual([r.amount for r in self.facilitator.settled], ["30000"])

    def test_stats_record_the_payer_and_the_amount(self):
        self.fetches(return_value=dict(PAGE))
        unpaid = self.client.post("/api/scrape", json={})
        self.client.post("/api/scrape", json={"url": "https://example.com"}, headers=self.pay(unpaid))
        stats = self.client.get("/stats").json()
        self.assertEqual(stats["paid_requests"], 1)
        self.assertEqual(stats["total_revenue_usd"], 0.03)
        self.assertEqual(stats["recent_requests"][0]["payer"], self.buyer.address)

    def test_a_call_that_fails_is_not_charged(self):
        headers = self.pay(self.client.post("/api/scrape", json={}))
        cases = [
            ({"wrong": 1}, {}, 422),
            ({"url": "ftp://example.com/"}, {"side_effect": ValueError("Only http/https URLs are supported")}, 400),
            ({"url": "https://example.com"}, {"side_effect": RuntimeError("timed out")}, 503),
        ]
        for body, behaviour, status in cases:
            with self.subTest(status=status):
                self.fetches(**behaviour)
                self.assertEqual(self.client.post("/api/scrape", json=body, headers=headers).status_code, status)
        self.assertEqual(len(self.facilitator.verified), 3)  # control: each one did carry a good payment
        self.assertEqual(self.facilitator.settled, [])

    def paid_scrape(self, headers=None):
        """One paid call. Returns the response and the payment header it carried."""
        headers = headers or self.pay(self.client.post("/api/scrape", json={}))
        return self.client.post("/api/scrape", json=GOOD, headers=headers), headers

    def test_a_payment_refused_at_settlement_may_be_signed_again(self):
        self.fetches(return_value=dict(PAGE))
        for reason in ("insufficient_funds", "invalid_exact_evm_insufficient_balance", "invalid_exact_evm_payload_signature"):
            with self.subTest(reason), self.assertLogs("mcp_server.payments", "WARNING"):
                self.facilitator.settle_answer = SettleResponse(
                    success=False, error_reason=reason, error_message="wallet 0xSECRET", transaction="", network=SEPOLIA)
                response, _ = self.paid_scrape()
                body = response.json()
                self.assertEqual((response.status_code, body["error_code"]), (402, "settlement_failed"))
                self.assertEqual(body["reason"], reason)
                self.assertIn("newly signed payment", body["next_step"])
                self.assertNotIn("Example Domain", response.text)
                sent = response.text + base64.b64decode(response.headers["PAYMENT-RESPONSE"]).decode()
                self.assertNotIn("SECRET", sent)

    def test_an_unclear_settlement_never_asks_for_a_second_payment(self):
        self.fetches(return_value=dict(PAGE))
        answers = {
            "timeout": httpx.ReadTimeout(""),
            "network": httpx.ConnectError("db.internal:5432"),
            "malformed": ValueError("Facilitator settle failed (500): db.internal:5432"),
            "sent, then failed": SettleResponse(
                success=False, error_reason="insufficient_funds", transaction=TX, network=SEPOLIA),
            "nonce used": SettleResponse(
                success=False, error_reason="nonce_already_used", transaction="", network=SEPOLIA),
            "unfamiliar reason": SettleResponse(
                success=False, error_reason="db.internal:5432 broke", transaction="", network=SEPOLIA),
        }
        for name, answer in answers.items():
            with self.subTest(name), self.assertLogs("mcp_server.payments", "WARNING"):
                self.facilitator.settle_answer = answer
                response, _ = self.paid_scrape()
                body = response.json()
                self.assertEqual((response.status_code, body["error_code"]), (502, "settlement_unknown"))
                self.assertIn("Do not sign a new payment", body["next_step"])
                self.assertIn("SAME PAYMENT-SIGNATURE", body["next_step"])
                self.assertNotIn("PAYMENT-REQUIRED", response.headers)  # a client would sign this
                self.assertNotIn("db.internal", response.text)
                self.assertNotIn("Example Domain", response.text)
                self.assertEqual(body.get("transaction"), TX if name == "sent, then failed" else None)

    def test_retrying_an_unclear_payment_that_never_landed_settles_it_once(self):
        self.fetches(return_value=dict(PAGE))
        self.facilitator.settle_answer = httpx.ReadTimeout("")
        with self.assertLogs("mcp_server.payments", "ERROR"):
            _, headers = self.paid_scrape()
        self.facilitator.settle_answer = None
        response, _ = self.paid_scrape(headers)
        self.assertEqual((response.status_code, response.json()["title"]), (200, "Example Domain"))
        self.assertEqual(len(self.facilitator.settled), 1)

    def test_retrying_an_unclear_payment_that_did_land_is_not_told_to_sign_again(self):
        fetch = self.fetches(return_value=dict(PAGE))
        self.facilitator.settle_answer = httpx.ReadTimeout("")
        with self.assertLogs("mcp_server.payments", "ERROR"):
            _, headers = self.paid_scrape()
        refusals = [
            VerifyResponse(is_valid=False, invalid_reason="nonce_already_used"),
            VerifyResponse(is_valid=False, invalid_reason="insufficient_funds"),
            httpx.ReadTimeout(""),
        ]
        for refusal in refusals:
            with self.subTest(refusal=refusal), self.assertLogs("mcp_server.payments", "WARNING"):
                self.facilitator.verify_answer = refusal
                response, _ = self.paid_scrape(headers)
                self.assertEqual((response.status_code, response.json()["error_code"]), (502, "settlement_unknown"))
        self.facilitator.verify_answer = None  # valid again, then refused at settlement: still not "sign again"
        self.facilitator.settle_answer = SettleResponse(
            success=False, error_reason="insufficient_funds", transaction="", network=SEPOLIA)
        response, _ = self.paid_scrape(headers)
        self.assertEqual(response.json()["error_code"], "settlement_unknown")
        self.assertEqual(fetch.await_count, 2)

    def assert_never_asks_to_sign_again(self, response):
        self.assertEqual((response.status_code, response.json()["error_code"]), (502, "settlement_unknown"))
        self.assertNotIn("PAYMENT-REQUIRED", response.headers)

    def test_a_landed_payment_is_recognised_after_a_restart_and_by_a_second_worker(self):
        self.fetches(return_value=dict(PAGE))
        response, headers = self.paid_scrape()
        self.assertEqual(response.status_code, 200)
        first_worker = self.client
        for reason in ("nonce_already_used", "invalid_exact_evm_nonce_already_used", "permit2_invalid_nonce"):
            with self.subTest(reason):
                self.facilitator.used_reason = reason
                # A fresh process: none of the first one's memory, the same chain behind it.
                _, self.client = start(self, self.facilitator)
                self.assertIsNot(self.client.app, first_worker.app)
                with self.assertLogs("mcp_server.payments", "WARNING"):
                    self.assert_never_asks_to_sign_again(self.paid_scrape(headers)[0])
        self.assertEqual(len(self.facilitator.settled), 1)

    def test_other_reasons_that_mention_a_nonce_are_plain_refusals(self):
        self.facilitator.verify_answer = VerifyResponse(
            is_valid=False, invalid_reason="invalid_exact_cardano_payload_nonce_not_on_chain")
        with self.assertLogs("mcp_server.payments", "WARNING"):
            response, _ = self.paid_scrape()
        self.assertEqual((response.status_code, response.json()["error_code"]), (402, "payment_rejected"))

    def hang_up_during(self, step, headers):
        """Start a paid call, drop it once `step` is reached, and let anything already sent land."""
        async def call():
            reached = asyncio.Event()

            async def slow_fetch(**_):
                if step == "handler":
                    reached.set()
                    await asyncio.sleep(60)
                return dict(PAGE)

            async def slow_settle(payload, requirements):
                await StubFacilitator.settle(self.facilitator, payload, requirements)  # it lands
                reached.set()
                await asyncio.sleep(60)

            transport = httpx.ASGITransport(app=self.server.app)
            with mock.patch.object(self.server.scraper, "scrape", slow_fetch), \
                    mock.patch.object(self.facilitator, "settle", slow_settle):
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                    running = asyncio.create_task(client.post("/api/scrape", json=GOOD, headers=headers))
                    await asyncio.wait_for(reached.wait(), 5)
                    running.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await running
        asyncio.run(call())

    def test_a_hang_up_while_settling_never_asks_for_a_second_payment(self):
        headers = self.pay(self.client.post("/api/scrape", json={}))
        self.hang_up_during("settle", headers)
        self.assertEqual(len(self.facilitator.settled), 1)
        # x402 looks at the expiry before the nonce, so a late retry is refused for its age.
        expired = VerifyResponse(is_valid=False, invalid_reason="invalid_exact_evm_payload_authorization_valid_before")
        for answer in (None, expired):
            self.facilitator.verify_answer = answer
            with self.assertLogs("mcp_server.payments", "WARNING"):
                self.assert_never_asks_to_sign_again(self.paid_scrape(headers)[0])

    def test_a_result_lost_after_settling_never_asks_for_a_second_payment(self):
        """The server finished and was paid; the caller was gone. A drained wallet must not read as "sign again"."""
        self.fetches(return_value=dict(PAGE))
        _, headers = self.paid_scrape()
        self.facilitator.verify_answer = VerifyResponse(is_valid=False, invalid_reason="insufficient_funds")
        with self.assertLogs("mcp_server.payments", "WARNING"):
            self.assert_never_asks_to_sign_again(self.paid_scrape(headers)[0])

    def test_a_hang_up_during_the_call_frees_the_payment_and_charges_nothing(self):
        headers = self.pay(self.client.post("/api/scrape", json={}))
        self.hang_up_during("handler", headers)
        self.assertEqual(self.facilitator.settled, [])
        self.fetches(return_value=dict(PAGE))
        self.assertEqual(self.paid_scrape(headers)[0].status_code, 200)

    def test_one_payment_runs_one_call_at_a_time(self):
        headers = self.pay(self.client.post("/api/scrape", json={}))
        payment = json.loads(base64.b64decode(headers["PAYMENT-SIGNATURE"]))
        payment["payload"]["authorization"]["from"] = payment["payload"]["authorization"]["from"].lower()
        payment["payload"]["extra"] = 1
        respelled = {"PAYMENT-SIGNATURE": base64.b64encode(json.dumps(payment).encode()).decode()}

        async def slow_fetch(**_):
            await asyncio.sleep(0.3)
            return dict(PAGE)

        async def six():
            transport = httpx.ASGITransport(app=self.server.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                return await asyncio.gather(*(
                    client.post("/api/scrape", json=GOOD, headers=h) for h in [headers] * 5 + [respelled]))

        fetch = self.fetches(side_effect=slow_fetch)
        responses = asyncio.run(six())
        self.assertEqual(sorted(r.status_code for r in responses), [200] + [409] * 5)
        self.assertEqual(fetch.await_count, 1)
        for response in responses:
            if response.status_code == 409:
                self.assertEqual(response.json()["error_code"], "payment_in_use")
                self.assertNotIn("PAYMENT-REQUIRED", response.headers)

    def test_every_way_out_frees_the_payment(self):
        client = TestClient(self.server.app, raise_server_exceptions=False)
        headers = self.pay(self.client.post("/api/scrape", json={}))
        with self.assertLogs(level="WARNING"):
            self.fetches(side_effect=RuntimeError("timed out"))
            self.assertEqual(client.post("/api/scrape", json=GOOD, headers=headers).status_code, 503)
            self.assertEqual(client.post("/api/scrape", json={"wrong": 1}, headers=headers).status_code, 422)
            with mock.patch.object(self.server, "record", side_effect=KeyError("handler crashed")):
                self.assertEqual(client.post("/api/scrape", json=GOOD, headers=headers).status_code, 500)
            self.facilitator.verify_answer = httpx.ReadTimeout("")
            self.assertEqual(client.post("/api/scrape", json=GOOD, headers=headers).status_code, 503)
            self.facilitator.verify_answer = VerifyResponse(is_valid=False, invalid_reason="insufficient_funds")
            self.assertEqual(client.post("/api/scrape", json=GOOD, headers=headers).status_code, 402)
        self.assertEqual(self.server.app.state.payment_gate._in_flight, set())
        self.facilitator.verify_answer = None
        self.fetches(return_value=dict(PAGE))
        self.assertEqual(client.post("/api/scrape", json=GOOD, headers=headers).status_code, 200)

    def test_the_memory_of_sent_payments_is_capped_and_drops_the_oldest(self):
        self.fetches(return_value=dict(PAGE))
        gate_class = sys.modules["mcp_server.payments"].PaymentGate
        self.assertEqual(gate_class.MAX_SENT, 10_000)
        self.client.post("/api/scrape", json={})
        sent = self.server.app.state.payment_gate._sent
        sent.update((f"payment-{n}", None) for n in range(10_000))
        self.paid_scrape()
        self.assertEqual(len(sent), 10_000)
        self.assertNotIn("payment-0", sent)
        self.assertIn("payment-1", sent)

    def test_a_refused_payment_says_why_and_does_not_run_the_call(self):
        fetch = self.fetches(return_value=dict(PAGE))
        cases = {"insufficient_funds": "insufficient_funds", "db.internal said no": "unspecified"}
        for reason, shown in cases.items():
            with self.subTest(reason), self.assertLogs("mcp_server.payments", "WARNING"):
                self.facilitator.verify_answer = VerifyResponse(is_valid=False, invalid_reason=reason)
                response, _ = self.paid_scrape()
                body = response.json()
                self.assertEqual((response.status_code, body["error_code"]), (402, "payment_rejected"))
                self.assertEqual(body["reason"], shown)
                required = base64.b64decode(response.headers["PAYMENT-REQUIRED"]).decode()
                self.assertEqual(json.loads(required)["accepts"][0]["amount"], "30000")
                self.assertNotIn("db.internal", response.text + required)
        fetch.assert_not_awaited()

    def test_an_unreadable_payment_is_refused_in_json(self):
        v1 = base64.b64encode(json.dumps({"x402Version": 1, "scheme": "exact", "network": "base", "payload": {}}).encode())
        for header in ("not base64!", v1.decode()):
            with self.subTest(header=header):
                response = self.client.post("/api/scrape", json=GOOD, headers={"PAYMENT-SIGNATURE": header})
                self.assertEqual((response.status_code, response.json()["reason"]), (402, "unreadable_payment"))
                self.assertIn("PAYMENT-REQUIRED", response.headers)

    def test_a_check_that_fails_is_a_503_and_charges_nothing(self):
        fetch = self.fetches(return_value=dict(PAGE))
        self.facilitator.verify_answer = ValueError("Facilitator verify failed (500): db.internal:5432")
        with self.assertLogs("mcp_server.payments", "ERROR"):
            response, _ = self.paid_scrape()
        self.assertEqual((response.status_code, response.json()["error_code"]), (503, "payments_unavailable"))
        self.assertIn("Retry-After", response.headers)
        self.assertNotIn("db.internal", response.text)
        fetch.assert_not_awaited()

    def test_stats_count_only_payments_that_settled(self):
        self.fetches(return_value=dict(PAGE))
        self.paid_scrape()
        with self.assertLogs("mcp_server.payments", "WARNING"):
            for answer in (httpx.ReadTimeout(""), SettleResponse(
                    success=False, error_reason="insufficient_funds", transaction="", network=SEPOLIA)):
                self.facilitator.settle_answer = answer
                self.paid_scrape()
        self.facilitator.settle_answer = None
        self.fetches(side_effect=RuntimeError("timed out"))
        self.paid_scrape()
        stats = self.client.get("/stats").json()
        self.assertEqual(stats["total_requests"], 4)
        self.assertEqual((stats["paid_requests"], stats["total_revenue_usd"]), (1, 0.03))
        self.assertEqual([r["status_code"] for r in stats["recent_requests"]], [503, 402, 502, 200])

    def test_a_browser_gets_the_same_402_as_an_agent(self):
        response = self.client.post("/api/scrape", json={}, headers={"Accept": "text/html", "User-Agent": "Mozilla/5.0"})
        self.assertEqual(response.status_code, 402)
        self.assertEqual(response.json()["error_code"], "payment_required")
        self.assertIn("PAYMENT-REQUIRED", response.headers)
        self.assertLess(len(response.content), 2_000)

    def test_every_post_route_is_behind_the_gate(self):
        posts = {r.path for r in self.server.app.routes if "POST" in (getattr(r, "methods", None) or ())}
        self.assertEqual(posts, set(self.server.PAID_ROUTES))

    def test_a_payment_signed_for_a_cheaper_route_is_refused(self):
        fetch = self.fetches(return_value=dict(PAGE))
        headers = self.pay(self.client.post("/api/chat", json={}))
        response = self.client.post("/api/scrape", json={"url": "https://example.com"}, headers=headers)
        self.assertEqual(response.status_code, 402)
        fetch.assert_not_awaited()

    def test_a_bad_body_is_answered_with_what_to_change(self):
        with mock.patch.object(self.server.config, "REQUIRE_PAYMENT", False):
            body = self.client.post("/api/seo-audit", json={"link": "https://example.com"}).json()
        self.assertEqual(body["error_code"], "invalid_request")
        self.assertIn("url: Field required", body["error"])
        self.assertEqual(body["example_body"], {"url": "https://example.com"})
        self.assertEqual(body["detail"][0]["loc"], ["body", "url"])  # FastAPI's own shape is still there

    def test_every_example_body_passes_its_own_validation(self):
        models = {
            "/api/generate-image": self.server.ImageGenRequest,
            "/api/chat": self.server.ChatRequest,
            "/api/scrape": self.server.ScrapeRequest,
            "/api/seo-audit": self.server.SEOAuditRequest,
            "/api/generate-content": self.server.ContentRequest,
        }
        routes = self.server.PAID_ROUTES
        self.assertEqual(set(models), set(routes))
        for path, model in models.items():
            with self.subTest(path=path):
                model(**routes[path].example)
        scrape_fields = set(routes["/api/scrape"].example["extract_fields"])
        self.assertLessEqual(scrape_fields, self.server.scraper._ALLOWED_FIELDS)
        content = sys.modules["mcp_server.services.content"]
        self.assertIn(routes["/api/generate-content"].example["type"], content._TYPE_CONFIG)

    def test_discovery_points_at_the_server_that_was_asked(self):
        body = self.client.get("/.well-known/x402").json()
        self.assertEqual(body["x402_version"], 2)
        paid = {r["path"]: r for r in body["routes"] if r["path"] in UNITS}
        self.assertEqual(set(paid), set(UNITS))
        for path, route in paid.items():
            self.assertEqual(route["resource"], f"http://testserver{path}")

    def test_a_browser_can_read_the_402_and_its_header(self):
        origin = {"Origin": "https://agent.example"}
        response = self.client.post("/api/scrape", json={}, headers=origin)
        self.assertEqual(response.status_code, 402)
        self.assertEqual(response.headers["access-control-allow-origin"], "*")
        self.assertIn("PAYMENT-REQUIRED", response.headers["access-control-expose-headers"])
        preflight = self.client.options("/api/scrape", headers={
            **origin, "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type, payment-signature"})
        self.assertEqual(preflight.status_code, 200)

    def test_the_facilitator_is_asked_once_not_on_every_call(self):
        for _ in range(3):
            self.assertEqual(self.client.post("/api/scrape", json={}).status_code, 402)
        self.assertEqual(self.facilitator.supported_calls, 1)


class FacilitatorTrouble(unittest.TestCase):
    def test_settling_is_given_longer_than_connecting(self):
        """The real client against a facilitator that takes longer to settle than the connect limit allows."""
        class Slow(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                threading.Event().wait(0.6)
                body = json.dumps({"success": True, "transaction": TX, "network": SEPOLIA}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        slow = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Slow)
        slow.handle_error = lambda *_: None  # the control hangs up on it
        self.addCleanup(slow.server_close)
        threading.Thread(target=slow.serve_forever, daemon=True).start()
        self.addCleanup(slow.shutdown)
        start(self, StubFacilitator(), FACILITATOR_URL=f"http://127.0.0.1:{slow.server_port}")
        payments = sys.modules["mcp_server.payments"]
        self.assertGreaterEqual(payments.SETTLE_TIMEOUT_S, 30)

        async def settle(limit):
            with mock.patch.object(payments, "CONNECT_TIMEOUT_S", 0.3), \
                    mock.patch.object(payments, "SETTLE_TIMEOUT_S", limit), \
                    mock.patch.object(payments, "HTTPFacilitatorClient", HTTPFacilitatorClient):
                client = payments.PaymentGate(PAY_TO)._server._facilitator_clients[0]
            async with client:
                try:
                    return await client._settle_http(2, {}, {})
                finally:
                    await client._http_client.aclose()

        self.assertTrue(asyncio.run(settle(5)).success)
        with self.assertRaises(httpx.ReadTimeout):  # control: the limit is the one being used
            asyncio.run(settle(0.2))

    def test_unreachable_keeps_the_gate_shut_and_recovers(self):
        facilitator = StubFacilitator()
        facilitator.reachable = False
        server, client = start(self, facilitator)
        with self.assertLogs("mcp_server.payments", "ERROR"), \
                mock.patch.object(server.scraper, "scrape", mock.AsyncMock()) as fetch:
            response = client.post("/api/scrape", json={"url": "https://example.com"})
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()["error_code"], "payments_unavailable")
            self.assertEqual(response.headers["Retry-After"], "15")
            client.post("/api/scrape", json={})
            fetch.assert_not_awaited()
        self.assertEqual(facilitator.supported_calls, 1)  # the second call did not wait on it again
        facilitator.reachable = True
        server.app.state.payment_gate._retry_at = 0.0
        self.assertEqual(client.post("/api/scrape", json={}).status_code, 402)

    def test_a_facilitator_without_this_network_is_named_as_the_problem(self):
        _, client = start(self, StubFacilitator(networks=("eip155:84532",)), NETWORK="base")
        with self.assertLogs("mcp_server.payments", "ERROR"):
            response = client.post("/api/scrape", json={})
        self.assertEqual(response.status_code, 503)
        self.assertIn("does not support base (eip155:8453)", response.json()["error"])

    def test_mainnet_with_a_facilitator_that_supports_it_asks_for_mainnet_usdc(self):
        _, client = start(self, StubFacilitator(networks=("eip155:8453",)), NETWORK="base")
        response = client.post("/api/scrape", json={})
        self.assertEqual(response.status_code, 402)
        (accepts,) = json.loads(base64.b64decode(response.headers["PAYMENT-REQUIRED"]))["accepts"]
        self.assertEqual(accepts["network"], "eip155:8453")
        self.assertEqual(accepts["asset"].lower(), config.USDC_ADDRESSES["base"].lower())


if __name__ == "__main__":
    unittest.main()
