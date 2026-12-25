"""Everything that looks inside a fetched page runs here: one process per call, with a hard limit on time and memory.

A page is a stranger's input to a dozen parsers (gzip, charsets, HTML, JSON), and each has slow or hungry
inputs nobody has listed. So the server only passes bytes along: when the worker is over a limit it is killed,
and the caller gets a normal error.
"""
import asyncio
import importlib
import json
import logging
import os
import sys
import traceback
import weakref
from pathlib import Path
from typing import Any

import httpx

from .charsets import decode, named_in
from .errors import Refused, Unavailable
from .fetch import decompress

SECONDS = 5.0               # from start to answer, whatever else the machine is doing
END_SECONDS = 2.0           # after that, for a killed worker to be gone; then the next call gets its turn anyway
MEMORY = 512 * 1024 * 1024  # address space; an empty worker takes about 50 MB of it
MAX_RESULT = 10_000_000     # bytes: the server itself has to read this
AT_ONCE = 2                 # workers; further calls wait for their turn, which does not count as their time
MAX_TRACE = 10_000          # characters of a worker's traceback that go to the log

_ROOT = str(Path(__file__).resolve().parent.parent)
_START = f"import sys; sys.path.insert(0, {_ROOT!r}); from services.worker import main; main()"
_ENVIRONMENT = ("PATH", "PYTHONPATH", "PYTHONHOME", "LD_LIBRARY_PATH", "LANG", "SYSTEMROOT")  # no secrets
log = logging.getLogger("mcp_server")
_slots: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()  # a semaphore belongs to one event loop


def _too_much(detail: str) -> Refused:
    return Refused("page_too_complex", detail)


class _Worker(asyncio.SubprocessProtocol):
    """One worker as the server sees it: its answer so far, the end of that answer, and the end of the process.

    asyncio's own Process ties these together: on Python 3.12 its wait() also waits for the end of the pipe, which
    does not come when nobody reads on. Here nothing waits for a pipe once the worker is no longer wanted.
    """

    def __init__(self) -> None:
        loop = asyncio.get_running_loop()
        self.answer = bytearray()
        self.answered, self.exited = loop.create_future(), loop.create_future()

    def pipe_data_received(self, fd: int, data: bytes) -> None:
        if len(self.answer) <= MAX_RESULT:
            self.answer += data
        if len(self.answer) > MAX_RESULT:
            self._happened(self.answered)

    def pipe_connection_lost(self, fd: int, exc: Exception | None) -> None:
        if fd == 1:
            self._happened(self.answered)

    def process_exited(self) -> None:
        self._happened(self.exited)

    @staticmethod
    def _happened(event: asyncio.Future) -> None:
        if not event.done():
            event.set_result(None)


async def in_worker(job: str, resp: httpx.Response, **arguments: Any) -> Any:
    """What `job` ("module:function") returns for (text, size in bytes, **arguments). Both ways it must fit in JSON.

    Raises what the job raised if that was Refused, Unavailable, ValueError or RuntimeError, and Refused when
    it went over a limit. However the call ends, its turn is over at most SECONDS + END_SECONDS after it began.
    """
    pages = [*resp.history, resp]  # a redirect's body counts against the size limit too
    request = json.dumps({
        "job": job, "arguments": arguments, "content_type": resp.headers.get("content-type", ""),
        "bodies": [[len(page.content), page.extensions["content_encoding"]] for page in pages],
    }).encode() + b"\n" + b"".join(page.content for page in pages)

    loop = asyncio.get_running_loop()
    async with _slots.setdefault(loop, asyncio.Semaphore(AT_ONCE)):
        worker = _Worker()
        # A task of its own: asyncio waits without a limit for a worker whose start is called off.
        start = loop.create_task(loop.subprocess_exec(
            lambda: worker, sys.executable, "-c", _START, stderr=None,
            env={name: os.environ[name] for name in _ENVIRONMENT if name in os.environ},
        ))
        try:
            async with asyncio.timeout(SECONDS):
                exit_code = await _exchange(start, worker, request)
        except TimeoutError as e:
            raise _too_much(f"{job} took more than {SECONDS} seconds") from e
        finally:
            await _end(start, worker, job)

    if exit_code < 0:  # the kernel ended it: processor time or memory
        raise _too_much(f"{job} was ended by signal {-exit_code}")
    if exit_code or not worker.answer:
        raise RuntimeError(f"{job}: the worker ended with {exit_code} and no answer")
    outcome, value = json.loads(worker.answer.decode("utf-8", "surrogatepass"))
    if outcome == "result":
        return value
    code, detail, trace = value
    if outcome in ("Refused", "Unavailable"):
        raise {"Refused": Refused, "Unavailable": Unavailable}[outcome](code, detail)
    error = {"ValueError": ValueError, "RuntimeError": RuntimeError}.get(outcome, Exception)(detail)
    error.add_note(f"In the worker:\n{trace}")  # printed with the traceback in the log, not part of str(error)
    raise error


async def _exchange(start: asyncio.Task, worker: _Worker, request: bytes) -> int:
    """Sends the request, collects the answer in worker.answer and returns the exit code."""
    transport, _ = await asyncio.shield(start)
    stdin = transport.get_pipe_transport(0)
    stdin.write(request)  # if the worker ended early this goes nowhere, and its exit code says why
    stdin.close()
    await worker.answered
    if len(worker.answer) > MAX_RESULT:
        raise _too_much(f"The result is larger than {MAX_RESULT} bytes")
    await worker.exited
    return transport.get_returncode()


async def _end(start: asyncio.Task, worker: _Worker, job: str) -> None:
    """Sees to it that the worker is gone. Never takes longer than END_SECONDS, and may itself be cancelled."""
    start.cancel()  # still starting: asyncio kills what there is. Already started: does nothing
    gone = {worker.exited}
    if not start.done():
        gone.add(start)
    elif start.cancelled() or start.exception():
        return  # there never was a worker
    else:
        start.result()[0].close()  # kills it if it still runs, and lets go of its pipes
    try:
        done, _ = await asyncio.wait(gone, timeout=END_SECONDS, return_when=asyncio.FIRST_COMPLETED)
        if not done:
            log.error("%s: the worker is still there %s seconds after it was killed", job, END_SECONDS)
    finally:
        start.cancel()  # on Python 3.12 it can go on waiting for a worker that is long gone


# --- inside the worker ---------------------------------------------------------------------------------------


def _limit_this_process() -> None:
    try:
        import resource
    except ImportError:  # Windows has no such limits; there the server's own clock is the only one
        return
    if sys.platform != "darwin":  # macOS refuses this one; anywhere else a refusal must end the worker
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY))
    seconds = int(SECONDS) + 1  # should the server be gone before it could end this process
    resource.setrlimit(resource.RLIMIT_CPU, (seconds, seconds))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def _run(source: Any) -> Any:
    request = json.loads(source.readline())
    bodies = [(source.read(length), encoding) for length, encoding in request["bodies"]]
    for data, encoding in bodies:
        page = decompress(data, encoding)
    del bodies, data
    module, name = request["job"].split(":")
    job = getattr(importlib.import_module(module), name)
    return job(decode(page, named_in(request["content_type"])), len(page), **request["arguments"])


def main() -> None:
    _limit_this_process()
    try:
        answer = ["result", _run(sys.stdin.buffer)]
        encoded = json.dumps(answer, ensure_ascii=False).encode("utf-8", "surrogatepass")
    except MemoryError:
        answer = encoded = None  # room for the few bytes below
        encoded = json.dumps(["Refused", ["page_too_complex", f"More than {MEMORY} bytes of memory", ""]]).encode()
    except Exception as e:
        kind = next((c.__name__ for c in (Refused, Unavailable, ValueError, RuntimeError) if isinstance(e, c)), "")
        encoded = json.dumps([kind, [getattr(e, "code", ""), (kind and str(e)) or repr(e),
                                    traceback.format_exc()[-MAX_TRACE:]]]).encode()
    try:
        sys.stdout.buffer.write(encoded)
        sys.stdout.buffer.flush()
    except OSError:  # the server has stopped listening and is about to end this process
        os._exit(1)
    os._exit(0)  # the kernel frees the tree faster than Python does
