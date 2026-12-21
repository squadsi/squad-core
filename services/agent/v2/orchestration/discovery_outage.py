"""v2/orchestration/discovery_outage.py — discovery provider-outage handling.

2026-10-20 incident (DeepSeek "Insufficient Balance"): when EVERY model in the
discovery chain fails for PROVIDER reasons, the customer must get a short,
honest "temporary problem on our side — your request is saved, no need to
rephrase" message, never the ungrounded "couldn't pinpoint where in the code"
clarification. Lives outside spec_orchestrator (god-module ratchet).

"""
from __future__ import annotations

import time
from typing import Any

from observability.logging import get_logger
from v2.llm_provider_errors import (
    provider_outage_message,
    report_is_llm_failure,
)

_log = get_logger("squadcode.discovery.outage")


def is_provider_outage(report: Any) -> bool:
    """All discovery models failed for provider reasons (flag-gated)."""
    return bool(
        not getattr(report, "ok", True)
        and getattr(report, "provider_failure", False)
    )


def suppress_clarify(report: Any, sid: str = "") -> bool:
    """True when discovery is empty because the LLM CALL failed — the
    "where in the code?" clarification must not be synthesised."""
    if not report_is_llm_failure(report):
        return False
    _log.warning("discovery.clarify_suppressed_llm_failure", sid=(sid or "")[:12],
                 error=(getattr(report, "error", "") or "")[:200])
    return True


def is_additive_todo(text: str) -> bool:
    """Never-raising wrapper over planning.additive_todo.is_additive_todo."""
    try:
        from v2.agents.planning.additive_todo import is_additive_todo as _impl  # noqa: PLC0415
        return bool(_impl(text))
    except Exception as err:  # noqa: BLE001
        _log.debug("additive_detect_skipped", error=str(err)[:120])
        return False


async def handle_provider_outage(
    orch: Any, sid: str, text: str, phone: str, channel: str,
    chat_id: str, report: Any,
) -> bool:
    """Send the honest outage message (ar/en), persist the request + a
    retryable failure marker on the session (failure_reason /
    failure_retryable / retry_message — so ops or a later retry can replay
    it), and close the session 'failed' so the customer's re-send starts
    clean. The founder payment alert fires independently (cost.litellm_hook).
    Returns True (handled — never fall through to a blind spec_gen).
    Never raises."""
    from v2.orchestration import session_manager  # noqa: PLC0415
    err = (getattr(report, "error", "") or "")
    _log.error("discovery.provider_outage", sid=sid[:12], error=err[:300])
    try:
        session_manager.update(sid, data={
            "discovery_in_flight": False,
            "discovery_finished_at": time.time(),
            "discovery_validator_warnings": err[:400],
            "failure_reason": "llm_provider_unavailable",
            "failure_retryable": True,
            "retry_message": text or "",
        })
    except Exception as e:  # noqa: BLE001
        _log.warning("discovery.provider_outage_persist_failed", sid=sid[:12], error=str(e)[:160])
    try:
        lang = orch._user_lang_for(phone)
    except Exception as e:  # noqa: BLE001
        _log.warning("discovery.provider_outage_lang_failed", error=str(e)[:160])
        lang = "en"
    try:
        await orch.wa_send(phone, provider_outage_message(lang), channel, chat_id)
    except Exception as e:  # noqa: BLE001
        _log.warning("discovery.provider_outage_send_failed", sid=sid[:12], error=str(e)[:160])
    try:
        session_manager.close(sid, "failed")
    except Exception as e:  # noqa: BLE001
        _log.warning("discovery.provider_outage_close_failed", sid=sid[:12], error=str(e)[:160])
    return True
