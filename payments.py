"""
The x402 v2 payment gate, and the one table of paid routes behind it.

An unpaid call is answered 402. The PAYMENT-REQUIRED header (base64 JSON) is what an
x402 client reads and signs; the JSON body says the same thing for an agent reading it.
A call that ends in an error is never settled, so the caller is not charged for it.

The gate fails closed: if the facilitator cannot be reached, or does not support the
configured network, paid routes answer 503 and the handler does not run.

Settling has three outcomes, not two. If the facilitator does not answer clearly, the
transfer may still have landed, so the caller is told exactly that and is never told to
sign a second payment.
"""
import asyncio
import hashlib
import logging
import re
import time
from collections import OrderedDict
from typing import Any, Awaitable, Callable, NamedTuple

import httpx
from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.routing import Match
from x402 import x402ResourceServer
from x402.http import FacilitatorConfig, HTTPFacilitatorClient
from x402.http.constants import PAYMENT_REQUIRED_HEADER, PAYMENT_RESPONSE_HEADER, PAYMENT_SIGNATURE_HEADER
from x402.http.utils import (
    decode_payment_signature_header,
    encode_payment_required_header,
    encode_payment_response_header,
)
from x402.mechanisms.evm.exact import ExactEvmServerScheme
from x402.schemas import PaymentPayload, PaymentRequirements, ResourceConfig, ResourceInfo, SettleResponse

from . import config, db

log = logging.getLogger("mcp_server.payments")

SCHEME = "exact"
CONNECT_TIMEOUT_S = 10.0   # reaching the facilitator, and reading what it supports
SETTLE_TIMEOUT_S = 60.0    # verify and settle: a settle waits for the chain
RETRY_AFTER_S = 15

# config.NETWORK keeps the short names; x402 v2 speaks CAIP-2.
CAIP2 = {"base-sepolia": "eip155:84532", "base": "eip155:8453"}


class PaidRoute(NamedTuple):
    service: str       # key in config.PRICES
    description: str
    example: dict      # a body that passes this route's validation


PAID_ROUTES: dict[str, PaidRoute] = {
    "/api/generate-image": PaidRoute(
        "image_gen", "Flux Schnell image generation via ComfyUI",
        {"prompt": "a red bicycle against a white wall", "width": 1024, "height": 1024}),
    "/api/chat": PaidRoute(
        "chat", "LLM chat completion via Ollama",
        {"messages": [{"role": "user", "content": "Say hello in French"}], "max_tokens": 200}),
    "/api/scrape": PaidRoute(
        "scrape", "Web scraping and data extraction",
        {"url": "https://example.com", "extract_fields": ["title", "text", "links"]}),
    "/api/seo-audit": PaidRoute(
        "seo_audit", "Full SEO audit",
        {"url": "https://example.com"}),
    "/api/generate-content": PaidRoute(
        "content_gen", "AI content generation",
        {"type": "social_caption", "topic": "a neighbourhood bakery opening", "length": "short"}),
}


def network_id() -> str:
    """config.NETWORK as the CAIP-2 id x402 v2 uses."""
    return CAIP2.get(config.NETWORK, config.NETWORK)


def paid_path(request: Request) -> str | None:
    """The PAID_ROUTES key this request will be routed to, or None.

    Asks the router itself. request.url.path still carries the prefix of a server run with
    --root-path, so comparing that let unpaid calls through.
    """
    for route in request.app.routes:
        if route.matches(request.scope)[0] is Match.FULL:
            path = getattr(route, "path", None)
            return path if path in PAID_ROUTES else None
    return None


def _reason_code(reason: str | None) -> str:
    """A facilitator's reason if it is a plain code such as insufficient_funds, never its free text."""
    return reason if reason and re.fullmatch(r"[a-z0-9_]{1,80}", reason) else "unspecified"


# Reasons that mean the payment was turned down before anything was sent to the chain.
_REFUSED_REASONS = {
    "insufficient_funds",
    "insufficient_balance",
    "invalid_exact_evm_insufficient_balance",  # what x402.org answers for an empty wallet
    "network_mismatch",
    "unsupported_scheme",
}


# x402's codes for an authorization the chain has already used: the money may have moved. Exact
# matches, because other codes that mention a nonce are about a payment that never went out.
_USED_REASONS = {
    "nonce_already_used",
    "invalid_exact_evm_nonce_already_used",
    "permit2_invalid_nonce",
}


def _authorization(payment: PaymentPayload) -> dict:
    """The signed transfer inside an EVM payment, or {} if there is none to identify it by."""
    signed = payment.payload.get("authorization") or payment.payload.get("permit2Authorization")
    return signed if isinstance(signed, dict) and signed.get("from") and signed.get("nonce") else {}


def _refused_outright(result: SettleResponse) -> bool:
    reason = _reason_code(result.error_reason)
    if result.transaction or reason in _USED_REASONS:
        return False
    return reason in _REFUSED_REASONS or reason.startswith("invalid_exact_evm_payload_")


def record(request: Request, service: str, status: int, duration_ms: int, error: str | None = None) -> None:
    """Log a finished call. A good paid call waits for its settlement, so /stats counts money that arrived."""
    if status < 400 and getattr(request.state, "payment_verified", False):
        request.state.awaiting_settlement = (service, status, duration_ms)
    else:
        db.log_request(service, status, None, None, duration_ms, error)


class PaymentGate:
    """One x402 resource server for the life of the app, connected to its facilitator on first use."""

    MAX_SENT = 10_000

    def __init__(self, pay_to: str, facilitator: Any = None):
        if facilitator is None:
            facilitator = HTTPFacilitatorClient(FacilitatorConfig(
                url=config.FACILITATOR_URL,
                timeout=CONNECT_TIMEOUT_S,
                http_client=httpx.AsyncClient(
                    timeout=httpx.Timeout(SETTLE_TIMEOUT_S, connect=CONNECT_TIMEOUT_S), follow_redirects=True
                ),
            ))
        self._pay_to = pay_to
        self._server = x402ResourceServer(facilitator)
        self._server.register(network_id(), ExactEvmServerScheme())
        # Payments sent to be settled and not plainly refused, so a retry is never told to sign again.
        # It includes ones that settled: a caller who hung up does not know that. In this process only.
        self._sent: OrderedDict[str, None] = OrderedDict()
        self._in_flight: set[str] = set()
        self._lock = asyncio.Lock()
        self._ready = False
        self._problem = ""
        self._retry_at = 0.0

    async def _connect(self) -> str:
        """Return "" once payments can be taken, otherwise the reason they cannot."""
        if self._ready:
            return ""
        async with self._lock:
            if self._ready or time.monotonic() < self._retry_at:
                return self._problem
            try:
                await asyncio.to_thread(self._server.initialize)
            except Exception:
                log.exception("facilitator %s could not be read", config.FACILITATOR_URL)
                self._problem = "The payment facilitator cannot be reached."
            else:
                if self._server.get_supported_kind(2, network_id(), SCHEME):
                    self._ready, self._problem = True, ""
                    return ""
                self._problem = (
                    f"The configured payment facilitator does not support {config.NETWORK} ({network_id()})."
                )
                log.error("%s Set FACILITATOR_URL to one that does.", self._problem)
            self._retry_at = time.monotonic() + RETRY_AFTER_S
            return self._problem

    async def __call__(
        self, path: str, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        problem = await self._connect()
        if problem:
            return self._unavailable(problem)

        route = PAID_ROUTES[path]
        requirements = self._server.build_payment_requirements(ResourceConfig(
            scheme=SCHEME, pay_to=self._pay_to, price=config.PRICES[route.service], network=network_id()
        ))
        header = request.headers.get(PAYMENT_SIGNATURE_HEADER)
        if not header:
            return self._payment_required(path, request, requirements)

        try:
            payment = decode_payment_signature_header(header)
        except Exception:
            payment = None
        signed = _authorization(payment) if isinstance(payment, PaymentPayload) else {}
        if not signed:
            return self._payment_required(path, request, requirements, "unreadable_payment")
        accepted = self._server.find_matching_requirements(requirements, payment)
        if accepted is None:
            return self._payment_required(path, request, requirements, "wrong_price_or_network")

        # The authorization, not the header: the same payment can be encoded in more than one way.
        key = hashlib.sha256(f"{signed['from']}:{signed['nonce']}".lower().encode()).hexdigest()
        if key in self._in_flight:
            return self._busy()
        self._in_flight.add(key)
        try:
            return await self._paid_call(path, request, call_next, requirements, payment, accepted, key, signed["from"])
        finally:  # also when the handler raises or the caller hangs up
            self._in_flight.discard(key)

    async def _paid_call(
        self,
        path: str,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
        requirements: list[PaymentRequirements],
        payment: PaymentPayload,
        accepted: PaymentRequirements,
        key: str,
        signer: str,
    ) -> Response:
        try:
            verified = await self._server.verify_payment(payment, accepted)
        except Exception:
            log.exception("verify failed for %s", path)
            return self._unknown() if key in self._sent else self._unavailable(
                "The payment facilitator could not check this payment."
            )
        if not verified.is_valid:
            log.warning("payment refused for %s: %s %s", path, verified.invalid_reason, verified.invalid_message)
            reason = _reason_code(verified.invalid_reason)
            if key in self._sent or reason in _USED_REASONS:
                return self._unknown()
            return self._payment_required(path, request, requirements, reason)

        request.state.payment_verified = True
        response = await call_next(request)
        if response.status_code >= 400:
            return response
        body = b"".join([chunk async for chunk in response.body_iterator])

        service, status, ms = getattr(request.state, "awaiting_settlement", (PAID_ROUTES[path].service, response.status_code, None))
        sent_before = key in self._sent
        self._sent[key] = None  # before settling, so a hang-up while it settles is remembered too
        while len(self._sent) > self.MAX_SENT:
            self._sent.popitem(last=False)
        try:
            settled = await self._server.settle_payment(payment, accepted)
        except Exception:
            log.exception("settle gave no clear answer for %s", path)
            settled = None

        if settled is not None and settled.success:
            payer = settled.payer or verified.payer or signer
            db.log_request(service, status, payer, int(accepted.amount) / 1_000_000, ms)  # USDC has 6 decimals
            headers = dict(response.headers)
            headers[PAYMENT_RESPONSE_HEADER] = encode_payment_response_header(settled)
            return Response(content=body, status_code=response.status_code, headers=headers, media_type=response.media_type)

        if settled is not None:
            log.warning("settle refused for %s: %s %s", path, settled.error_reason, settled.error_message)
            if not sent_before and _refused_outright(settled):
                self._sent.pop(key, None)
                db.log_request(service, 402, None, None, ms, "settlement_failed")
                return self._refused(settled)
        db.log_request(service, 502, None, None, ms, "settlement_unknown")
        return self._unknown(settled.transaction if settled else "")

    @staticmethod
    def _unavailable(problem: str) -> JSONResponse:
        return JSONResponse(
            {
                "error": f"{problem} Nothing was charged.",
                "error_code": "payments_unavailable",
                "next_step": f"Try the same request again in {RETRY_AFTER_S} seconds.",
            },
            status_code=503,
            headers={"Retry-After": str(RETRY_AFTER_S)},
        )

    def _payment_required(
        self, path: str, request: Request, requirements: list[PaymentRequirements], refused: str = ""
    ) -> JSONResponse:
        """402 for no payment, or for one refused before the call ran."""
        route = PAID_ROUTES[path]
        price = config.PRICES[route.service]
        body = {
            "error": f"Payment required: POST {path} costs {price} in USDC on {config.NETWORK}.",
            "error_code": "payment_required",
            "price": price,
            "network": network_id(),
            "next_step": (
                "Decode the PAYMENT-REQUIRED response header (base64 JSON), sign one of its `accepts`, and send the "
                "same request again with the signed payment in a PAYMENT-SIGNATURE header. An x402 v2 client does "
                "this for you."
            ),
            "example_body": route.example,
        }
        if refused:
            body |= {
                "error": "The payment was refused, so the call did not run.",
                "error_code": "payment_rejected",
                "reason": refused,
                "next_step": (
                    "If an earlier call with this same payment answered settlement_unknown, check whether that "
                    "transfer landed first. Otherwise sign one of the `accepts` in the PAYMENT-REQUIRED header."
                ),
            }
        required = self._server.create_payment_required_response(
            requirements,
            ResourceInfo(url=str(request.url), description=route.description, mime_type="application/json"),
            refused or "Payment required",
        )
        return JSONResponse(
            body, status_code=402, headers={PAYMENT_REQUIRED_HEADER: encode_payment_required_header(required)}
        )

    @staticmethod
    def _refused(settled: SettleResponse) -> JSONResponse:
        reason = _reason_code(settled.error_reason)
        safe = SettleResponse(success=False, error_reason=reason, transaction="", network=network_id())
        return JSONResponse(
            {
                "error": "The payment was refused at settlement, so nothing was charged and the result is withheld.",
                "error_code": "settlement_failed",
                "reason": reason,
                "next_step": "Fix the reason given, then send the request again with a newly signed payment.",
            },
            status_code=402,
            headers={PAYMENT_RESPONSE_HEADER: encode_payment_response_header(safe)},
        )

    @staticmethod
    def _busy() -> JSONResponse:
        return JSONResponse(
            {
                "error": "A call with this same payment is still running.",
                "error_code": "payment_in_use",
                "next_step": "Wait for that call's answer. Do not sign a new payment for it.",
            },
            status_code=409,
        )

    @staticmethod
    def _unknown(transaction: str = "") -> JSONResponse:
        """Not a 402: an x402 client answers a 402 by signing, and this payment may already have been taken."""
        body = {
            "error": "The payment may or may not have been taken: settlement gave no clear answer. "
                     "The result is withheld.",
            "error_code": "settlement_unknown",
            "next_step": (
                "Do not sign a new payment yet. Check on chain whether the transfer landed, or send the request "
                "again with the SAME PAYMENT-SIGNATURE header: one signed payment can be taken only once."
            ),
        }
        if re.fullmatch(r"0x[0-9a-fA-F]{64}", transaction):
            body["transaction"] = transaction
        return JSONResponse(body, status_code=502)
