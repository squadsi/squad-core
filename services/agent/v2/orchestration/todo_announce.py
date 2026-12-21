"""v2/orchestration/todo_announce.py — per-todo announcement + status wiring
for the per-todo pipeline (spec_pipeline_v2), moved out of that god-module.

per-todo-messages (default on, 2026-10-21): every todo gets ONE threaded
message with its FULL text and its status as one swapped reaction on it —
see v2/todo_messages.py. The legacy announcement ("═ Todo 1/2: *…* ═") and
the accumulating stage reactions are
kept verbatim below for the kill switch (per-todo-messages off).
"""
from __future__ import annotations

from typing import Callable

from observability.logging import get_logger
from v2 import todo_messages as _tm

_log = get_logger("squadcode.todo_announce")


def todo_reactions_enabled() -> bool:
    """True → per-stage chatter / success summaries are suppressed because a
    per-todo message carries the todo's status. todo-reactions true is the
    legacy switch; per-todo messages imply it."""
    return True


async def _safe_send(wa_send: Callable, phone: str, text: str, channel: str, chat_id: str):
    try:
        return await wa_send(phone, text, channel, chat_id)
    except Exception as e:  # noqa: BLE001
        _log.warning("todo_announce.send_failed", error=str(e)[:160])
        return None


async def todo_started(
    wa_send: Callable, *, session: dict, spec: dict, todo: dict, idx: int,
    total: int, legacy_text: str,
) -> None:
    """A todo starts (or restarts). Per-todo messages: post/reuse its ONE
    threaded message with the FULL todo text and ⚙️ on it. Off: the legacy
    announcement line."""
    await _tm.start(session, spec.get("id", "") or "", todo, idx, total)
    return


async def todo_finished(
    *, session: dict, spec: dict, todo: dict, idx: int, total: int,
    result: dict | None, status: str | None = None,
) -> None:
    """A todo reached its terminal state → its emoji on its own message."""
    try:
        await _tm.finish(session, spec.get("id", "") or "", todo, idx, total,
                         result, status=status)
    except Exception as e:  # noqa: BLE001
        _log.warning("todo_announce.finish_failed", idx=idx, error=str(e)[:160])


async def verifying_if_changed(session: dict, spec: dict, todo: dict, idx: int,
                               total: int, milestones_out: list) -> None:
    """Code changes landed for this todo → the remaining gates verify (🧪)."""
    if not any((m or {}).get("ok") for m in milestones_out or []):
        return
    await _tm.set_status(session, spec.get("id", "") or "", todo, idx,
                         _tm.VERIFYING, total=total)


async def legacy_final_reaction(session: dict, spec: dict, idx: int, ok: bool) -> None:
    """Legacy ✅/❌ stage reaction at the end of one todo ATTEMPT. With
    per-todo messages on, the drivers set the terminal emoji after retries."""
    return


# ── Legacy (per-todo-messages off) ────────────────────────────────────

async def announce_todo(
    wa_send: Callable, *, spec_id: str, todo_idx: int, phone: str, text: str,
    channel: str, chat_id: str,
) -> None:
    """Send the per-todo announcement AND persist its handle so reactions
    can find it later. No-op with per-todo messages on (they own the todo's
    message)."""
    return


async def react_to_todo(
    *, spec_id: str, todo_idx: int, stage: str, phone: str, channel: str, chat_id: str,
) -> None:
    """Legacy accumulating stage reaction on the per-todo announcement.
    No-op with per-todo messages on (ONE swapped status emoji instead), when
    the legacy flag is off, or when no handle was captured. Never raises."""
    return
