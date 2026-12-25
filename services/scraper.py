"""
Web scraping and structured data extraction.

Fetches a URL, parses its HTML, extracts:
  - Requested fields (text, links, meta, headings, tables, etc.)
  - Full text and title by default

Returns: dict with extracted data
"""
import re
from typing import Any

from .errors import Refused
from .fetch import fetch
from .page import Page, parsed
from .worker import in_worker

_READER = "services.scraper:read"

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (compatible; x402-MCP-Scraper/1.0; +https://x402.org)"
    ),
    "Accept":          "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

_ALLOWED_FIELDS = {
    "title", "text", "links", "meta", "headings",
    "tables", "images", "og_tags", "structured_data",
}


async def scrape(url: str, extract_fields: list[str] | None = None) -> dict[str, Any]:
    """
    Fetch and extract structured data from a URL.

    Args:
        url:            Target URL (must be http/https)
        extract_fields: Which fields to return. Defaults to ["title", "text", "meta"].
                        Allowed: title, text, links, meta, headings, tables,
                                 images, og_tags, structured_data

    Returns:
        Dict of extracted data plus metadata (url, status_code, content_type)

    Raises:
        Refused: the URL, extract_fields or the page cannot be used
        Unavailable: the site did not deliver the page
    """
    fields = set(extract_fields or ["title", "text", "meta"])
    unknown = fields - _ALLOWED_FIELDS
    if unknown:
        raise Refused("bad_fields", f"Unknown extract_fields: {unknown}. Allowed: {_ALLOWED_FIELDS}")

    resp = await fetch(url, _HEADERS)
    final_url = str(resp.url)  # links are relative to where the redirects ended

    return await in_worker(
        _READER, resp, url=final_url, status_code=resp.status_code,
        content_type=resp.headers.get("content-type", ""), fields=sorted(fields),
    )


def read(text: str, size: int, url: str, status_code: int, content_type: str, fields: list[str]) -> dict[str, Any]:
    """The answer to scrape. Runs in the worker."""
    result: dict[str, Any] = {
        "url":          url,
        "status_code":  status_code,
        "content_type": content_type,
    }

    if "text/html" not in content_type and "application/xhtml" not in content_type:
        result["warning"] = f"Non-HTML content type: {content_type}"
        result["raw_text"] = text[:2000]
        return result

    with parsed(text) as page:
        _extract(page, set(fields), url, result)
    return result


def _extract(page: Page, fields: set[str], final_url: str, result: dict[str, Any]) -> None:
    soup = page.soup

    # Always include title
    result["title"] = page.text(soup.find("title"))

    if "links" in fields:
        links = []
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if href and not href.startswith(("#", "javascript:", "mailto:", "tel:")):
                abs_href = page.link(final_url, href)
                if abs_href is None:
                    continue
                links.append({"text": page.text(a)[:120], "href": abs_href})
                if len(links) == 100:
                    break
        result["links"] = links

    if "meta" in fields:
        meta = {}
        for tag in soup.find_all("meta"):
            name = tag.get("name") or tag.get("property") or tag.get("http-equiv")
            content = tag.get("content")
            if name and content:
                meta[name.lower()] = content
        result["meta"] = meta

    if "headings" in fields:
        headings = []
        for level in range(1, 7):
            for h in soup.find_all(f"h{level}"):
                headings.append({"level": level, "text": page.text(h)})
        result["headings"] = headings

    if "images" in fields:
        images = []
        for img in soup.find_all("img", src=True):
            src = page.link(final_url, img["src"])
            if src is None:
                continue
            images.append({
                "src": src,
                "alt": img.get("alt", ""),
            })
            if len(images) == 50:
                break
        result["images"] = images

    if "og_tags" in fields:
        og = {}
        for tag in soup.find_all("meta", property=re.compile(r"^og:")):
            og[tag["property"]] = tag.get("content", "")
        result["og_tags"] = og

    if "tables" in fields:
        tables = []
        for tbl in soup.find_all("table"):
            rows = []
            for tr in page.find_inside(tbl, "tr"):
                cells = [page.text(td) for td in page.find_inside(tr, "td", "th")]
                if cells:
                    rows.append(cells)
            if rows:
                tables.append(rows)
                if len(tables) == 10:
                    break
        result["tables"] = tables

    if "structured_data" in fields:
        result["structured_data"] = page.structured_data()

    if "text" in fields:
        result["text"] = page.body_text(10000, skip=("script", "style", "nav", "footer", "header", "noscript"))
