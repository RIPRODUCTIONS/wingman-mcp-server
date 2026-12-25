"""The limits hold for whatever reads a page, not only for the pages in hostile_pages.py."""

import asyncio
import codecs
import os
import resource
import time
import unittest
from unittest import mock

import httpx

from services import errors, scraper, seo, worker
from services.charsets import _CODECS, codec_for, decode
from test_pages import PAGE, _html, net

SERVICES = {"scrape": (scraper, scraper.scrape), "seo-audit": (seo, seo.audit)}


def response(content=b"<p>x"):
    return httpx.Response(200, headers={"content-type": "text/html"}, content=content, extensions={"content_encoding": ""})


class Limits(unittest.IsolatedAsyncioTestCase):
    async def longest_stall(self, work):
        """The longest time the event loop did nothing else while `work` ran, and what `work` raised."""
        longest, last = 0.0, time.monotonic()
        task = asyncio.ensure_future(work)
        while not task.done():
            await asyncio.sleep(0.01)
            longest, last = max(longest, time.monotonic() - last), time.monotonic()
        return longest, task.exception()

    async def test_a_reader_that_never_ends_is_ended_and_the_server_goes_on(self):
        for name, (module, call) in SERVICES.items():
            for job in ("loop", "loop_in_c"):
                with self.subTest(name, job=job), net(**{"a.example": _html(PAGE.encode())}):
                    with mock.patch.object(module, "_READER", f"tests.stand_ins:{job}"), mock.patch.object(worker, "SECONDS", 1.0):
                        started = time.monotonic()
                        stall, error = await self.longest_stall(call("https://a.example/"))
                    self.assertEqual(getattr(error, "code", error), "page_too_complex")
                    self.assertLess(time.monotonic() - started, 4)
                    self.assertLess(stall, 0.5)

    async def test_a_reader_that_takes_all_memory_is_ended(self):
        for name, (module, call) in SERVICES.items():
            for job in ("allocate", "allocate_at_once"):
                with self.subTest(name, job=job), net(**{"a.example": _html(PAGE.encode())}):
                    with mock.patch.object(module, "_READER", f"tests.stand_ins:{job}"):
                        stall, error = await self.longest_stall(call("https://a.example/"))
                    self.assertEqual(getattr(error, "code", error), "page_too_complex")
                    self.assertLess(stall, 0.5)
        most = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss * 1024  # KB on Linux
        self.assertLess(most, worker.MEMORY)

    async def test_the_real_limit_on_time_is_a_few_seconds(self):
        self.assertLessEqual(worker.SECONDS, 5)

    async def test_other_bad_ends_are_errors_too(self):
        for job, expected in {"big_answer": errors.Refused, "crash": errors.Refused, "our_mistake": Exception,
                              "no_such_job": Exception}.items():
            with self.subTest(job), self.assertRaises(expected) as caught:
                await worker.in_worker(f"tests.stand_ins:{job}", response())
            self.assertEqual(getattr(caught.exception, "code", None), "page_too_complex" if expected is errors.Refused else None)

    async def test_no_worker_outlives_a_caller_that_leaves(self):
        started = []
        create = asyncio.create_subprocess_exec

        async def noted(*args, **kwargs):
            started.append(await create(*args, **kwargs))
            return started[-1]

        with mock.patch.object(asyncio, "create_subprocess_exec", noted):
            call = asyncio.ensure_future(worker.in_worker("tests.stand_ins:loop", response()))
            await asyncio.sleep(0.5)
            call.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await call
        self.assertEqual(len(started), 1)
        with self.assertRaises(ProcessLookupError):
            os.kill(started[0].pid, 0)

    async def test_only_a_few_workers_run_at_once_and_all_calls_are_answered(self):
        running = most = 0
        exchange = worker._exchange

        async def counted(*args):
            nonlocal running, most
            running += 1
            most = max(most, running)
            try:
                return await exchange(*args)
            finally:
                running -= 1

        with mock.patch.object(worker, "_exchange", counted), net(**{"a.example": _html(PAGE.encode())}):
            pages = await asyncio.gather(*(scraper.scrape("https://a.example/") for _ in range(6)))
        self.assertEqual({page["title"] for page in pages}, {"T"})
        self.assertEqual(most, worker.AT_ONCE)

    async def test_the_worker_is_not_given_the_servers_secrets(self):
        with mock.patch.dict(os.environ, {"WALLET_PRIVATE_KEY": "0x01"}):
            self.assertNotIn("WALLET_PRIVATE_KEY", await worker.in_worker("tests.stand_ins:environment", response()))


class Charsets(unittest.TestCase):
    def test_only_the_webs_own_encodings_are_used(self):
        for charset in ("punycode", "idna", "zlib", "hex", "rot13", "unicode_escape", "utf-7", "undefined", "nope", "", None):
            with self.subTest(charset):
                self.assertEqual(decode("caf\u00e9 \ufffd".encode() + b"\xff", charset), "caf\u00e9 \ufffd\ufffd")

    def test_every_label_has_a_codec_that_reads_text(self):
        self.assertGreater(len(_CODECS), 200)
        for label in _CODECS:
            with self.subTest(label):
                codec = codec_for(label)
                self.assertEqual("abc".encode(codec).decode(codec), "abc")
                self.assertIsInstance(decode(bytes(range(256)) * 2, label), str)

    def test_common_charsets_are_read_as_before(self):
        for charset, text in {"iso-8859-1": "caf\u00e9", "latin-1": "caf\u00e9", "utf_8": "caf\u00e9", "Windows-1251": "\u043f\u0440\u0438\u0432\u0435\u0442", "Shift_JIS": "\u6771\u4eac", "gbk": "\u4e1c\u4eac",
                              "euc-kr": "\uc11c\uc6b8", "big5": "\u53f0\u5317", "utf-16": "caf\u00e9", "koi8-r": "\u043f\u0440\u0438\u0432\u0435\u0442"}.items():
            with self.subTest(charset):
                data = text.encode(charset)
                self.assertEqual(decode(data, charset), text)
                self.assertEqual(decode(data + b"\x81", charset), codecs.getincrementaldecoder(charset)("replace").decode(data + b"\x81", True))


if __name__ == "__main__":
    unittest.main()
