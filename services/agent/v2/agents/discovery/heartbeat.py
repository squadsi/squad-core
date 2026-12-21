"""Discovery heartbeat — proof of life every N seconds.

Sleeps the interval FIRST so a sub-N-second discovery sends zero
heartbeats (no chat noise on quick runs). Failures inside the
heartbeat coroutine are swallowed — heartbeats must never kill
the actual discovery.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Optional


class Heartbeat:
    def __init__(
        self,
        *,
        send: Optional[Callable[[str], Awaitable[None]]],
        interval_s: float = 10.0,
        language: str = "en",
    ) -> None:
        self.send = send
        self.interval_s = interval_s
        self.language = language
        self.activity = (
            "ما زلت أعمل على الأمر"
            if language.startswith("ar")
            else "still working on it"
        )
        self._task: Optional[asyncio.Task] = None

    def set(self, activity: str) -> None:
        if activity:
            self.activity = activity[:160]

    def start(self) -> None:
        if self.send is not None:
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    async def _loop(self) -> None:
        # todo-reactions gate: when the per-todo reactions UX is on,
        # pre-spec phase is silent — the spec card is the first visible
        # signal. Discovery still runs (LLM heartbeat is for the CUSTOMER,
        # not the discovery loop itself), just without channel chatter.
        while True:
            try:
                await asyncio.sleep(self.interval_s)
            except asyncio.CancelledError:
                return
            continue
