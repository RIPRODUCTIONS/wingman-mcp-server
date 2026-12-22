"""
The x402 v2 payment gate, and the one table of paid routes behind it.

An unpaid call is answered 402. The PAYMENT-REQUIRED header (base64 JSON) is what an
x402 client reads and signs; the JSON body says the same thing for an agent reading it.
A call that ends in an error is never settled, so the caller is not charged for it.

The gate fails closed: if the facilitator cannot be reached, or does not support the
configured network, paid routes answer 503 and the handler does not run.
"""
import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, NamedTuple

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette._utils import get_route_path
from x402 import x402ResourceServer
from x402.http import FacilitatorConfig, HTTPFacilitatorClient
from x402.http.middleware.fastapi import payment_middleware
from x402.http.types import HTTPResponseBody, PaymentOption, RouteConfig
from x402.mechanisms.evm.exact import ExactEvmServerScheme

from . import config

log = logging.getLogger("mcp_server.payments")

SCHEME = "exact"
FACILITATOR_TIMEOUT_S = 10.0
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

    Uses the router's own path function. request.url.path still carries the prefix of a server
    run with --root-path, so comparing that let unpaid calls through.
    """
    path = get_route_path(request.scope)
    return path if request.method == "POST" and path in PAID_ROUTES else None


def _unpaid_body(path: str) -> Callable[[Any], HTTPResponseBody]:
    route = PAID_ROUTES[path]
    body = {
        "error": f"Payment required: POST {path} costs {config.PRICES[route.service]} in USDC on {config.NETWORK}.",
        "error_code": "payment_required",
        "price": config.PRICES[route.service],
        "network": network_id(),
        "next_step": (
            "Decode the PAYMENT-REQUIRED response header (base64 JSON), sign one of its `accepts`, and send the "
            "same request again with the signed payment in a PAYMENT-SIGNATURE header. An x402 v2 client does "
            "this for you."
        ),
        "example_body": route.example,
    }
    return lambda _context: HTTPResponseBody(content_type="application/json", body=body)


def _settlement_failed_body(_context: Any, failure: Any) -> HTTPResponseBody:
    return HTTPResponseBody(
        content_type="application/json",
        body={
            "error": f"The payment did not settle ({failure.error_reason}), so the result is withheld.",
            "error_code": "settlement_failed",
            "next_step": "Check the PAYMENT-RESPONSE header, then send the request again with a newly signed payment.",
        },
    )


def _route_config(path: str, pay_to: str) -> RouteConfig:
    route = PAID_ROUTES[path]
    return RouteConfig(
        accepts=PaymentOption(
            scheme=SCHEME, pay_to=pay_to, price=config.PRICES[route.service], network=network_id()
        ),
        description=route.description,
        mime_type="application/json",
        unpaid_response_body=_unpaid_body(path),
        settlement_failed_response_body=_settlement_failed_body,
    )


class PaymentGate:
    """One x402 resource server for the life of the app, connected to its facilitator on first use."""

    def __init__(self, pay_to: str, facilitator: Any = None):
        if facilitator is None:
            facilitator = HTTPFacilitatorClient(
                FacilitatorConfig(url=config.FACILITATOR_URL, timeout=FACILITATOR_TIMEOUT_S)
            )
        self._server = x402ResourceServer(facilitator)
        self._server.register(network_id(), ExactEvmServerScheme())
        # One middleware per route, each charging for whatever it is handed: paid_path has already
        # picked the route, so x402 must not match the URL a second time and disagree.
        # The facilitator is contacted by _connect, off the event loop, so it is not synced here.
        self._middleware = {
            path: payment_middleware(_route_config(path, pay_to), self._server, sync_facilitator_on_start=False)
            for path in PAID_ROUTES
        }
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
            return JSONResponse(
                {
                    "error": f"{problem} Nothing was charged.",
                    "error_code": "payments_unavailable",
                    "next_step": f"Try again in {RETRY_AFTER_S} seconds.",
                },
                status_code=503,
                headers={"Retry-After": str(RETRY_AFTER_S)},
            )
        return await self._middleware[path](request, call_next)


def payer_and_amount(request: Request) -> tuple[str | None, float | None]:
    """Who paid, and how many dollars, from the state the x402 middleware leaves on a verified request."""
    payment = getattr(request.state, "payment_payload", None)
    requirements = getattr(request.state, "payment_requirements", None)
    if payment is None or requirements is None:
        return None, None
    signed = payment.payload.get("authorization") or payment.payload.get("permit2Authorization") or {}
    return signed.get("from"), int(requirements.amount) / 1_000_000  # USDC has 6 decimals
