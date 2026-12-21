"""
request_queue.py — Token bucket rate limiter for Anthropic API calls.
Prevents burst 429s by queuing requests and spacing them out.

Usage:
    from agent.request_queue import enqueue_llm_call

    result = await enqueue_llm_call(
        factory=lambda: some_llm_coroutine(),
        label="my_analysis",
    )
"""
import asyncio
import time
from typing import Awaitable, Callable, TypeVar

T = TypeVar("T")

_QUEUE: asyncio.Queue = None
_WORKER_STARTED = False

# Anthropic free tier: ~50k tokens/min ≈ 1 request per 2 seconds (safe default)
REQUEST_INTERVAL_S = 2.0


async def _get_queue() -> asyncio.Queue:
    global _QUEUE
    if _QUEUE is None:
        _QUEUE = asyncio.Queue()
    return _QUEUE


async def enqueue_llm_call(factory: Callable[[], Awaitable[T]], label: str = "") -> T:
    """
    Queue an LLM call. Spaces requests out to avoid burst 429s.
    Use this instead of calling LLM directly in high-concurrency paths
    (e.g. cross-project analysis that fans out N simultaneous calls).

    Args:
        factory: async callable that returns the LLM result
        label:   optional label for logging

    Returns:
        Whatever factory() returns
    """
    queue = await _get_queue()
    loop = asyncio.get_event_loop()
    future: asyncio.Future = loop.create_future()
    await queue.put((factory, future, label))
    await _ensure_worker()
    return await future


async def _ensure_worker():
    global _WORKER_STARTED
    if not _WORKER_STARTED:
        _WORKER_STARTED = True
        asyncio.create_task(_worker())


async def _worker():
    """Single serial worker — processes queue one call at a time with spacing."""
    global _WORKER_STARTED
    queue = await _get_queue()
    last_call = 0.0

    while True:
        try:
            factory, future, label = await asyncio.wait_for(queue.get(), timeout=30)
        except asyncio.TimeoutError:
            # Queue idle for 30s — shut down worker; it'll restart on next enqueue
            _WORKER_STARTED = False
            return

        # Enforce minimum spacing between calls
        elapsed = time.time() - last_call
        if elapsed < REQUEST_INTERVAL_S:
            await asyncio.sleep(REQUEST_INTERVAL_S - elapsed)

        last_call = time.time()
        if label:
            print(f"[request_queue] executing: {label}")

        try:
            result = await factory()
            if not future.done():
                future.set_result(result)
        except Exception as e:
            if not future.done():
                future.set_exception(e)
        finally:
            queue.task_done()
