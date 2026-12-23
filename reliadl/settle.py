"""Waiting for work that must not be abandoned half way, even when cancelled."""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable, TypeVar

from reliadl.logger import get_logger

T = TypeVar("T")

logger = get_logger("reliadl.settle")


async def settle(work: Awaitable[T]) -> T:
    """
    Await ``work`` to its end, and only then honour any cancellation.

    Cancelling a task that awaits ``to_thread`` abandons the thread: it goes on
    writing a file or saving a state that the caller believes is finished with.
    The event loop stays free while waiting, and further cancellations do not cut
    the wait short, so ``work`` has to be something that ends by itself soon.
    """
    task = asyncio.ensure_future(work)
    cancelled = False
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        error = None if task.cancelled() else task.exception()
        if error is not None:
            # The cancellation takes precedence, so this is the only trace of it.
            logger.warning("settle.failure_dropped", error=str(error), error_type=type(error).__name__)
        raise asyncio.CancelledError
    return task.result()


async def settle_in_thread(func: Callable[..., T], *args: Any) -> T:
    """Run short blocking work in a thread that is never left behind."""
    return await settle(asyncio.to_thread(func, *args))
