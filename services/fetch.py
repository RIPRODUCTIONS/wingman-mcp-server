"""Fetches the page a caller named, for scrape and seo-audit: public hosts only, bounded in size and time."""
import asyncio
from urllib.parse import urljoin, urlparse

import httpx

from .errors import Refused, Unavailable
from .netguard import MAX_REDIRECTS, PublicOnlyTransport

MAX_BYTES = 5_000_000  # after decompression; errors.MESSAGES names this limit to the caller
TOTAL_SECONDS = 60.0   # httpx's own timeout restarts with every chunk, so a slow drip would never end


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
            headers=headers,
            transport=PublicOnlyTransport(),
        ) as client, client.stream("GET", url) as resp:
            body = bytearray()
            async for chunk in resp.aiter_bytes():
                body += chunk
                if len(body) > MAX_BYTES:
                    raise Refused("page_too_large", f"{url!r} sent more than {MAX_BYTES} bytes")
    except Refused:
        raise
    except (httpx.InvalidURL, ValueError) as e:
        raise Refused("bad_url", f"{url!r}: {e!r}") from e
    except httpx.ConnectError as e:
        raise Unavailable("site_unreachable", f"Could not connect to {url!r}: {e}") from e
    except httpx.TooManyRedirects as e:
        raise Unavailable("site_redirects", f"Too many redirects fetching {url!r}") from e
    except (httpx.TimeoutException, TimeoutError) as e:
        raise Unavailable("site_timeout", f"Request to {url!r} timed out: {e!r}") from e
    except httpx.HTTPError as e:
        raise Unavailable("site_failed", f"Fetching {url!r} failed: {e!r}") from e

    # The body is already decompressed, so the headers that describe the wire form no longer apply.
    kept = [(k, v) for k, v in resp.headers.multi_items()
            if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")]
    return httpx.Response(resp.status_code, headers=kept, content=bytes(body), request=resp.request)


def absolute_url(base: str, href: str) -> str | None:
    """href as a full URL, or None if it is malformed: one bad link must not fail the page."""
    try:
        return urljoin(base, href)
    except ValueError:
        return None
