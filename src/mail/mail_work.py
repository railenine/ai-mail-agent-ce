"""Bound CPU-intensive mail parsing and keep waiting MIME payloads out of the executor."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from weakref import WeakValueDictionary

_WORKERS = 2
_MAX_WAITING = 8
_pool = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="mail-parse")
_limits = WeakValueDictionary()


class _Slots:
    def __init__(self):
        self.workers = asyncio.Semaphore(_WORKERS)
        self.waiting = 0


async def run_mail_work(fn, /, *args):
    """Apply backpressure before submitting. Cancelled callers cannot free a busy worker."""
    loop = asyncio.get_running_loop()
    slots = _limits.get(loop)
    if slots is None:
        slots = _limits[loop] = _Slots()
    if slots.waiting >= _MAX_WAITING:
        raise ConnectionError("Mail parser queue is full")
    slots.waiting += 1
    try:
        await slots.workers.acquire()
    finally:
        slots.waiting -= 1
    try:
        job = loop.run_in_executor(_pool, copy_context().run, fn, *args)
    except BaseException:
        slots.workers.release()
        raise

    def finished(future):
        slots.workers.release()
        if not future.cancelled():
            future.exception()  # Observe failures even when the caller disconnected.

    job.add_done_callback(finished)
    return await asyncio.shield(job)
