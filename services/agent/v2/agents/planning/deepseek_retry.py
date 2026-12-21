"""DeepSeek before Sonnet on planning RETRIES / re-plans (2026-11-05, Alex
11:33 «الاثنين», after the pinned offline trial: DeepSeek-v4-pro accepted 3/8
replan cases incl. one Sonnet failed 9x in prod; Haiku 0/8).

SQ_PLAN_RETRY_DEEPSEEK_PCT (default 25, 0 = exact legacy) — share of retry /
re-plan todos (planner_tier reason "retry" / "sticky_escalated") whose planning
try goes to DeepSeek first, by a stable todo-id hash. The DeepSeek plan is
judged by the same rules as a Haiku plan (structured submit_plan, real paths, no
BLOCKED / ASK_USER / NO_CHANGES marker, gate) minus the file cap, then by every
product validator downstream (plan_contract_strict, repair / recovery passes —
any of them needed → the plan is abandoned). ANY failure — provider / billing /
quota / auth error, timeout (SQ_PLAN_RETRY_DEEPSEEK_TIMEOUT_S, 300 s), empty
plan, judge or validator reject — falls through to the unchanged Sonnet chain IN
THE SAME planning attempt (no owner-visible failure, no extra retry consumed)
and is sticky per todo (milestone.data.deepseek_retry_failed).

A billing / balance / auth error disables the tier for the rest of the process
(logged once) and trips the chain-walker balance breaker. First-pass planning
never goes to DeepSeek (planner_tier only asks for retry reasons).

Everything here is best-effort: it never raises into the pipeline.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.planner_tier.deepseek")

TIER_DEEPSEEK_RETRY = "deepseek_retry"
TIER_SONNET_AFTER_DEEPSEEK = "sonnet_after_deepseek"
RETRY_REASONS = frozenset({"retry", "sticky_escalated"})
DEFAULT_MODEL = ("openai/deepseek-v4-pro", "deepseek_direct")

_FATAL_MARKERS = (
    "余额不足", "请充值", "insufficient balance", "insufficient_quota", "insufficient_balance",
    "quota", "billing", "payment required", "error code: 402", "status 402", "recharge",
    "error code: 401", "error code: 403", "status 401", "status 403", "unauthorized",
    "authenticationerror", "authentication", "invalid api key", "invalid_api_key",
    "permissiondenied", "permission denied",
)

_disabled: dict = {}          # {"reason": str} once tripped — process window
_disabled_lock = threading.Lock()


def _flag(name: str, default: str, tenant_id: str = "") -> str:
    from v2.agents.planning import planner_tier as _pt  # noqa: PLC0415 — same resolution (flag store → env)
    return _pt._flag(name, default, tenant_id)


def pct(tenant_id: str = "") -> int:
    """SQ_PLAN_RETRY_DEEPSEEK_PCT — 0..100, default 25."""
    try:
        return max(0, min(100, int(float(_flag("SQ_PLAN_RETRY_DEEPSEEK_PCT", "25", tenant_id)))))
    except ValueError as e:
        _log.warning("deepseek_retry_bad_pct", error=str(e)[:80])
        return 0


def timeout_s() -> float:
    try:
        return max(1.0, float(_flag("SQ_PLAN_RETRY_DEEPSEEK_TIMEOUT_S", "300")))
    except ValueError as e:
        _log.warning("deepseek_retry_bad_timeout", error=str(e)[:80])
        return 300.0


def model() -> tuple[str, str]:
    """SQ_PLAN_RETRY_DEEPSEEK_MODEL ("model|provider"), default deepseek-v4-pro direct.
    Read case-preserving from env (the shared flag reader lower-cases)."""
    raw = (os.getenv("SQ_PLAN_RETRY_DEEPSEEK_MODEL", "") or "").strip()
    if raw:
        m, _, p = raw.partition("|")
        return m.strip(), (p.strip() or DEFAULT_MODEL[1])
    return DEFAULT_MODEL


def _bucket(todo_id: str) -> int:
    return int(hashlib.sha1(f"deepseek_retry:{todo_id}".encode()).hexdigest()[:8], 16) % 100


def disabled_reason() -> str:
    return str(_disabled.get("reason") or "")


def disable(reason: str) -> None:
    """Trip the process-window kill switch; logs ONCE."""
    with _disabled_lock:
        if _disabled:
            return
        _disabled["reason"] = str(reason or "disabled")[:200]
    _log.warning("deepseek_retry_disabled_for_process", reason=_disabled["reason"])


def _reset_for_tests() -> None:
    _disabled.clear()


def provider_ready(provider: str) -> str:
    """'' when the provider row is enabled, its key is in env and it is not on
    the balance breaker; else the skip reason."""
    try:
        from v2 import chain_walker as _cw  # noqa: PLC0415
        if _cw._provider_is_dead(provider):
            return "provider_breaker_open"
    except Exception as e:  # noqa: BLE001
        _log.debug("deepseek_retry_breaker_read_failed", error=str(e)[:120])
    try:
        from v2.provider_adapter import adapter_for_provider_id  # noqa: PLC0415
        row, adapter = adapter_for_provider_id(provider)
    except Exception as e:  # noqa: BLE001
        _log.debug("deepseek_retry_provider_read_failed", error=str(e)[:120])
        return "provider_unavailable"
    if row is None or adapter is None:
        return "provider_unavailable"
    if row.api_key_env and not (os.getenv(row.api_key_env) or "").strip():
        return "provider_no_key"
    return ""


def choose(*, reason: str, todo: dict, milestone: dict, tenant_id: str = "") -> tuple[bool, str]:
    """(try_deepseek_first, why). Only ever True for a planner_tier retry reason."""
    if reason not in RETRY_REASONS:
        return False, "not_retry"
    p = pct(tenant_id)
    if p <= 0:
        return False, "pct_0"
    if _disabled:
        return False, "disabled_for_process"
    md = milestone.get("data") if isinstance(milestone.get("data"), dict) else {}
    if md.get("deepseek_retry_failed"):
        return False, "sticky_failed"
    tid = str((todo or {}).get("id") or milestone.get("id") or "")
    if not tid or _bucket(tid) >= p:
        return False, "rollout_excluded"
    skip = provider_ready(model()[1])
    if skip:
        return False, skip
    return True, "chosen"


def classify_exception(exc: BaseException) -> str:
    """'billing_auth' for a balance / quota / auth error (→ process kill switch),
    'timeout' or 'provider_error' otherwise."""
    msg = f"{type(exc).__name__} {exc}".lower()
    if any(m in msg for m in _FATAL_MARKERS):
        return "billing_auth"
    if "timeout" in msg or "timed out" in msg or "stall" in msg or "cancel" in msg:
        return "timeout"
    return "provider_error"


def record_outcome(milestone_id: str, try_id: str, outcome: str, *, latency_s: float = 0.0) -> None:
    """milestone.data.deepseek_retry_* + costs.metadata.tier_outcome on this
    try's DeepSeek cost rows (already written: meter.charge runs in the
    caller's thread). Best-effort; never raises."""
    data: dict = {"deepseek_retry_outcome": outcome,
                  "deepseek_retry_latency_s": round(float(latency_s or 0), 1)}
    if outcome != "accepted":
        data["deepseek_retry_failed"] = True
    try:
        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            if milestone_id:
                cur.execute(
                    "UPDATE milestones SET data = COALESCE(data, '{}'::jsonb) || %s::jsonb WHERE id = %s",
                    (json.dumps(data), milestone_id))
            if try_id:
                cur.execute(
                    "UPDATE costs SET metadata = COALESCE(metadata, '{}'::jsonb) || %s::jsonb "
                    "WHERE stage = 'planning' AND ts > now() - interval '2 hours' "
                    "AND metadata->>'tier_try' = %s",  # ix_costs_stage_ts
                    (json.dumps({"tier_outcome": outcome}), try_id))
    except Exception as e:  # noqa: BLE001
        _log.warning("deepseek_retry_record_failed", error=str(e)[:160])
    _log.info("deepseek_retry_outcome", milestone=str(milestone_id)[:14], outcome=outcome,
              latency_s=round(float(latency_s or 0), 1))


def judge(attempt: Any, capture: dict, *, max_rounds: Optional[int], file_exists: Any) -> Optional[str]:
    """None → accept; else the fall-through reason. The Haiku judge rules minus
    the file cap; a provider exception is classified (billing/auth trips the
    process kill switch + the chain-walker balance breaker)."""
    exc = getattr(attempt, "exception", None)
    if exc is not None:
        kind = classify_exception(exc)
        if kind == "billing_auth":
            disable(f"{type(exc).__name__}: {str(exc)[:160]}")
            try:
                from v2 import chain_walker as _cw  # noqa: PLC0415
                _cw._mark_provider_dead(getattr(attempt, "provider", "") or model()[1])
            except Exception as e:  # noqa: BLE001
                _log.debug("deepseek_retry_breaker_trip_failed", error=str(e)[:120])
        return kind
    from v2.agents.planning import planner_tier as _pt  # noqa: PLC0415
    return _pt.judge_haiku_attempt(attempt, capture, max_rounds=max_rounds,
                                   file_exists=file_exists, max_files=0)


__all__ = [
    "DEFAULT_MODEL", "RETRY_REASONS", "TIER_DEEPSEEK_RETRY", "TIER_SONNET_AFTER_DEEPSEEK",
    "choose", "classify_exception", "disable", "disabled_reason", "judge", "model", "pct",
    "provider_ready", "record_outcome", "timeout_s",
]
