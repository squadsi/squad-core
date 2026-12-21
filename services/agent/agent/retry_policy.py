"""
retry_policy.py — Unified retry policy. Single source of truth.

Replaces scattered retry loops in main.py, run_agent, etc.
All retry behavior is defined here.
"""
import asyncio
from typing import Awaitable, Callable, Optional, TypeVar

from .errors import AgentError, AllModelsExhaustedError, RecursionLimitError

T = TypeVar("T")

# Error codes that are safe to retry
RETRY_CODES = {"rate_limit", "server_error", "tool_error"}

# Backoff in seconds (0-indexed by attempt number)
BACKOFF_SECONDS = [0, 10, 30, 60]


class RetryPolicy:
    """
    Centralized retry logic with backoff.

    Usage:
        result = await RetryPolicy.run(
            lambda: run_agent(...),
            max_attempts=3,
            label="cross_project_analysis"
        )
    """

    @staticmethod
    def should_retry(error: Exception) -> bool:
        """Decide if an error warrants a retry."""
        if isinstance(error, (RecursionLimitError, AllModelsExhaustedError)):
            return False
        if isinstance(error, AgentError):
            return error.code in RETRY_CODES
        # Raw exceptions — check message
        msg = str(error).lower()
        if "500" in msg or "internal server error" in msg or "api_error" in msg:
            return True
        if "429" in msg or "rate limit" in msg or "rate_limit" in msg:
            return True
        if "overloaded" in msg or "capacity" in msg:
            return True
        return False

    @staticmethod
    async def run(
        factory: Callable[[], Awaitable[T]],
        max_attempts: int = 3,
        label: str = "operation",
        on_retry: Optional[Callable] = None,
    ) -> T:
        """
        Run async factory with retry + exponential backoff.
        factory: zero-argument callable returning a coroutine.
        Each attempt calls factory() fresh.
        """
        last_err: Optional[Exception] = None

        for attempt in range(max_attempts):
            if attempt > 0:
                wait = BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)]
                print(f"[retry] {label} attempt {attempt + 1}/{max_attempts}, waiting {wait}s...")
                await asyncio.sleep(wait)

            try:
                return await factory()

            except RecursionLimitError:
                raise  # never retry recursion errors

            except AllModelsExhaustedError:
                raise  # never retry exhausted

            except Exception as e:
                last_err = e
                if not RetryPolicy.should_retry(e):
                    raise  # non-retryable — propagate immediately
                print(f"[retry] {label} attempt {attempt + 1} failed (retryable): {type(e).__name__}: {str(e)[:100]}")
                if on_retry:
                    try:
                        on_retry(attempt, e)
                    except Exception:
                        pass

        # All attempts exhausted
        if last_err:
            raise last_err
        raise RuntimeError(f"[retry] {label}: all {max_attempts} attempts failed with no error captured")
