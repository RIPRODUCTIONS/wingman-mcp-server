"""Reads a page's HTML for scrape and seo-audit within a fixed amount of memory and work.

fetch bounds the bytes of a page, not what they turn into: 5 KB compressed is 5 MB of "<a b b b ...>",
and that took 780 MB as a tree. So a page is charged for everything the parser makes of it, and for every
step and character read back out of it, and is refused when either allowance is used up.
"""
import json
import re
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from bs4 import BeautifulSoup
from bs4.builder._htmlparser import BeautifulSoupHTMLParser, HTMLParserTreeBuilder
from bs4.element import NavigableString, PageElement, Tag

from .errors import Refused
from .fetch import absolute_url

# What one of each takes in the tree, in bytes: measured on Python 3.12 and rounded up.
TAG, STRING, ATTRIBUTE = 700, 400, 300
GAP = 150  # a space or slash between attributes: html.parser's patterns remember each one until the tag ends
PIECE = 100  # an end tag, or a further piece of a text ("a&lt;b" comes in three): costs time more than memory
MAX_TREE = 150_000_000  # about 130,000 table cells with text

# Reading: nested headings, tables and links each hold the text of all those inside them.
STEP = 10  # visiting one element, against 1 for a character that is kept
MAX_READING = 20_000_000

MAX_JSON_VALUES = 200_000  # in all JSON-LD blocks of a page together


# The start of a tag, and one attribute, each with the gap after it: what html.parser matches in one go.
_TAG_NAME = re.compile(r"</?[a-zA-Z][^\t\n\r\f />]*([\t\n\r\f /]*)")
_ATTRIBUTE = re.compile(
    r"""(?<=['"\t\n\r\f /])[^\t\n\r\f />][^\t\n\r\f /=>]*"""
    r"""(?:[\t\n\r\f ]*=[\t\n\r\f ]*(?:'[^']*'|"[^"]*"|(?!['"])[^>\t\n\r\f ]*))?([\t\n\r\f /]*)"""
)


class _Closed(Counter):
    """BeautifulSoup's list of void tags it closed by itself. As a list, each end tag searches all of it."""

    def append(self, tag: str) -> None:
        self[tag] += 1

    def remove(self, tag: str) -> None:
        self[tag] -= 1
        if not self[tag]:
            del self[tag]


class _Parser(BeautifulSoupHTMLParser):
    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.already_closed_empty_element = _Closed()
        self.left = MAX_TREE

    def charge(self, cost: int) -> None:
        self.left -= cost
        if self.left < 0:
            raise Refused("page_too_complex", f"The parsed page would take more than {MAX_TREE} bytes")

    def _check_tag(self, i: int) -> None:
        """html.parser takes a tag in one piece, however long, so it is measured before."""
        cost, part = 0, _TAG_NAME.match(self.rawdata, i)
        while part:
            cost += ATTRIBUTE + GAP * len(part[1])
            if cost > self.left:
                self.charge(cost)
            part = _ATTRIBUTE.match(self.rawdata, part.end())

    def parse_starttag(self, i: int) -> int:
        self._check_tag(i)
        return super().parse_starttag(i)

    def parse_endtag(self, i: int) -> int:
        self._check_tag(i)
        return super().parse_endtag(i)

    def handle_starttag(self, tag: str, attrs: list, handle_empty_element: bool = True) -> None:
        self.charge(TAG + ATTRIBUTE * len(attrs))
        super().handle_starttag(tag, attrs, handle_empty_element)

    def handle_endtag(self, tag: str, check_already_closed: bool = True) -> None:
        self.charge(PIECE)
        super().handle_endtag(tag, check_already_closed)

    def handle_data(self, data: str) -> None:
        self.charge(PIECE if self.soup.current_data else STRING)
        super().handle_data(data)

    def handle_comment(self, data: str) -> None:
        self.charge(STRING)
        super().handle_comment(data)

    def handle_decl(self, decl: str) -> None:
        self.charge(STRING)
        super().handle_decl(decl)

    def unknown_decl(self, data: str) -> None:
        self.charge(STRING)
        super().unknown_decl(data)

    def handle_pi(self, data: str) -> None:
        self.charge(STRING)
        super().handle_pi(data)


def _free(soup: BeautifulSoup) -> None:
    """Take the tree apart: it is full of cycles, and would stay until some later garbage collection."""
    node = soup.contents[0] if soup.contents else None
    while node is not None:
        following = node.next_element
        node.__dict__.clear()
        node = following
    soup.__dict__.clear()  # its stack of open tags too


class _Builder(HTMLParserTreeBuilder):
    def feed(self, markup: str) -> None:
        try:
            super().feed(markup, _parser_class=_Parser)
        except Refused:
            _free(self.soup)
            raise


def _is_text(node: PageElement, of: Tag) -> bool:
    """Whether get_text() of `of` includes this node: not a comment, nor a script unless `of` is that script."""
    if not isinstance(node, NavigableString):
        return False
    types = of.interesting_string_types or of.MAIN_CONTENT_STRING_TYPES
    return type(node) is types if isinstance(types, type) else type(node) in types


class Page:
    """A parsed page. `soup` is for looking tags up; text and nested tags are read through the methods here."""

    def __init__(self, soup: BeautifulSoup):
        self.soup = soup
        self.left = MAX_READING

    def charge(self, cost: int) -> None:
        self.left -= cost
        if self.left < 0:
            raise Refused("page_too_complex", f"Reading the page takes more than {MAX_READING} steps")

    def _inside(self, tag: Tag) -> Iterator[PageElement]:
        for node in tag.descendants:
            self.charge(STEP)
            yield node

    def text(self, tag: Tag | None) -> str:
        """The same as tag.get_text(strip=True), or "" without a tag."""
        if tag is None:
            return ""
        parts = []
        for node in self._inside(tag):
            if _is_text(node, tag):
                self.charge(len(node))  # not what strip() leaves: it looks through all the white space
                parts.append(node.strip())
        return "".join(parts)

    def link(self, base: str, href: str) -> str | None:
        """absolute_url(base, href). Each call takes the whole base apart, however short the result."""
        self.charge(len(base) // 4 + len(href))  # a quarter: quicker than reading as many characters of text
        return absolute_url(base, href)

    def find_inside(self, tag: Tag, *names: str) -> list[Tag]:
        """The same as tag.find_all(names)."""
        return [node for node in self._inside(tag) if isinstance(node, Tag) and node.name in names]

    def body_text(self, limit: int, skip: tuple[str, ...]) -> str:
        """The first `limit` characters of the page's text without the `skip` tags, words one space apart."""
        words, size = [], 0
        node = self.soup.contents[0] if self.soup.contents else None
        while node is not None and size <= limit:
            if isinstance(node, Tag) and node.name in skip:
                while node is not None and node.next_sibling is None:  # on to what follows the whole tag
                    node = node.parent
                node = node and node.next_sibling
                continue
            if _is_text(node, self.soup):
                for word in re.finditer(r"\S+", node):
                    words.append(word[0])
                    size += len(word[0]) + 1
                    if size > limit:
                        break
            node = node.next_element
        return " ".join(words)[:limit]

    def structured_data(self) -> list[Any]:
        """Every JSON-LD block that can be read."""
        found, values = [], 0
        for script in self.soup.find_all("script", type="application/ld+json"):
            source = script.string or "{}"
            values += source.count(",") + source.count("[") + source.count("{")  # at least as many as there are
            if values > MAX_JSON_VALUES:
                raise Refused("page_too_complex", f"The page holds more than {MAX_JSON_VALUES} JSON-LD values")
            try:
                found.append(json.loads(source))
            except Exception:
                pass
        return found


@contextmanager
def parsed(html: str) -> Iterator[Page]:
    """The page in `html`, freed at the end of the block. Raises Refused if it is too complex to read."""
    # No caller looks at `class` as a list, and as one its every word is an object.
    soup = BeautifulSoup(html, builder=_Builder(multi_valued_attributes=None))
    try:
        yield Page(soup)
    finally:
        _free(soup)
