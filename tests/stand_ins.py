"""Jobs for services/worker.py that never end well, each in a way no list of bad pages would name."""


def loop(text, size, **_):
    while True:
        pass


def loop_in_c(text, size, **_):
    return len(str(9 ** (9 ** 9)))  # one call that never comes back to Python


def allocate(text, size, **_):
    kept = []
    while True:
        kept.append(bytearray(1_000_000))


def allocate_at_once(text, size, **_):
    return len(bytearray(100_000_000_000))


def big_answer(text, size, **_):
    return "x" * 50_000_000


def crash(text, size, **_):
    import os
    os.abort()


def our_mistake(text, size, **_):
    raise KeyError("ours")


def environment(text, size, **_):
    import os
    return sorted(os.environ)
