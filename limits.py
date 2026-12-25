"""How much of this server one call, one caller and all callers together may take.

Counted per server process, and before any payment is looked at: a refused call never costs anything.
"""
import asyncio
import ipaddress
from collections import Counter

from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import config

RETRY_AFTER_S = 5
BODY_SECONDS = 20.0
# Any chat within MAX_CHAT_CHARACTERS fits: JSON can spell one character with 12 bytes.
MAX_BODY = 64_000 + 12 * config.MAX_CHAT_CHARACTERS


def _refusal(status: int, code: str, sentence: str, **headers: str) -> JSONResponse:
    return JSONResponse({"error": f"{sentence} Nothing was charged.", "error_code": code}, status, headers)


def caller(host: str | None) -> str:
    """Who a call is counted for: the address, or for IPv6 the /64 network, since one host can use all of it."""
    try:
        address = ipaddress.ip_address(host or "")
    except ValueError:
        return host or ""
    if address.version == 4:
        return str(address)
    if address.ipv4_mapped:
        return str(address.ipv4_mapped)
    return str(ipaddress.ip_network((address.packed, 64), strict=False))


class Calls:
    """The calls that are running now. Used from one event loop only, so counting needs no lock."""

    def __init__(self) -> None:
        self._running: Counter[str] = Counter()

    def begin(self, who: str) -> JSONResponse | None:
        """Counts a call in and returns None, or returns the refusal. Every None needs its end()."""
        if self._running[who] >= config.MAX_CALLS_PER_CALLER:
            sentence = (f"{config.MAX_CALLS_PER_CALLER} calls from your address are already running, the most one "
                        "caller may have at once. Wait for one to finish, then send this one again.")
        elif self._running.total() >= config.MAX_CALLS:
            sentence = (f"This server is busy: it runs {config.MAX_CALLS} calls at once. "
                        f"Send this one again in {RETRY_AFTER_S} seconds.")
        else:
            self._running[who] += 1
            return None
        return _refusal(429, "too_many_calls", sentence, **{"Retry-After": str(RETRY_AFTER_S)})

    def end(self, who: str) -> None:
        self._running[who] -= 1
        if not self._running[who]:
            del self._running[who]


class BodyLimit:
    """Reads the whole body before anything else runs, so that a slow or endless one never holds a turn."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        body, size, more = bytearray(), 0, True
        try:
            async with asyncio.timeout(BODY_SECONDS):
                # A body that is too large is read on for a while but not kept: a client still sending misses the answer.
                while more and size <= 10 * MAX_BODY:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        return
                    part, more = message.get("body", b""), message.get("more_body", False)
                    size += len(part)
                    if size <= MAX_BODY:
                        body += part
        except TimeoutError:
            refusal = _refusal(408, "body_too_slow", f"The request took more than {BODY_SECONDS:.0f} seconds to arrive.")
            return await refusal(scope, receive, send)
        if size > MAX_BODY:
            refusal = _refusal(413, "body_too_large", f"The request is larger than {MAX_BODY} bytes, the most this server reads.")
            return await refusal(scope, receive, send)

        whole: Message | None = {"type": "http.request", "body": bytes(body), "more_body": False}

        async def replay() -> Message:
            nonlocal whole
            message, whole = whole, None
            return message or await receive()

        await self.app(scope, replay, send)
