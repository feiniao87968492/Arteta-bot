import threading
from contextlib import contextmanager
from contextvars import ContextVar


_WRITE_GUARD = ContextVar("behavior_policy_write_guard", default=None)


class PolicyWriteCancelled(RuntimeError):
    pass


class WriteGuard:
    def __init__(self):
        self.cancelled = threading.Event()

    def check(self):
        if self.cancelled.is_set():
            raise PolicyWriteCancelled("policy update cancelled before commit; do not automatically replay")


@contextmanager
def guarded_write(guard):
    token = _WRITE_GUARD.set(guard)
    try:
        guard.check()
        yield
    finally:
        _WRITE_GUARD.reset(token)


def check_write_allowed():
    guard = _WRITE_GUARD.get()
    if guard is not None:
        guard.check()
