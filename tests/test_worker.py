"""The limits hold for whatever reads a page, not only for the pages in hostile_pages.py."""

import asyncio
import codecs
import contextlib
import email.message
import logging
import os
import resource
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx

from services import errors, scraper, seo, worker
from services.charsets import _CODECS, codec_for, decode, named_in
from test_pages import PAGE, _html, net

SERVICES = {"scrape": (scraper, scraper.scrape), "seo-audit": (seo, seo.audit)}


def response(content=b"<p>x"):
    return httpx.Response(200, headers={"content-type": "text/html"}, content=content, extensions={"content_encoding": ""})


@contextlib.contextmanager
def processes():
    """Collects every process started meanwhile."""
    started = []

    class Noted(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            started.append(self)

    with mock.patch.object(subprocess, "Popen", Noted):
        yield started


def gone(process):
    try:
        os.kill(process.pid, 0)
    except ProcessLookupError:
        return True
    return False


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
        with processes() as started:
            call = asyncio.ensure_future(worker.in_worker("tests.stand_ins:loop", response()))
            await asyncio.sleep(0.5)
            call.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await call
        self.assertEqual(len(started), 1)
        self.assertTrue(gone(started[0]))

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


class Endings(unittest.IsolatedAsyncioTestCase):
    """However a call ends, its turn goes to the next one in a fixed time, also when the machine is slow.

    Every test ends all turns there are in one bad way and then makes an ordinary call.
    """

    SLACK = 5  # seconds, for a slow machine to start a process
    KILL_TAKES = 0.3  # seconds in which a killed worker still sends more than asyncio buffers (128 KB)

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)
        asyncio_log = logging.getLogger("asyncio")  # unittest turns its debug mode on: a line for every kill
        self.addCleanup(asyncio_log.setLevel, asyncio_log.level)
        asyncio_log.setLevel(logging.ERROR)

    @contextlib.contextmanager
    def kills_that_take(self, seconds):
        """A killed process runs on for so long; with None until the end of the block."""
        loop, kill = asyncio.get_running_loop(), os.kill
        with processes() as started:
            def now(process):
                if process.poll() is None:  # so never the number of a process that has gone
                    kill(process.pid, signal.SIGKILL)

            def late(pid, number):
                hit = [process for process in started if process.pid == pid]
                if number != signal.SIGKILL or not hit:
                    kill(pid, number)
                elif seconds is not None:
                    loop.call_later(seconds, now, hit[0])

            try:
                with mock.patch.object(os, "kill", late):
                    yield started
            finally:
                for process in started:
                    now(process)
                    process.wait(self.SLACK)

    def call(self, job):
        started = self.scratch / f"{job}-{len(list(self.scratch.iterdir()))}-{time.monotonic_ns()}"
        call = asyncio.ensure_future(worker.in_worker(f"tests.stand_ins:{job}", response(), started=str(started)))
        call.at_work = started
        return call

    async def all_at_work(self, calls):
        async with asyncio.timeout(self.SLACK):
            while not all(call.at_work.exists() for call in calls):
                await asyncio.sleep(0.01)

    async def ends(self, calls, within):
        """What each call raised. Fails if one is still there after `within` seconds, instead of waiting for it."""
        _, waiting = await asyncio.wait(calls, timeout=within)
        self.assertFalse(waiting, f"{len(waiting)} of {len(calls)} calls did not end")
        return [None if call.cancelled() else call.exception() for call in calls]

    async def an_ordinary_call_is_answered(self):
        call = self.call("size")
        self.assertEqual(await self.ends([call], self.SLACK + worker.SECONDS), [None], "no turn left")
        self.assertEqual(call.result(), len(response().content))

    def assertRefused(self, errors_):
        self.assertEqual([getattr(e, "code", e) for e in errors_], ["page_too_complex"] * worker.AT_ONCE)

    async def test_an_answer_that_is_too_large(self):
        with self.kills_that_take(self.KILL_TAKES):
            calls = [self.call("big_answer") for _ in range(worker.AT_ONCE)]
            self.assertRefused(await self.ends(calls, worker.SECONDS + worker.END_SECONDS + self.SLACK))
            await self.an_ordinary_call_is_answered()

    async def test_the_time_runs_out_during_the_answer(self):
        with self.kills_that_take(self.KILL_TAKES):
            with mock.patch.object(worker, "SECONDS", 2.0), mock.patch.object(worker, "MAX_RESULT", 10 ** 9):
                calls = [self.call("answer_without_end") for _ in range(worker.AT_ONCE)]
                self.assertRefused(await self.ends(calls, worker.SECONDS + worker.END_SECONDS + self.SLACK))
                self.assertTrue(all(call.at_work.exists() for call in calls))  # control: they were at it
            await self.an_ordinary_call_is_answered()

    async def test_the_caller_leaves_during_the_answer(self):
        with self.kills_that_take(self.KILL_TAKES) as started, mock.patch.object(worker, "MAX_RESULT", 10 ** 9):
            calls = [self.call("answer_without_end") for _ in range(worker.AT_ONCE)]
            await self.all_at_work(calls)
            for call in calls:
                call.cancel()
            await self.ends(calls, worker.END_SECONDS + self.SLACK)
            self.assertTrue(all(call.cancelled() for call in calls))
            self.assertTrue(all(map(gone, started)))
            await self.an_ordinary_call_is_answered()

    async def test_a_worker_dies_during_the_answer(self):
        calls = [self.call("die_while_answering") for _ in range(worker.AT_ONCE)]
        self.assertRefused(await self.ends(calls, worker.SECONDS + worker.END_SECONDS + self.SLACK))
        self.assertTrue(all(call.at_work.exists() for call in calls))
        await self.an_ordinary_call_is_answered()

    async def test_the_pipe_stays_open_after_the_worker(self):
        with mock.patch.object(worker, "SECONDS", 2.0):
            calls = [self.call("share_the_pipe") for _ in range(worker.AT_ONCE)]
            self.assertRefused(await self.ends(calls, worker.SECONDS + worker.END_SECONDS + self.SLACK))
            self.assertTrue(all(call.at_work.exists() for call in calls))
        await self.an_ordinary_call_is_answered()

    async def test_a_worker_that_does_not_die(self):
        with self.kills_that_take(None) as started:
            with mock.patch.object(worker, "SECONDS", 1.0), self.assertLogs("mcp_server", "ERROR") as logs:
                calls = [self.call("wait") for _ in range(worker.AT_ONCE)]
                self.assertRefused(await self.ends(calls, worker.SECONDS + worker.END_SECONDS + self.SLACK))
            self.assertEqual(["still there" in line for line in logs.output], [True] * worker.AT_ONCE)
            await self.an_ordinary_call_is_answered()
            self.assertFalse(any(map(gone, started[:worker.AT_ONCE])))  # control: they outlived all this

    async def test_the_caller_leaves_and_the_worker_does_not_die(self):
        for times in (1, 2):  # the second time while the first is still being dealt with
            with self.subTest(times=times), self.kills_that_take(None):
                with self.assertLogs("mcp_server", "ERROR") if times == 1 else contextlib.nullcontext():
                    calls = [self.call("wait") for _ in range(worker.AT_ONCE)]
                    await self.all_at_work(calls)
                    for _ in range(times):
                        for call in calls:
                            call.cancel()
                        await asyncio.sleep(0.1)
                    await self.ends(calls, worker.END_SECONDS + self.SLACK)
                await self.an_ordinary_call_is_answered()

    async def test_the_caller_leaves_while_the_worker_starts(self):
        with processes() as started:
            for steps in range(25):  # of the event loop: wherever in the start that may be
                with self.subTest(steps=steps):
                    calls = [self.call("wait") for _ in range(worker.AT_ONCE)]
                    for _ in range(steps):
                        await asyncio.sleep(0)
                    for call in calls:
                        call.cancel()
                    await self.ends(calls, worker.END_SECONDS + self.SLACK)
            self.assertGreater(len(started), worker.AT_ONCE)
            self.assertTrue(all(map(gone, started)))
            await self.an_ordinary_call_is_answered()

    async def test_a_start_that_takes_too_long(self):
        """The worker is killed before asyncio has taken note of its pipes."""
        loop = asyncio.get_running_loop()
        connect = loop.connect_read_pipe

        async def slowly(*args):
            connected = await connect(*args)
            await asyncio.sleep(1.0)
            return connected

        for leaves in (True, False):
            # The turn does not wait for the time limit when the worker is gone: 30 seconds would be too late here.
            with self.subTest(leaves=leaves), processes() as started, mock.patch.object(worker, "END_SECONDS", 30):
                with mock.patch.object(loop, "connect_read_pipe", slowly), mock.patch.object(worker, "SECONDS", 0.5):
                    calls = [self.call("wait") for _ in range(worker.AT_ONCE)]
                    if leaves:
                        while len(started) < worker.AT_ONCE:
                            await asyncio.sleep(0.01)
                        for call in calls:
                            call.cancel()
                    raised = await self.ends(calls, worker.SECONDS + self.SLACK)
                if leaves:
                    self.assertTrue(all(call.cancelled() for call in calls))
                else:
                    self.assertRefused(raised)
                self.assertTrue(all(map(gone, started)))
                await self.an_ordinary_call_is_answered()
        await asyncio.sleep(1.0)
        self.assertEqual(asyncio.all_tasks(), {asyncio.current_task()})  # nothing waits on for those workers

    async def test_a_worker_that_takes_its_time_to_exit_after_the_answer(self):
        calls = [self.call("exit_late") for _ in range(worker.AT_ONCE)]
        self.assertEqual(await self.ends(calls, worker.SECONDS + self.SLACK), [None] * worker.AT_ONCE)
        self.assertEqual([call.result() for call in calls], ["late"] * worker.AT_ONCE)

    async def test_a_worker_that_cannot_be_started(self):
        with mock.patch.object(subprocess, "Popen", side_effect=BlockingIOError("no more processes")):
            calls = [self.call("size") for _ in range(worker.AT_ONCE + 1)]
            raised = await self.ends(calls, self.SLACK)
        self.assertEqual({type(e) for e in raised}, {BlockingIOError})
        await self.an_ordinary_call_is_answered()


class Charsets(unittest.IsolatedAsyncioTestCase):
    async def test_the_server_leaves_the_content_type_to_the_worker(self):
        """Early versions of Python 3.12 take more than two seconds to read all of the second one."""
        for start, title in (("text/html; charset=windows-1251", "\u043f\u0440\u0438\u0432\u0435\u0442"),
                             ('text/html;"' + ";" * 95_000, "T")):
            charset = "windows-1251" if "charset" in start else "utf-8"
            page = _html(f"<title>{title}</title>".encode(charset), **{"content-type": start})
            with self.subTest(start[:40]), net(**{"a.example": page}):
                with mock.patch.object(email.message.Message, "get_content_charset", side_effect=AssertionError):
                    self.assertEqual((await scraper.scrape("https://a.example/"))["title"], title)

    def test_only_the_start_of_a_content_type_is_read(self):
        self.assertEqual(named_in("text/html; charset=Big5"), "big5")
        self.assertIsNone(named_in(""))
        self.assertIsNone(named_in("text/html;" + " " * 1_000 + "charset=big5"))
        with mock.patch.object(email.message.Message, "__setitem__") as given:
            with mock.patch.object(email.message.Message, "get_content_charset"):
                named_in('text/html;"' + ";" * 95_000)
        self.assertLessEqual(len(given.call_args.args[1]), 1_000)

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
