"""v2/provider_account_dead.py — a model provider whose ACCOUNT is dead (suspended,
billing, auth revoked) is skipped until an operator clears it, and the owner hears
about it once a day (forensic-specgen 2026-11-08, deploy 4).

Incident: Moonshot (moonshot_direct, kimi) returned 'Your account … is suspended'
(HTTP 429 -> litellm RateLimitError) on EVERY spec_generation walk since ~late
September. The chain_walker balance breaker was in-process and 600 s long, so after
each cooldown / restart the walk burned one guaranteed-fail call again, and nobody
was told for ~7 weeks.

provider-account-dead (default on; off = the legacy 600 s in-process breaker):
  * classify: account_dead = suspended / deactivated / billing / arrears / revoked
    or invalid key / the legacy balance-exhausted markers;
  * persist: feature_flags row 'provider_account_dead:<provider>' (global scope, JSON
    {since, last_seen, stage, model, error}) — survives restarts, shared by agent +
    worker; the walker skips the provider while the row exists. The provider STAYS in
    every fallback list (owner decision 2026-11-08) — it is only skipped;
  * bedrock* providers are never persisted (our primary path; a false positive there
    would be an outage) — they keep the in-process breaker only;
  * alert: ONE owner message per provider per UTC day (internal ops channel,
    never a customer), deduped atomically through a feature_flags row
    'provider_account_dead_alert:<provider>:<day>' (expires after 2 days).

Clear (after the account is restored):  python -c "from v2 import provider_account_dead as p; p.clear('moonshot_direct')"
  (or: DELETE FROM feature_flags WHERE key = 'provider_account_dead:moonshot_direct').
"""
from __future__ import annotations

import json
import threading
import time
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.provider_account_dead")

KEY_PREFIX = "provider_account_dead:"
ALERT_PREFIX = "provider_account_dead_alert:"

_ACCOUNT_MARKERS = (
    "is suspend", "been suspended", "account suspended", "account is suspended",
    "account_suspended", "has been deactivated", "account is deactivated",
    "account_deactivated", "account deactivated", "account is disabled",
    "account has been disabled", "billing hard limit", "billing_not_active",
    "billing details", "billing issue", "payment required", "arrears", "overdue balance",
    "api key has been revoked", "key has been revoked", "revoked api key",
    "incorrect api key provided", "invalid_api_key", "invalid api key",
)
_BALANCE_MARKERS = (
    "余额不足", "请充值", "无可用资源",
    "insufficient balance", "insufficient_quota",
    "no available resource", "please recharge", "recharge your",
)
_LOCAL_TTL_S = 60.0
_local: dict = {}       # provider -> (checked_at, dead: bool)
_lock = threading.Lock()


def enabled() -> bool:
    return True


def is_account_dead_error(text: str) -> bool:
    """True for a hard ACCOUNT failure (never for overload / timeout / throttling)."""
    raw = str(text or "")
    low = raw.lower()
    return any(m in raw or m in low for m in _BALANCE_MARKERS + _ACCOUNT_MARKERS)


def persistable(provider: str) -> bool:
    return bool(provider) and not provider.lower().startswith("bedrock")


def _day() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def _flags():
    from flags import service  # noqa: PLC0415
    return service


def state(provider: str) -> Optional[dict]:
    """The persisted dead state, or None. Never raises."""
    if not provider:
        return None
    try:
        val = _flags().get(KEY_PREFIX + provider, parse_json=True)
    except Exception as e:  # noqa: BLE001
        _log.warning("provider_account_dead.read_failed", provider=provider, error=type(e).__name__)
        return None
    return val if isinstance(val, dict) else None


def is_dead(provider: str, *, now: Optional[float] = None) -> bool:
    """Persisted account-dead check (local 60 s cache in front of the flag store)."""
    if not persistable(provider):
        return False
    t = now if now is not None else time.time()
    with _lock:
        hit = _local.get(provider)
        if hit and t - hit[0] < _LOCAL_TTL_S:
            return hit[1]
    dead = state(provider) is not None
    with _lock:
        _local[provider] = (t, dead)
    return dead


def mark_dead(provider: str, *, stage: str = "", model: str = "", error: str = "") -> bool:
    """Persist the dead state (first_seen kept) and alert the owner (once/day).
    Returns True when persisted. Never raises."""
    if not provider:
        return False
    prev = state(provider) or {}
    now_s = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    rec = {"since": prev.get("since") or now_s, "last_seen": now_s, "stage": stage,
           "model": model, "error": str(error or "")[:300]}
    ok = False
    if persistable(provider):
        try:
            _flags().set_flag(KEY_PREFIX + provider, value=rec)
            ok = True
        except Exception as e:  # noqa: BLE001
            _log.warning("provider_account_dead.write_failed", provider=provider, error=type(e).__name__)
        with _lock:
            _local[provider] = (time.time(), True)
    _log.warning("provider_account_dead.marked", provider=provider, stage=stage, model=model,
                 persisted=ok, since=rec["since"])
    maybe_alert(provider, rec)
    return ok


def clear(provider: str) -> None:
    """Operator: the account is restored -> the walker uses the provider again."""
    try:
        _flags().set_flag(KEY_PREFIX + provider, value=None)
    finally:
        with _lock:
            _local.pop(provider, None)
    _log.info("provider_account_dead.cleared", provider=provider)


def _claim_alert(provider: str, day: str) -> bool:
    """Atomic once-per-day claim across processes (INSERT … ON CONFLICT DO NOTHING)."""
    try:
        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute(
                "INSERT INTO feature_flags (key, scope, scope_id, value, expires_at) "
                "VALUES (%s, 'global', '', 'sent', now() + make_interval(days => 2)) "
                "ON CONFLICT (key, scope, scope_id) DO NOTHING RETURNING id",
                (f"{ALERT_PREFIX}{provider}:{day}",))
            return cur.fetchone() is not None
    except Exception as e:  # noqa: BLE001
        _log.warning("provider_account_dead.alert_claim_failed", provider=provider, error=type(e).__name__)
        return False


def alert_text(provider: str, rec: dict) -> str:
    """The owner's message (internal; names the provider on purpose)."""
    return (f"🚨 Model provider account problem: {provider} rejects every call "
            f"({(rec.get('error') or '')[:160]}). First seen {rec.get('since') or '?'}, "
            f"stage {rec.get('stage') or '?'}, model {rec.get('model') or '?'}. "
            "Squad now skips it (it stays in the fallback lists). Once the account is "
            f"restored, clear it: provider_account_dead.clear('{provider}').")


def maybe_alert(provider: str, rec: Optional[dict] = None, *, send=None) -> bool:
    """Send the owner alert if none went out today for this provider. Never raises."""
    if not provider:
        return False
    rec = rec or state(provider) or {}
    if not _claim_alert(provider, _day()):
        return False
    text = alert_text(provider, rec)

    def _run() -> None:
        try:
            if send is not None:
                send(text)
                return
            import asyncio  # noqa: PLC0415

            from ops_notify import OpsEvent, _send_ops  # noqa: PLC0415
            asyncio.run(_send_ops(OpsEvent(event_type="provider_account_dead", reason=text)))
        except Exception as e:  # noqa: BLE001
            _log.warning("provider_account_dead.alert_failed", provider=provider, error=type(e).__name__)

    if send is not None:
        _run()
    else:
        threading.Thread(target=_run, daemon=True).start()
    _log.warning("provider_account_dead.alerted", provider=provider)
    return True


def _reset() -> None:
    """Test hook."""
    with _lock:
        _local.clear()


def as_json(provider: str) -> str:
    return json.dumps(state(provider) or {}, sort_keys=True)
