"""Jobs for services/worker.py, most of which never end well, each in a way no list of bad pages would name."""
import os
import signal
import sys
import time


def size(text, size, **_):
    return size  # the control: this one ends well


def exit_late(text, size, **_):
    sys.stdout.buffer.write(b'["result", "late"]')
    sys.stdout.buffer.flush()
    os.close(sys.stdout.fileno())
    time.sleep(0.3)
    os._exit(0)


def wait(text, size, started=None, **_):
    if started:
        open(started, "a").close()  # tells the test that the worker is at work
    time.sleep(60)


def _answer_without_end(started):
    while True:
        sys.stdout.buffer.write(b"x" * 65_536)
        sys.stdout.buffer.flush()
        open(started, "a").close()  # tells the test that the answer is on its way
        yield time.sleep(0.005)


def answer_without_end(text, size, started, **_):
    for _ in _answer_without_end(started):
        pass


def die_while_answering(text, size, started, **_):
    for part, _ in enumerate(_answer_without_end(started)):
        if part == 10:
            os.kill(os.getpid(), signal.SIGKILL)


def share_the_pipe(text, size, started, **_):
    """Another process keeps the pipe of the answer open until the test removes `started`."""
    open(started, "a").close()
    if os.fork() == 0:
        while os.path.exists(started):
            time.sleep(0.05)
        os._exit(0)
    time.sleep(60)


def loop(text, size, **_):
    while True:
        pass


def loop_in_c(text, size, **_):
    return len(str(9 ** (9 ** 9)))  # one call that never comes back to Python


# Four times what a worker may have, and no more: where the system does not enforce that, as on macOS, these come
# back with an answer and the test fails, instead of taking the machine down.
def allocate(text, size, **_):
    kept = []
    while len(kept) < 2_000:
        kept.append(bytearray(1_000_000))
    return len(kept)


def allocate_at_once(text, size, **_):
    return len(bytearray(2_000_000_000))


def big_answer(text, size, **_):
    return "x" * 50_000_000


def crash(text, size, **_):
    os.abort()


def our_mistake(text, size, **_):
    raise KeyError("ours")


def environment(text, size, **_):
    return sorted(os.environ)
