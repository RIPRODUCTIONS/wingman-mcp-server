"""Pages of a few KB compressed and just under 5 MB of HTML, each built to cost far more than it weighs.

Run as a program it reads every page with both services and prints what that took, one JSON line each:
in a process of its own, because only there does the peak of its memory say something.
"""

import asyncio
import gzip
import json
import resource
import signal
import sys
from pathlib import Path

SIZE = 4_990_000
ADDRESS_SPACE = 2_000_000_000  # so that a service without limits fails here instead of taking the machine down
SECONDS = 15


def fill(text, start="", end=""):
    return start + text * ((SIZE - len(start) - len(end)) // len(text)) + end


JSON_LD = '<script type="application/ld+json">'
PAGES = {
    # nesting
    "nested tags": lambda: fill("<b>"),
    "nested headings": lambda: fill("<h1>ab"),
    "nested links": lambda: fill("<a href=b>cd"),
    # attributes
    "attributes in one tag": lambda: fill("b ", "<a ", ">"),
    "attributes without spaces": lambda: fill("a='x'", "<a ", ">"),
    "attributes of an end tag": lambda: fill("b ", "<a>x</a ", ">"),
    "attributes after a quoted >": lambda: fill("b ", '<a x=">" ', ">"),
    "spaces in one tag": lambda: fill(" ", "<a", ">"),
    "words of a class": lambda: fill("ab ", '<a class="', '">x</a>'),
    # entities
    "entities": lambda: fill("&lt;"),
    "unknown entities": lambda: fill("&a"),
    "entities in an attribute": lambda: fill("&#256;", '<a title="', '">x</a>'),
    # tables
    "nested tables": lambda: fill("<table><tr><td>ab"),
    "a table of tiny cells": lambda: fill("<tr><td>ab</td></tr>", "<table>"),
    # many small parts
    "comments": lambda: fill("a<!---->"),
    "void tags, then end tags": lambda: "<br>" * (SIZE // 8) + "</p>" * (SIZE // 8),
    "JSON-LD lists": lambda: fill("[],", JSON_LD + "[", "0]</script>"),
    # five bytes of answer for every byte of page: too large for the server to read
    "control characters": lambda: "<title>" + "\x01" * (SIZE // 2 - 100) + "</title><h1>" + "\x01" * (SIZE // 2 - 100),
    # very long tokens
    "one word": lambda: fill("x"),
    "one address": lambda: fill("x", '<a href="', '">x</a>'),
    "short words": lambda: fill("ab "),
    # small links on a page whose own address is long
    "a long page address": lambda: fill("<a href=b></a>"),
    "a page address of slashes": lambda: "<a href=b></a>" * 95_000,  # few enough to be parsed
    "broken links, address of slashes": lambda: "<a href=b//[></a><a href=//[></a>" * 47_000,
    # white space, looked through again for every heading around it
    "spaces in nested headings": lambda: fill(" ", "<h1>" * 1_900),
    "wide spaces in nested headings": lambda: "<h1>" * 1_900 + "\u2003" * (SIZE // 3 - 3_000),
    # a codec for host names, whose time grows with the square of the length
    "punycode": lambda: "a" * (SIZE // 2) + "-" + "9a" * (SIZE // 4 - 1),
}
CHARSETS = {"punycode": "punycode"}
ADDRESSES = {  # where the page is redirected to first
    "a long page address": "/" + "p" * 60_000 + "/",
    "a page address of slashes": "/a" + "/" * 60_000 + "x",
    "broken links, address of slashes": "/a" + "/" * 60_000 + "x",
}


def measure(name, service):
    import httpx

    from services import scraper, seo
    from test_ssrf import FakeNet

    body = gzip.compress(PAGES[name]().encode())

    def page(request):
        if name in ADDRESSES and request.url.path == "/":
            return httpx.Response(302, headers={"location": ADDRESSES[name]}, request=request)
        return httpx.Response(200, headers={"content-type": f"text/html; charset={CHARSETS.get(name, 'utf-8')}",
                                            "content-encoding": "gzip"},
                              stream=httpx.ByteStream(body), request=request)

    def give_up(*_):
        raise TimeoutError

    signal.signal(signal.SIGPROF, give_up)
    signal.setitimer(signal.ITIMER_PROF, SECONDS)
    started = sum(u.ru_utime + u.ru_stime for u in map(resource.getrusage, (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)))
    try:
        with FakeNet(dns={"a.example": ["93.184.216.34"]}, pages={"a.example": page}):
            if service == "scrape":
                asyncio.run(scraper.scrape("https://a.example/", sorted(scraper._ALLOWED_FIELDS)))
            else:
                asyncio.run(seo.audit("https://a.example/"))
        outcome = "read"
    except Exception as e:
        outcome = getattr(e, "code", type(e).__name__)
    signal.setitimer(signal.ITIMER_PROF, 0)
    # The services read the page in a process of their own, so both count.
    used = [resource.getrusage(who) for who in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)]
    peak = max(u.ru_maxrss for u in used)  # KB on Linux, bytes on macOS
    total = sum(u.ru_utime + u.ru_stime for u in used)
    return {"page": name, "service": service, "sent": len(body), "outcome": outcome,
            "seconds": round(total - started, 2),
            "peak_mb": peak // (1_000_000 if sys.platform == "darwin" else 1_000)}


if __name__ == "__main__":
    sys.path[:0] = [str(Path(__file__).resolve().parent.parent)]
    resource.setrlimit(resource.RLIMIT_AS, (ADDRESS_SPACE, ADDRESS_SPACE))
    for page_name in sys.argv[1:] or PAGES:
        for service_name in ("scrape", "seo-audit"):
            print(json.dumps(measure(page_name, service_name)), flush=True)
