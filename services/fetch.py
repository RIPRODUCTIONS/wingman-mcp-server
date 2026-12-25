"""Fetches the page a caller named, for scrape and seo-audit: public hosts only, bounded in size and time."""
import asyncio
import codecs
import zlib
from urllib.parse import urljoin, urlparse

import httpx

from .errors import Refused, Unavailable
from .netguard import MAX_REDIRECTS, PublicOnlyTransport

MAX_BYTES = 5_000_000  # as sent and after decompression; errors.MESSAGES names this limit to the caller
TOTAL_SECONDS = 60.0   # httpx's own timeout restarts with every chunk, so a slow drip would never end

_WIRE_HEADERS = (b"content-encoding", b"content-length", b"transfer-encoding")
_COMPRESSIONS = ("gzip", "x-gzip", "deflate", "br", "zstd", "compress", "x-compress")


def _decompress(data: bytes, encoding: str) -> bytes:
    """data without its Content-Encoding, stopping just past MAX_BYTES however far it would expand."""
    # Some servers put a charset or "none" here: a name that is no compression says nothing about the body.
    names = [n for n in (part.strip().lower() for part in encoding.split(",")) if n in _COMPRESSIONS]
    if not names or not data:
        return data
    if len(names) > 1 or names[0] not in ("gzip", "x-gzip", "deflate"):
        raise Unavailable("site_failed", f"Content-Encoding {encoding!r} was not asked for")
    try:
        try:
            return zlib.decompressobj(zlib.MAX_WBITS | 32).decompress(data, MAX_BYTES + 1)  # gzip or zlib
        except zlib.error:
            return zlib.decompressobj(-zlib.MAX_WBITS).decompress(data, MAX_BYTES + 1)  # bare deflate
    except zlib.error as e:
        raise Unavailable("site_failed", f"The {encoding} body cannot be read: {e}") from e


def _for_host_names(charset: str | None) -> bool:
    """Whether a site named a codec that is not for pages: punycode takes a minute for 2 MB, idna reads none."""
    try:
        return charset is not None and codecs.lookup(charset).name in ("punycode", "idna")
    except LookupError:  # httpx reads an unknown charset as UTF-8
        return False


class _BoundedTransport(PublicOnlyTransport):
    """Reads each body here, before httpx sees it.

    httpx decompresses a whole network chunk at once, so a few hundred bytes can become a gigabyte
    before anyone can count them, and it reads the body of every redirect by itself.
    """

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        resp = await super().handle_async_request(request)
        try:
            raw = bytearray()
            async for chunk in resp.stream:
                raw += chunk
                if len(raw) > MAX_BYTES:
                    break
        finally:
            await resp.aclose()
        body = bytes(raw)
        if len(body) <= MAX_BYTES:
            body = _decompress(body, resp.headers.get("content-encoding", ""))
        if len(body) > MAX_BYTES:
            raise Refused("page_too_large", f"{str(request.url)!r} sent more than {MAX_BYTES} bytes")
        # As bytes: a header may hold any of them, and httpx encodes text headers as ASCII only.
        headers = [(k, v) for k, v in resp.headers.raw if k.lower() not in _WIRE_HEADERS]
        return httpx.Response(resp.status_code, headers=headers, content=body, extensions=resp.extensions)


async def fetch(url: str, headers: dict[str, str]) -> httpx.Response:
    """GET url, following redirects, with the whole body read. Raises Refused or Unavailable."""
    try:
        parsed = urlparse(url)
        usable = parsed.scheme in ("http", "https") and bool(parsed.hostname)
        _ = parsed.port  # raises ValueError when out of range
    except ValueError as e:
        raise Refused("bad_url", f"{url!r}: {e}") from e
    if not usable:
        raise Refused("bad_url", f"Only http/https URLs with a host are supported, got: {url!r}")

    try:
        async with asyncio.timeout(TOTAL_SECONDS), httpx.AsyncClient(
            follow_redirects=True,
            max_redirects=MAX_REDIRECTS,
            timeout=20.0,
            headers={**headers, "Accept-Encoding": "gzip, deflate"},  # what _decompress reads
            transport=_BoundedTransport(),
        ) as client:
            resp = await client.get(url)
        if _for_host_names(resp.charset_encoding):
            resp.encoding = "utf-8"
        return resp
    except (Refused, Unavailable):
        raise
    except httpx.InvalidURL as e:
        raise Refused("bad_url", f"{url!r}: {e!r}") from e
    except httpx.ConnectError as e:
        raise Unavailable("site_unreachable", f"Could not connect to {url!r}: {e}") from e
    except httpx.TooManyRedirects as e:
        raise Unavailable("site_redirects", f"Too many redirects fetching {url!r}") from e
    except (httpx.TimeoutException, TimeoutError) as e:
        raise Unavailable("site_timeout", f"Request to {url!r} timed out: {e!r}") from e
    except httpx.HTTPError as e:
        raise Unavailable("site_failed", f"Fetching {url!r} failed: {e!r}") from e
    except ValueError as e:  # the URL was usable, so this is about the answer: do not blame the caller
        raise Unavailable("site_failed", f"The answer from {url!r} could not be handled: {e!r}") from e


def absolute_url(base: str, href: str) -> str | None:
    """href as a full URL, or None if it is malformed: one bad link must not fail the page."""
    try:
        return urljoin(base, href)
    except ValueError:
        return None
