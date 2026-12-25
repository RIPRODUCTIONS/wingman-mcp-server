"""How much memory and time a page can take, and that ordinary pages are read as BeautifulSoup alone reads them."""

import json
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from bs4 import BeautifulSoup

import hostile_pages
from services import errors, page
from services.page import parsed

SLOPPY = """<!DOCTYPE html><HTML><head><title> Caf&eacute; &amp; Bar </title><style>a{}</style>
<script type="application/ld+json">{"a": [1, 2]}</script><script type="application/ld+json">{broken</script></head>
<body class="a b"><header>top</header><h1 id=x>One <small>&#8212; two</small></h1><h2>a<h2>b</h2></h2><!-- no -->
<nav><nav>in</nav></nav><p>first<p>second &lt;b&gt; &unknown; AT&T<br>line</br><img src=a.png alt='x > y'/>
<table><tr><td> 1 <b>2</b><td>3<tr><th><table><tr><td>deep</td></tr></table></table>
<ruby>k<rt>r</rt></ruby><template>t</template><textarea>a <i></textarea><![CDATA[c]]><?php 1 ?>
<a href="/x" rel="nofollow me" =odd / b = 'c'>link <b>bold</b></a disabled><footer>end</footer>"""


class HostilePages(unittest.TestCase):
    MOST_MB = 330  # the whole process, Python and the 5 MB page itself included
    MOST_SECONDS = 12  # of processor time; about 3 on a desktop

    def test_no_page_takes_much_memory_or_time(self):
        """5 KB took 780 MB as attributes and 600 MB as comments; nested headings never came to an end."""
        def measure(name):
            return subprocess.run([sys.executable, hostile_pages.__file__, name],
                                  capture_output=True, text=True, timeout=120)

        with ThreadPoolExecutor(2) as pool:
            runs = dict(zip(hostile_pages.PAGES, pool.map(measure, hostile_pages.PAGES)))
        for name, run in runs.items():
            results = [json.loads(line) for line in run.stdout.splitlines()]
            with self.subTest(name, results=results):
                self.assertEqual((run.returncode, len(results)), (0, 2), run.stderr[-2000:])
                for result in results:
                    self.assertIn(result["outcome"], ("read", "page_too_complex"))
                    self.assertLess(result["peak_mb"], self.MOST_MB)
                    self.assertLess(result["seconds"], self.MOST_SECONDS)

    def test_white_space_that_is_stripped_is_charged_too(self):
        with parsed("<h1>" + " " * 1_000 + "a") as read:
            before = read.left
            self.assertEqual(read.text(read.soup.h1), "a")
            self.assertGreaterEqual(before - read.left, 1_001)

    def test_the_caller_is_told_why(self):
        with self.assertRaises(errors.Refused) as caught, parsed("<b>" * 1_000_000):
            pass
        self.assertIn("more time or memory", errors.public_message(caught.exception, 400))


class OrdinaryPages(unittest.TestCase):
    def test_text_and_nested_tags_are_what_beautifulsoup_finds(self):
        plain = BeautifulSoup(SLOPPY, "html.parser")
        with parsed(SLOPPY) as read:
            tags = read.soup.find_all(True)
            self.assertEqual([t.name for t in tags], [t.name for t in plain.find_all(True)])
            for ours, theirs in zip(tags, plain.find_all(True)):
                with self.subTest(str(theirs)[:60]):
                    self.assertEqual(read.text(ours), theirs.get_text(strip=True))
                    self.assertEqual([str(t) for t in read.find_inside(ours, "td", "th")],
                                     [str(t) for t in theirs.find_all(["td", "th"])])
            self.assertEqual(read.structured_data(), [{"a": [1, 2]}])

    def test_body_text_is_cut_at_the_limit_and_nowhere_else(self):
        skip = ("script", "style", "nav", "footer", "header")
        plain = BeautifulSoup(SLOPPY, "html.parser")
        for tag in plain(list(skip)):
            tag.decompose()
        whole = " ".join(plain.get_text(" ", strip=True).split())
        self.assertIn("second <b> &unknown AT&T line", whole.replace("&unknown;", "&unknown"))  # control
        with parsed(SLOPPY) as read:
            for limit in (*range(len(whole) + 3), 10_000):
                self.assertEqual(read.body_text(limit, skip), whole[:limit], limit)

    def test_a_page_without_content_is_read(self):
        for html in ("", " ", "<!-- only -->", "<nav></nav>"):
            with self.subTest(html), parsed(html) as read:
                self.assertEqual((read.text(read.soup.find("title")), read.body_text(100, ("nav",))), ("", ""))

    def test_a_big_ordinary_page_is_within_the_limits(self):
        card = ('<li class="card wide" data-id="{0}"><a href="/p/{0}?a=1&amp;b=2" title="Item {0}"><img src="/{0}.jpg" '
                'alt="Item"><h3>Item {0}</h3></a><p>Some words about it, &euro;{0},99.</p></li>\n')
        image = '<img alt="" src="data:image/png;base64,' + "iVBOR/w0K+ " * 100_000 + '">'
        html = "<title>Shop</title><ul>" + "".join(card.format(i) for i in range(15_000)) + "</ul>" + image
        self.assertGreater(len(html), 3_900_000)
        with parsed(html) as read:
            headings = [read.text(h) for h in read.soup.find_all("h3")]
        self.assertEqual((len(headings), headings[-1]), (15_000, "Item 14999"))

    def test_many_links_under_a_long_address_are_within_the_limits(self):
        address = "https://a.example/?q=" + "x" * 2_000
        with parsed("<a href=https://b.example/1>x</a>" * 20_000) as read:
            links = [read.link(address, a["href"]) for a in read.soup.find_all("a")]
        self.assertEqual((len(links), links[-1]), (20_000, "https://b.example/1"))

    def test_a_tag_is_measured_as_html_parser_reads_it(self):
        """A tag that looks shorter to the check than to html.parser would get past it."""
        for tag in ('<a x=">" b b b>', '<a ="b b b">', "<a b='\"' c=\"'>\" d>", "<a/b/c//d>", "<a b =  'c'd=e f>", "<a b==c d>"):
            seen = []
            with mock.patch.object(page._Parser, "handle_starttag", lambda self, name, attrs, *_: seen.append(len(attrs))):
                with mock.patch.object(page, "GAP", 0), mock.patch.object(page, "ATTRIBUTE", 1):
                    with parsed(tag):
                        pass
                    for room, fits in ((seen[0] + 1, True), (seen[0], False)):
                        with self.subTest(tag, room=room), mock.patch.object(page, "MAX_TREE", room):
                            try:
                                with parsed(tag):
                                    self.assertTrue(fits)
                            except errors.Refused:
                                self.assertFalse(fits)


if __name__ == "__main__":
    unittest.main()
