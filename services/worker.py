"""Everything that looks inside a fetched page runs here: one process per call, with a hard limit on time and memory.

A page is a stranger's input to a dozen parsers (gzip, charsets, HTML, JSON), and each has slow or hungry
inputs nobody has listed. So the server only passes bytes along: when the worker is over a limit it is killed,
and the caller gets a normal error.
"""
import asyncio
import importlib
import json
import os
import sys
import weakref
from pathlib import Path
from typing import Any

import httpx

from .charsets import decode
from .errors import Refused, Unavailable
from .fetch import decompress

SECONDS = 5.0               # from start to answer, whatever else the machine is doing
MEMORY = 512 * 1024 * 1024  # address space; an empty worker takes about 50 MB of it
MAX_RESULT = 10_000_000     # bytes: the server itself has to read this
AT_ONCE = 2                 # workers; further calls wait for their turn, which does not count as their time

_ROOT = str(Path(__file__).resolve().parent.parent)
_START = f"import sys; sys.path.insert(0, {_ROOT!r}); from services.worker import main; main()"
_ENVIRONMENT = ("PATH", "PYTHONPATH", "PYTHONHOME", "LD_LIBRARY_PATH", "LANG", "SYSTEMROOT")  # no secrets
_slots: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()  # a semaphore belongs to one event loop


def _too_much(detail: str) -> Refused:
    return Refused("page_too_complex", detail)


async def in_worker(job: str, resp: httpx.Response, **arguments: Any) -> Any:
    """What `job` ("module:function") returns for (text, size in bytes, **arguments). Both ways it must fit in JSON.

    Raises what the job raised if that was Refused, Unavailable, ValueError or RuntimeError, and Refused when
    it went over a limit.
    """
    pages = [*resp.history, resp]  # a redirect's body counts against the size limit too
    request = json.dumps({
        "job": job, "arguments": arguments, "charset": resp.charset_encoding,
        "bodies": [[len(page.content), page.extensions["content_encoding"]] for page in pages],
    }).encode() + b"\n" + b"".join(page.content for page in pages)

    slots = _slots.setdefault(asyncio.get_running_loop(), asyncio.Semaphore(AT_ONCE))
    async with slots:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", _START, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            env={name: os.environ[name] for name in _ENVIRONMENT if name in os.environ},
        )
        try:
            async with asyncio.timeout(SECONDS):
                answer = await _exchange(process, request)
                await process.wait()
        except TimeoutError as e:
            raise _too_much(f"{job} took more than {SECONDS} seconds") from e
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()

    if process.returncode < 0:  # the kernel ended it: processor time or memory
        raise _too_much(f"{job} was ended by signal {-process.returncode}")
    if process.returncode or not answer:
        raise RuntimeError(f"{job}: the worker ended with {process.returncode} and no answer")
    outcome, value = json.loads(answer.decode("utf-8", "surrogatepass"))
    if outcome == "result":
        return value
    code, detail = value
    raise {"Refused": Refused, "Unavailable": Unavailable}[outcome](code, detail) if code else \
        {"ValueError": ValueError, "RuntimeError": RuntimeError}.get(outcome, Exception)(detail)


async def _exchange(process: asyncio.subprocess.Process, request: bytes) -> bytes:
    try:
        process.stdin.write(request)
        await process.stdin.drain()
        process.stdin.close()
    except (BrokenPipeError, ConnectionResetError):
        pass  # it ended early: its exit code says why
    answer = bytearray()
    while part := await process.stdout.read(1 << 20):
        answer += part
        if len(answer) > MAX_RESULT:
            raise _too_much(f"The result is larger than {MAX_RESULT} bytes")
    return bytes(answer)


# --- inside the worker ---------------------------------------------------------------------------------------


def _limit_this_process() -> None:
    try:
        import resource
    except ImportError:  # Windows has no such limits; there the server's own clock is the only one
        return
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
    return job(decode(page, request["charset"]), len(page), **request["arguments"])


def main() -> None:
    _limit_this_process()
    try:
        answer = ["result", _run(sys.stdin.buffer)]
        encoded = json.dumps(answer, ensure_ascii=False).encode("utf-8", "surrogatepass")
    except MemoryError:
        answer = encoded = None  # room for the few bytes below
        encoded = json.dumps(["Refused", ["page_too_complex", f"More than {MEMORY} bytes of memory"]]).encode()
    except Exception as e:
        kind = next((c.__name__ for c in (Refused, Unavailable, ValueError, RuntimeError) if isinstance(e, c)), "")
        encoded = json.dumps([kind, [getattr(e, "code", ""), str(e) or repr(e)]]).encode()
    sys.stdout.buffer.write(encoded)
    sys.stdout.buffer.flush()
    os._exit(0)  # the kernel frees the tree faster than Python does
