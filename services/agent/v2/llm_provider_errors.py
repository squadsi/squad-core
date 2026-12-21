"""v2/llm_provider_errors.py — classify LLM errors that are the PROVIDER's
fault (billing / quota / auth / rate-limit) so per-stage callers walk to the
next model in the configured chain instead of treating them as "permanent".

Incident 2026-10-20 16:23 UTC: the DeepSeek account ran out of balance.
"litellm.BadRequestError: OpenAIException - Insufficient Balance" is a
400-class error, so discovery's transient-fragment list missed it, logged
discovery.llm_failed_permanent and returned an empty report — and the
orchestrator then asked the customer the ungrounded "I understood your request
but couldn't pinpoint exactly where in the code…" question. The worker's
chain-walk (v2.chain_walker.gate_provider_error) already walks EVERY
exception; discovery + diagnosis did not.

A billing/auth/quota failure is specific to ONE provider account: a sibling
model on another provider in the chain is unaffected. So these errors must
walk the chain, and when they exhaust it the honest customer message is
"temporary technical problem on our side", never "please clarify".

Pure + import-light (no litellm import). Kill switch:

discovery, diagnosis and the orchestrator's provider-outage handling.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.llm_provider_errors")

# Billing / balance / quota exhaustion. Superset of cost.litellm_hook's
# _PAYMENT_MARKERS (founder alert) and chain_walker's _BALANCE_DEAD_MARKERS
# (circuit-breaker), so all three agree on what "provider ran out" means.
BILLING_MARKERS: tuple[str, ...] = (
    "insufficient balance", "insufficient_balance",
    "insufficient_quota", "insufficient quota",
    "insufficient funds", "insufficient credit",
    "exceeded your current quota", "quota exceeded", "quota_exceeded",
    "payment required", "error code: 402", "status code: 402",
    "credit balance is too low", "out of credits",
    "余额不足", "请充值", "无可用资源",
    "no available resource", "please recharge", "recharge your",
    "account is suspended", "account suspended", "account deactivated",
)

# Key / account authorisation problems — scoped to one provider's key.
AUTH_MARKERS: tuple[str, ...] = (
    "authenticationerror", "permissiondeniederror",
    "authentication fails", "authentication failed",
    "invalid api key", "invalid_api_key", "incorrect api key",
    "invalid x-api-key", "api key not valid", "missing api key",
    "no api key", "unauthorized", "error code: 401", "status code: 401",
    "error code: 403", "status code: 403",
)

# Provider-side rate limiting / throttling.
RATE_MARKERS: tuple[str, ...] = (
    "ratelimiterror", "rate limit", "rate_limit", "error code: 429",
    "status code: 429", "too many requests", "resource_exhausted",
    "resource exhausted", "throttlingexception", "429",
)

_TYPE_KIND = {
    "AuthenticationError": "auth",
    "PermissionDeniedError": "auth",
    "RateLimitError": "rate_limit",
}
_STATUS_KIND = {401: "auth", 402: "billing", 403: "auth", 429: "rate_limit"}


def provider_fallback_enabled() -> bool:
    """Kill switch — default ON. discovery-provider-fallback off
    disables provider-error chain walking + the provider-outage message."""
    return True


def classify_provider_error(err: Any) -> Optional[str]:
    """Return "billing" / "auth" / "rate_limit" when err (an exception or
    its string) is the PROVIDER's fault, else None.

    Billing wins over auth/rate (DeepSeek returns balance errors wrapped as
    BadRequestError; Anthropic as 400 "credit balance is too low"). Never
    raises."""
    try:
        if err is None:
            return None
        text = str(err) or ""
        low = text.lower()
        if any(m in text or m in low for m in BILLING_MARKERS):
            return "billing"
        if isinstance(err, BaseException):
            # walk the class MRO so litellm subclasses resolve too
            for cls in type(err).__mro__:
                kind = _TYPE_KIND.get(cls.__name__)
                if kind:
                    return kind
            status = getattr(err, "status_code", None)
            try:
                status = int(status) if status is not None else None
            except (TypeError, ValueError) as e:
                _log.debug("provider_error.bad_status", error=str(e)[:80])
                status = None
            if status in _STATUS_KIND:
                return _STATUS_KIND[status]
        if any(m in low for m in AUTH_MARKERS):
            return "auth"
        if any(m in low for m in RATE_MARKERS):
            return "rate_limit"
    except Exception as e:  # noqa: BLE001 — classifier must never raise
        _log.debug("provider_error.classify_failed", error=str(e)[:120])
        return None
    return None


def is_provider_failure(err: Any) -> bool:
    return classify_provider_error(err) is not None


def _load_chain(stage: str) -> "list[tuple[str, str]]":
    """Priority-ordered, callable (model, provider) chain for stage — same
    filters the resolver applies (forbidden family routing, missing creds).
    [] on any failure."""
    try:
        from claude_runner import (  # noqa: PLC0415
            _is_forbidden_family_routing,
            _provider_creds_present,
        )
        from v2.stage_models import get_stage_models  # noqa: PLC0415
        return [
            (m, p) for (m, p) in list(get_stage_models(stage))
            if not _is_forbidden_family_routing(m, p) and _provider_creds_present(p)
        ]
    except Exception as e:  # noqa: BLE001
        _log.warning("provider_error.chain_load_failed", stage=stage, error=str(e)[:160])
        return []


def next_model_after_failure(
    model: str,
    provider: str,
    stage: str,
    *,
    kind: Optional[str] = None,
    tried: "Optional[set[tuple[str, str]]]" = None,
    chain: "Optional[list[tuple[str, str]]]" = None,
    get_fallback: Optional[Callable[[str, str], "tuple[str, str]"]] = None,
) -> "tuple[str, str]":
    """Next (model, provider) to try in stage's chain after model failed.

    Picks the highest-priority chain entry not yet tried in this walk whose
    provider is not tripped on chain_walker's balance circuit-breaker. A
    "billing" failure trips the breaker for provider first (so every other
    walk skips it for the cooldown too).

    Tried-set (not "the entry after current_model") matters in prod: the
    'analysis' chain lists deepseek-v4-pro at priority 1 AND 3, and the
    legacy _get_litellm_fallback (first-occurrence lookup) ping-pongs
    deepseek -> sonnet -> deepseek -> sonnet, never reaching priority 4.

    Returns ("", "") when the chain is exhausted. Never raises."""
    try:
        try:
            from v2 import chain_walker as _cw  # noqa: PLC0415
        except Exception as e:  # noqa: BLE001
            _log.warning("provider_error.chain_walker_import_failed", error=str(e)[:160])
            _cw = None
        if kind == "billing" and _cw is not None:
            _cw._mark_provider_dead(provider)
        done = set(tried or ()) | {(model, provider)}
        if chain is None:
            chain = _load_chain(stage)
        if chain:
            for m, p in chain:
                if (m, p) in done:
                    continue
                if _cw is not None and _cw._provider_is_dead(p):
                    continue
                return (m, p)
            return ("", "")
        # No chain visible (DB unreachable) — legacy single-step fallback.
        if get_fallback is None:
            from claude_runner import _get_litellm_fallback as get_fallback  # noqa: PLC0415
        nxt_model, nxt_provider = get_fallback(model, stage)
        if nxt_model and _cw is not None:
            nxt_model, nxt_provider = _cw._skip_dead_providers(
                nxt_model, nxt_provider, stage, get_fallback,
            )
        if (nxt_model, nxt_provider) in done:
            return ("", "")
        return (nxt_model or "", nxt_provider or "")
    except Exception as e:  # noqa: BLE001
        _log.warning("provider_error.next_model_failed", stage=stage, error=str(e)[:160])
        return ("", "")


def skip_dead_start(
    model: str, provider: str, stage: str,
    *, get_fallback: Optional[Callable[[str, str], "tuple[str, str]"]] = None,
) -> "tuple[str, str]":
    """Advance a chain's STARTING model past providers currently tripped on
    the balance circuit-breaker (no call consumed). Falls back to the
    original pair if the breaker would skip everything — a dead-marked
    provider may have been topped up, and one real call is cheaper than a
    guaranteed customer-facing outage message. Never raises."""
    try:
        if get_fallback is None:
            from claude_runner import _get_litellm_fallback as get_fallback  # noqa: PLC0415
        from v2 import chain_walker as _cw  # noqa: PLC0415
        m, p = _cw._skip_dead_providers(model, provider, stage, get_fallback)
        return (m, p) if m else (model, provider)
    except Exception as e:  # noqa: BLE001
        _log.warning("provider_error.skip_dead_failed", stage=stage, error=str(e)[:160])
        return (model, provider)


# Prefixes discovery stamps on DiscoveryReport.error when the LLM call
# itself failed (as opposed to a validator complaint about the content).
LLM_FAILURE_ERROR_PREFIXES: tuple[str, ...] = (
    "LLM call failed",
    "LLM provider unavailable",
    "All models in the analysis chain",
    "discovery: max fallback attempts exhausted",
    "discovery: no response from LLM",
)


def report_is_llm_failure(report: Any) -> bool:
    """True when a DiscoveryReport is empty because the LLM CALL failed
    (provider outage / billing / transport), not because discovery read the
    code and couldn't localise the request. Never raises."""
    try:
        if getattr(report, "provider_failure", False):
            return True
        err = (getattr(report, "error", "") or "").strip()
        return bool(err) and err.startswith(LLM_FAILURE_ERROR_PREFIXES)
    except Exception as e:  # noqa: BLE001
        _log.debug("provider_error.report_check_failed", error=str(e)[:120])
        return False


def provider_outage_message(language: str) -> str:
    """Short, honest customer copy for "every model failed for provider
    reasons": temporary problem on OUR side, request saved, no need to
    rephrase."""
    if (language or "").lower().startswith("ar"):
        return (
            "⚠️ صار عنّا خلل تقني مؤقت من جهتنا وإحنا عم نحلّل طلبك — "
            "المشكلة مش بطلبك، وما في داعي تعيد صياغته. طلبك محفوظ عنّا؛ "
            "ابعته مرة تانية بعد كم دقيقة ومنكمّل فوراً."
        )
    return (
        "⚠️ We hit a temporary technical problem on our side while analyzing "
        "your request — it's not an issue with your request, and there's no "
        "need to rephrase it. Your request is saved; just send it again in a "
        "few minutes and we'll pick it straight up."
    )


__all__ = [
    "BILLING_MARKERS",
    "AUTH_MARKERS",
    "RATE_MARKERS",
    "LLM_FAILURE_ERROR_PREFIXES",
    "classify_provider_error",
    "is_provider_failure",
    "next_model_after_failure",
    "skip_dead_start",
    "provider_fallback_enabled",
    "provider_outage_message",
    "report_is_llm_failure",
]
