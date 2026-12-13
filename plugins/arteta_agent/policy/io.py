import asyncio
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context

from . import store


POLICY_IO_TIMEOUT_SECONDS = 1.0


class PolicyIOCapacityError(OSError):
    pass


class PolicyIO:
    def __init__(self, workers=4):
        self.executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="arteta-policy")
        self.capacity = threading.BoundedSemaphore(workers)

    async def run(self, operation, timeout):
        if not self.capacity.acquire(blocking=False):
            raise PolicyIOCapacityError("policy I/O capacity unavailable")
        try:
            future = self.executor.submit(copy_context().run, operation)
        except BaseException:
            self.capacity.release()
            raise
        future.add_done_callback(lambda done: self.capacity.release())
        wrapped = asyncio.wrap_future(future)
        wrapped.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
        return await asyncio.wait_for(asyncio.shield(wrapped), timeout=timeout)


_IO = PolicyIO()


async def read_policy(operation):
    deadline = asyncio.get_running_loop().time() + POLICY_IO_TIMEOUT_SECONDS
    for attempt in range(3):
        try:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise asyncio.TimeoutError()
            return await _IO.run(operation, timeout=remaining)
        except sqlite3.OperationalError as error:
            if not store.is_busy_error(error) or attempt == 2:
                raise
            await asyncio.sleep(0.02 * (attempt + 1))
