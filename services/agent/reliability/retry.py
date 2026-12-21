"""
reliability/retry.py — Retry with exponential backoff (tenacity).

Usage:
    from reliability.retry import retry_transient

    @retry_transient
    async def call_external_api(): ...

    # Custom attempts:
    @retry_transient(attempts=5)
    async def flaky_call(): ...
"""
from __future__ import annotations

import asyncio
import logging

from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

_log = logging.getLogger("squadcode.reliability")


def _transient_exceptions() -> tuple:
    base = (ConnectionError, TimeoutError, asyncio.TimeoutError, OSError)
    try:
        import httpx
        return base + (httpx.ConnectError, httpx.ReadTimeout, httpx.ConnectTimeout, httpx.RemoteProtocolError)
    except ImportError:
        return base


def retry_transient(func=None, *, attempts: int = 3, min_wait: float = 1.0, max_wait: float = 10.0):
    """
    Retry on transient network errors with exponential backoff.
    Does NOT retry on 4xx/5xx — those are explicit server responses.

    Usable as plain decorator or with kwargs:
        @retry_transient
        @retry_transient(attempts=5, min_wait=2)
    """
    decorator = retry(
        retry=retry_if_exception_type(_transient_exceptions()),
        stop=stop_after_attempt(attempts),
        wait=wait_exponential(multiplier=1, min=min_wait, max=max_wait),
        before_sleep=before_sleep_log(_log, logging.WARNING),
        reraise=True,
    )
    if func is not None:
        return decorator(func)
    return decorator
