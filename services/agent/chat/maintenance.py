"""chat/maintenance.py — scheduled hygiene for decision cards (CHAT-UX P1
follow-up). Registered as the hourly arq cron 'cleanup_ui_actions' (:23) in
job_queue/worker.py; the SQL lives in chat/repo.cleanup:

  * open cards past expires_at → 'expired' (bounded batch)
  * closed cards older than 90 days deleted (decision_log keeps who decided)
  * expired pending Change-text / numbered-reply entries dropped

One worker per tick (cron_lock leader), 2s lock / 5s statement timeouts.
"""
from __future__ import annotations

from observability.logging import get_logger

log = get_logger(__name__)


async def cleanup_ui_actions(ctx) -> dict:
    from job_queue.cron_lock import try_acquire_cron_lock  # noqa: PLC0415
    if not try_acquire_cron_lock("cleanup_ui_actions", ttl_seconds=1800):
        return {"skipped": "leader_lock"}
    try:
        from chat import repo  # noqa: PLC0415
        out = repo.cleanup()
        from v2 import prompt_capture as _pcap  # noqa: PLC0415
        out.update(_pcap.prune_for_cron())  # SQ_PROMPT_CAPTURE_RETENTION_D (captures older than N days)
        if any(out.values()):
            log.info("chat_cleanup_ui_actions", **out)
        return out
    except Exception as e:  # a missing table in an old env must not kill the worker
        log.warning("chat_cleanup_ui_actions_failed", error=str(e)[:200])
        return {"error": str(e)[:200]}
