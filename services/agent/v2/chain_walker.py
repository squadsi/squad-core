"""Shared chain-walk helper for stage_model_config-backed LLM calls.

Every customer-facing pipeline stage that picks a model via
`_get_litellm_model(stage)` must, on a failed attempt, walk down the
priority chain (`_get_litellm_fallback`) and try the next model
instead of giving up. Pre-2026-06-03 the chain walk was implemented
ad-hoc in the analyzer and executor but missed in the planner, the
spec_generator, the clarification + workspace + memory helpers — so a
single bad primary model (e.g. deepseek-v4-pro looping forever on a
tool call) silently killed the spec.

This module is the canonical implementation. Callers wire two
callables:

  call_fn(model, provider) → CallAttempt
      The actual LLM call. Returns a CallAttempt capturing the raw
      result, latency, token counts, and any exception. Must NEVER
      raise — wrap exceptions into CallAttempt.exception so the
      walker can decide whether to retry.

  gate_fn(attempt) → GateVerdict
      Inspects the attempt and returns whether it passed, why, and
      whether the failure type is recoverable by walking the chain
      (user-cancel is NOT; rate-limit IS).

When `gate.passed` is False AND `gate.recoverable_with_chain` is True,
the walker fetches the next model via `_get_litellm_fallback` and
retries. Walks stop on:

  - gate.passed=True       → return the successful CallAttempt.
  - gate.recoverable=False → return the failed attempt (e.g. customer
                              cancelled — don't burn the chain).
  - chain exhausted        → return the last failed attempt, error
                              message rolled-up across all tried models.
  - cap exceeded           → caller raises CapBlocked; we propagate.

═══════════════════════════════════════════════════════════════════════
THE FIVE CONDITIONS (founder rule, 2026-06-03)
═══════════════════════════════════════════════════════════════════════

Walk the chain on ANY of these — across ALL stages:

  1. Hard provider failure (HTTP error, 503, throttling, timeout,
     network blip). Sibling provider may be healthy when primary is
     down. → gate_provider_error.

  2. No response (empty output, model returned nothing). Sibling may
     answer. → gate_empty.

  3. Output too short (below the stage's deterministic floor — e.g.
     500 chars for the analysis/planning gate, 0 for tool-bound
     stages where the schema enforces content). → gate_too_short.

  4. Low confidence (parsed dict's `confidence` field < 0.72 by
     default; env-overridable via SQ_CHAIN_CONFIDENCE_FLOOR). Sibling
     may classify more confidently. → gate_low_confidence.

  5. Rate-limited / quota exhausted (special case of #1; the provider
     itself is unhealthy for THIS call). → gate_provider_error.

═══════════════════════════════════════════════════════════════════════
THE 100%-SURE-PRIMARY-FAILED CONTRACT
═══════════════════════════════════════════════════════════════════════

The walker MUST NOT walk on healthy output. Walking when the primary
succeeded burns LLM budget on a working answer. The gate must encode
"100% sure primary failed":

  ✅ Walk on:
       - exception captured in CallAttempt.exception
       - empty content
       - content below the stage's floor
       - confidence below the stage's floor (when present)

  ❌ DO NOT walk on:
       - content above floor + (no confidence OR confidence above floor)
       - user-cancel signal (gate must return recoverable=False)
       - cap-exceeded signal (caller raises CapBlocked, propagates)
       - clear programmer mistakes that siblings would replicate
         (missing API key, malformed URL)

Stage-specific gates extend the rule with semantic checks (e.g. the
planner adds "the parsed plan has zero file edits" — a primary that
returned 600 chars of refusal still fails the gate). The walker
doesn't know stage semantics; gates do.

Built-in gates cover the common failure classes; stage-specific gates
compose them with compose_gates(). See _plan_milestone in
spec_pipeline.py for the canonical wrap pattern.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

# ─────────────────────────────────────────────────────────────────────
# Tunables
# ─────────────────────────────────────────────────────────────────────

DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_CONFIDENCE_FLOOR = 0.72  # founder rule 2026-06-03

# Env-overrides — every customer-facing site reads these, so a
# single rollback knob exists when a chain misbehaves in prod.
_ENV_MAX_ATTEMPTS = "SQ_CHAIN_MAX_ATTEMPTS"
_ENV_CONFIDENCE_FLOOR = "SQ_CHAIN_CONFIDENCE_FLOOR"


def _env_int(name: str, default: int) -> int:
    try:
        v = int((os.getenv(name) or "").strip())
        return max(1, v)
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        v = float((os.getenv(name) or "").strip())
        return max(0.0, min(1.0, v))
    except (TypeError, ValueError):
        return default


def get_max_attempts() -> int:
    return _env_int(_ENV_MAX_ATTEMPTS, DEFAULT_MAX_ATTEMPTS)


def get_confidence_floor() -> float:
    return _env_float(_ENV_CONFIDENCE_FLOOR, DEFAULT_CONFIDENCE_FLOOR)


# Catastrophic-confidence floor: BELOW this, the model is telling us the
# INPUT is unspeccable, not that it (the model) is weak — so a sibling
# won't help. Default 0.0 = DISABLED (opt-in per gate/stage), so adding
# the gate is inert until a caller passes a floor or an operator sets the
# env knob. See gate_input_ambiguous.
DEFAULT_AMBIGUITY_FLOOR = 0.0
_ENV_AMBIGUITY_FLOOR = "SQ_CHAIN_AMBIGUITY_FLOOR"


def get_ambiguity_floor() -> float:
    return _env_float(_ENV_AMBIGUITY_FLOOR, DEFAULT_AMBIGUITY_FLOOR)


# ─────────────────────────────────────────────────────────────────────
# Provider balance circuit-breaker (2026-06-29)
# ─────────────────────────────────────────────────────────────────────
# A provider that returns a BALANCE/CREDIT-EXHAUSTED error (e.g. zhipu's
# "余额不足或无可用资源包,请充值" / "insufficient balance") will fail
# IDENTICALLY on the very next walk — it sits at a FIXED priority in every
# stage chain, so without a breaker EVERY walk that reaches it burns one
# guaranteed-fail call. (2026-06-29: glm-5.2/zhipu sat at pri-3 returning
# 余额不足 on every walk that reached attempt 3 — pure waste.)
#
# This is DISTINCT from a transient 429 ("engine overloaded, try again"):
# a sibling/retry CAN recover that, so it stays recoverable. We only trip
# the breaker on hard balance/credit/quota-exhaustion markers, mark the
# provider dead for a cooldown, and SKIP it while advancing the chain.
# Clock + cooldown are injectable so the logic is unit-testable.

_BALANCE_DEAD_MARKERS = (
    "余额不足", "请充值", "无可用资源",
    "insufficient balance", "insufficient_quota",
    "no available resource", "please recharge", "recharge your",
)
_ENV_DEAD_COOLDOWN_S = "SQ_PROVIDER_DEAD_COOLDOWN_S"
_DEFAULT_DEAD_COOLDOWN_S = 600.0  # 10 min — long enough to skip a dead
                                  # provider across many walks, short
                                  # enough to auto-recover after a top-up.

# provider -> epoch seconds at which it becomes live again
_dead_providers: dict[str, float] = {}


def _dead_cooldown_s() -> float:
    try:
        return max(0.0, float((os.getenv(_ENV_DEAD_COOLDOWN_S) or "").strip()))
    except (TypeError, ValueError):
        return _DEFAULT_DEAD_COOLDOWN_S


def _is_balance_dead_error(attempt: "CallAttempt") -> bool:
    """True ONLY for hard balance/credit-exhausted provider errors — never
    for transient overload/timeout (those stay recoverable on a sibling)."""
    exc = getattr(attempt, "exception", None)
    if exc is None:
        return False
    raw = str(exc)
    low = raw.lower()
    from v2 import provider_account_dead as _pad  # noqa: PLC0415 — provider-account-dead
    return _pad.is_account_dead_error(raw)


def _mark_provider_dead(provider: str, *, now: Optional[float] = None) -> None:
    if not provider:
        return
    _dead_providers[provider] = (now if now is not None else time.time()) + _dead_cooldown_s()


def _provider_is_dead(provider: str, *, now: Optional[float] = None) -> bool:
    if not provider:
        return False
    until = _dead_providers.get(provider)
    if until is None:   # persisted account-dead state (survives restarts, until cleared)
        from v2 import provider_account_dead as _pad  # noqa: PLC0415
        return _pad.is_dead(provider, now=now)
    if (now if now is not None else time.time()) >= until:
        _dead_providers.pop(provider, None)  # cooldown elapsed → revive
        return False
    return True


def _reset_dead_providers() -> None:
    """Test hook — clear the breaker state."""
    _dead_providers.clear()
    from v2 import provider_account_dead as _pad  # noqa: PLC0415
    _pad._reset()


def _skip_dead_providers(
    model: str, provider: str, stage: str, get_fallback: Callable,
    *, now: Optional[float] = None,
) -> "tuple[str, str]":
    """Advance the chain past any provider currently tripped on the
    balance breaker, WITHOUT consuming a call attempt. Bounded by a guard
    so a misconfigured chain can never spin."""
    guard = 0
    while model and _provider_is_dead(provider, now=now) and guard < 16:
        print(
            f"[chain-walk] stage={stage} skipping balance-dead "
            f"provider={provider} model={model} (circuit-breaker)",
            flush=True,
        )
        from v2 import provider_account_dead as _pad  # noqa: PLC0415
        if _pad.is_dead(provider, now=now):
            _pad.maybe_alert(provider)   # once per provider per UTC day while it stays dead
        model, provider = get_fallback(model, stage)
        guard += 1
    return model, provider


# ─────────────────────────────────────────────────────────────────────
# Data shapes
# ─────────────────────────────────────────────────────────────────────

@dataclass
class CallAttempt:
    """One attempt against one (model, provider). All gates and the
    walker read from this single shape — caller adapters convert
    their stage-specific result into a CallAttempt.

    `payload` is the stage's native result object (UnifiedResult,
    plan dict, classification dict, etc.); the walker never touches
    it, but the gate may use it for stage-specific checks.
    """
    model: str
    provider: str
    # Output the gate inspects. May be empty when the call raised
    # before any text was produced.
    content: str = ""
    # Optional confidence in [0, 1]. None means the stage didn't
    # produce a numeric confidence; the low_confidence gate skips it.
    confidence: Optional[float] = None
    # Exception raised by the LLM call, if any. The walker uses this
    # to distinguish a hard provider failure from a soft quality fail.
    exception: Optional[BaseException] = None
    # Latency in milliseconds; informational only — the walker logs it.
    latency_ms: Optional[int] = None
    # Stage's native result (e.g. UnifiedResult). The walker returns
    # the last attempt's payload to the caller; the gate may inspect.
    payload: Any = None


@dataclass
class GateVerdict:
    """Gate decision for one CallAttempt.

    `passed`               → attempt is acceptable; walker stops + returns.
    `reason`               → short human-readable explanation. Required
                              when passed=False so the customer-facing
                              error and the audit log can render it.
    `recoverable_with_chain` → True means "this kind of failure can be
                              fixed by trying the next model in the
                              chain" (LLM error, rate-limit, garbage
                              output, low confidence). False means
                              "no model can save this" (user cancel,
                              cap exceeded, missing repo).
    """
    passed: bool
    reason: str = ""
    recoverable_with_chain: bool = True
    # True when the failure is "the INPUT is unspeccable" (not "this model
    # is weak"). Implies recoverable_with_chain=False — no sibling will
    # help — and signals the caller to ASK the human instead of returning
    # a junk/empty result. (2026-06-22 'canceled' incident.)
    needs_clarification: bool = False


@dataclass
class WalkResult:
    """Final result handed back to the caller. `last_attempt.payload`
    is the stage's native result object on success."""
    ok: bool
    last_attempt: CallAttempt
    tried: list[str] = field(default_factory=list)
    error: str = ""
    # provider of each entry of 'tried' (same order) — outcome telemetry.
    providers: list[str] = field(default_factory=list)
    # Propagated from the halting GateVerdict — see GateVerdict.needs_clarification.
    needs_clarification: bool = False
    # True when EVERY model in the chain was tried and all failed (real
    # model/infra failures — distinct from an early non-recoverable halt
    # like user-cancel or input-ambiguity). Lets the caller escalate
    # honestly ("tried N models") instead of a flat "try again". (Ch12.)
    exhausted: bool = False


# ─────────────────────────────────────────────────────────────────────
# Built-in gate primitives — compose these in stage-specific gates.
# ─────────────────────────────────────────────────────────────────────

def gate_provider_error(attempt: CallAttempt) -> Optional[GateVerdict]:
    """The LLM call itself raised (HTTP error, timeout, rate limit).
    Recoverable: a different provider may not have the same outage.
    Returns None if no exception was captured (caller falls through
    to other gates)."""
    if attempt.exception is None:
        return None
    msg = str(attempt.exception)[:200]
    # Rate limits, 5xx, network issues — all recoverable on a sibling.
    return GateVerdict(
        passed=False,
        reason=f"provider error ({type(attempt.exception).__name__}): {msg}",
        recoverable_with_chain=True,
    )


def gate_empty(attempt: CallAttempt) -> Optional[GateVerdict]:
    """Empty output. Recoverable — another model may answer."""
    if attempt.content and attempt.content.strip():
        return None
    return GateVerdict(
        passed=False,
        reason="no output from model",
        recoverable_with_chain=True,
    )


def gate_too_short(min_chars: int) -> Callable[[CallAttempt], Optional[GateVerdict]]:
    """Factory: caller sets the deterministic floor per stage (the
    analyzer's gate1 uses 500; clarification uses ~120; metadata
    uses 0 because the schema-bound tool guarantees content).
    Recoverable — a different model may produce a longer answer.
    """
    def _check(attempt: CallAttempt) -> Optional[GateVerdict]:
        if attempt.content is None:
            return None
        stripped = attempt.content.strip()
        if not stripped:
            return None  # let gate_empty handle pure-empty
        if len(stripped) >= min_chars:
            return None
        return GateVerdict(
            passed=False,
            reason=f"output too short ({len(stripped)} chars, min {min_chars})",
            recoverable_with_chain=True,
        )
    return _check


def gate_low_confidence(
    floor: Optional[float] = None,
) -> Callable[[CallAttempt], Optional[GateVerdict]]:
    """Factory: founder's 0.72 rule by default, env-overridable. Only
    fires when the stage HAS a numeric confidence (None skips). Walks
    the chain on low confidence — the spec_pipeline already walks the
    classifier here; this lifts the same rule to every stage."""
    def _check(attempt: CallAttempt) -> Optional[GateVerdict]:
        if attempt.confidence is None:
            return None
        effective_floor = floor if floor is not None else get_confidence_floor()
        if attempt.confidence >= effective_floor:
            return None
        return GateVerdict(
            passed=False,
            reason=(
                f"low confidence ({attempt.confidence:.2f} < "
                f"{effective_floor:.2f})"
            ),
            recoverable_with_chain=True,
        )
    return _check


def gate_input_ambiguous(
    floor: Optional[float] = None,
) -> Callable[[CallAttempt], Optional[GateVerdict]]:
    """Factory: when a stage's numeric confidence is CATASTROPHICALLY low
    (< `floor`), the model is signalling the INPUT is unspeccable — not
    that THIS model is weak. A sibling returns the same near-zero score
    (verified 2026-06-22: 'canceled' scored 0.10-0.15 across glm-5.2,
    kimi-k2.7-code and deepseek-v4-pro), so HALT the walk
    (recoverable_with_chain=False) and flag `needs_clarification` instead
    of burning the chain on 4 slow reasoning models.

    Distinct from `gate_low_confidence`: that tier (≈0.72) means
    "good-but-not-great → a sibling may do better → WALK". This tier
    (e.g. 0.25) means "near-zero → no model can save this → ASK the human".

    Abstains (None) when floor<=0 (disabled — the default) or no numeric
    confidence is present. MUST be composed BEFORE gate_low_confidence so
    the catastrophic case halts instead of walking.
    """
    def _check(attempt: CallAttempt) -> Optional[GateVerdict]:
        eff = floor if floor is not None else get_ambiguity_floor()
        if eff <= 0.0 or attempt.confidence is None:
            return None
        if attempt.confidence >= eff:
            return None
        return GateVerdict(
            passed=False,
            reason=(
                f"input ambiguous — confidence {attempt.confidence:.2f} "
                f"< ambiguity floor {eff:.2f}; no sibling will help"
            ),
            recoverable_with_chain=False,
            needs_clarification=True,
        )
    return _check


def compose_gates(
    *gates: Callable[[CallAttempt], Optional[GateVerdict]],
) -> Callable[[CallAttempt], GateVerdict]:
    """Run gates in order; first non-None verdict wins. If every gate
    abstains, the attempt PASSES.

    Order matters: put cheap deterministic gates (empty, too_short)
    BEFORE expensive ones (semantic classification). The walker only
    needs the first failure to decide whether to walk.
    """
    def _verdict(attempt: CallAttempt) -> GateVerdict:
        for g in gates:
            v = g(attempt)
            if v is not None:
                return v
        return GateVerdict(passed=True)
    return _verdict


# ─────────────────────────────────────────────────────────────────────
# The walker
# ─────────────────────────────────────────────────────────────────────

async def walk_chain(
    stage: str,
    *,
    call_fn: Callable[[str, str], Awaitable[CallAttempt]],
    gate_fn: Callable[[CallAttempt], GateVerdict],
    max_attempts: Optional[int] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    start_model: Optional[tuple[str, str]] = None,
) -> WalkResult:
    """Walk the priority chain for `stage` until `gate_fn` passes
    or the chain is exhausted.

    Parameters:
      stage          → `stage_model_config.stage` value (e.g. 'planning').
      call_fn        → async (model, provider) → CallAttempt. MUST NOT
                       raise; capture exceptions in CallAttempt.exception
                       so the walker can decide recoverability.
      gate_fn        → CallAttempt → GateVerdict. Use compose_gates()
                       to combine the built-in checks with stage
                       semantics. The walker stops on passed=True OR
                       any verdict with recoverable_with_chain=False.
      max_attempts   → cap the walk depth (default 3, env-overridable
                       via SQ_CHAIN_MAX_ATTEMPTS). The chain is
                       *priority-ordered*; we walk top-N regardless of
                       how many entries the DB has.
      cancel_check   → optional () → bool. Polled between attempts;
                       True stops the walk immediately (used for user
                       cancellation so we don't burn the chain on a
                       customer who pressed ❌).
      start_model    → optional (model, provider) to BEGIN the walk at,
                       instead of the chain's top. Walks forward from
                       there via _get_litellm_fallback exactly as normal
                       (same gates, same cap). Used to keep prompt-cache
                       warm across sibling calls: resume on the model the
                       previous call settled on rather than cold-starting
                       at model #1 every time. Does NOT change WHEN the
                       walk advances — only where it starts. Ignored if
                       the tuple is falsy/empty.

    Returns a WalkResult. On success, `ok=True` and `last_attempt`
    carries the successful payload. On exhaustion, `ok=False` and
    `error` is a roll-up of every model tried + the last reason.

    Caller is responsible for translating WalkResult into the
    stage-specific shape (e.g. UnifiedResult, plan dict).
    """
    from claude_runner import (  # noqa: PLC0415 — local import keeps
        _get_litellm_fallback,  # this module importable in tests
        _get_litellm_model,  # that stub claude_runner out.
    )

    cap = max_attempts if max_attempts is not None else get_max_attempts()
    cap = max(1, cap)

    # Start at the caller's preferred model (cache-warm resume) when given
    # AND non-empty; otherwise the chain's top. Walking advances via
    # _get_litellm_fallback(current) regardless, so a mid-chain start is
    # safe — it just walks that model's successors.
    if start_model and start_model[0]:
        model, provider = start_model[0], (start_model[1] or "")
    else:
        model, provider = _get_litellm_model(stage)
    # Skip a provider already tripped on the balance breaker before the
    # very first call — no point opening the walk on a known-dead provider.
    model, provider = _skip_dead_providers(
        model, provider, stage, _get_litellm_fallback)
    tried: list[str] = []
    providers: list[str] = []
    last: Optional[CallAttempt] = None
    last_verdict: Optional[GateVerdict] = None

    # ── Loop Timeline (operator-only, 2026-06-13) ────────────────────
    # Persist this chain-walk episode + each attempt. Identifiers come
    # from cost.context (populated by every caller). All no-ops unless
    # loop-trace-enabled is on, and every call swallows its own
    # errors — telemetry must never break the walk.
    try:
        from v2 import loop_trace as _lt  # noqa: PLC0415
        _lt_run = _lt.start_loop_run(loop_type="chain_walk", stage=stage)
    except Exception:
        _lt = None  # type: ignore
        _lt_run = None

    for attempt_idx in range(1, cap + 1):
        if not model:
            break
        if cancel_check is not None:
            try:
                if cancel_check():
                    break
            except Exception:
                # A cancel-check that raises shouldn't kill the walk —
                # treat as "not cancelled" and continue.
                pass
        tried.append(model)
        providers.append(provider or "")
        print(
            f"[chain-walk] stage={stage} attempt={attempt_idx}/{cap} "
            f"model={model} provider={provider}",
            flush=True,
        )

        try:
            attempt = await call_fn(model, provider)
        except BaseException as _wrap_err:  # noqa: BLE001
            # Defensive: caller's call_fn MUST NOT raise, but if it
            # does we treat the raise as a hard provider error so the
            # walk still progresses instead of crashing the pipeline.
            attempt = CallAttempt(
                model=model,
                provider=provider,
                exception=_wrap_err,
            )
        last = attempt

        verdict = gate_fn(attempt)
        last_verdict = verdict

        if _lt_run and _lt is not None:
            try:
                _lt.log_loop_iteration(
                    _lt_run,
                    iteration_number=attempt_idx,
                    passed=bool(verdict.passed),
                    model=model or "",
                    provider=provider or "",
                    latency_ms=int(attempt.latency_ms or 0),
                    summary=verdict.reason or "",
                    detail={
                        "content_preview": (attempt.content or "")[:500],
                        "confidence": attempt.confidence,
                        "exception_class": (
                            type(attempt.exception).__name__
                            if attempt.exception else ""
                        ),
                        "recoverable": verdict.recoverable_with_chain,
                    },
                )
            except Exception:
                pass

        if verdict.passed:
            print(
                f"[chain-walk] stage={stage} PASSED on attempt "
                f"{attempt_idx} model={model}",
                flush=True,
            )
            if _lt_run and _lt is not None:
                try:
                    _lt.finish_loop_run(
                        _lt_run, outcome="ok", iteration_count=attempt_idx,
                    )
                except Exception:
                    pass
            return WalkResult(ok=True, last_attempt=attempt, tried=tried, providers=providers)

        # Non-recoverable: stop now. User cancel, cap exceeded, etc.
        if not verdict.recoverable_with_chain:
            print(
                f"[chain-walk] stage={stage} HALTED on attempt "
                f"{attempt_idx} model={model} — non-recoverable: "
                f"{verdict.reason}",
                flush=True,
            )
            if _lt_run and _lt is not None:
                try:
                    _lt.finish_loop_run(
                        _lt_run, outcome="failed", iteration_count=attempt_idx,
                        detail_update={
                            "halt": "non_recoverable",
                            "error": verdict.reason, "tried": tried,
                        },
                    )
                except Exception:
                    pass
            return WalkResult(
                ok=False,
                last_attempt=attempt,
                tried=tried,
                providers=providers,
                error=verdict.reason,
                needs_clarification=verdict.needs_clarification,
            )

        # 2026-06-07 H2 fix — enrich the chain-walk fail log. Pre-fix
        # the line just said `failed: {verdict.reason}` which is usually
        # something like "empty or unparseable response" — fine for the
        # walker but useless for ops trying to classify WHY DeepSeek (or
        # whichever model) keeps falling back. Now we add: exception
        # class name (if any), latency, content-length, content head, so
        # the next forensics pass can group failures by class.
        _exc_str = ""
        if attempt.exception is not None:
            _exc_str = f"exc={type(attempt.exception).__name__}:{str(attempt.exception)[:160]} "
        _content_str = ""
        if attempt.content:
            _content_str = (
                f"content_len={len(attempt.content)} "
                f"content_head={attempt.content[:200]!r} "
            )
        else:
            _content_str = "content_len=0 "
        _lat = f"latency_ms={attempt.latency_ms} " if attempt.latency_ms is not None else ""
        print(
            f"[chain-walk] stage={stage} attempt {attempt_idx} "
            f"failed: {verdict.reason} — walking chain "
            f"({_exc_str}{_content_str}{_lat.strip()})",
            flush=True,
        )
        # Trip the breaker on a hard balance/credit-exhausted error so this
        # provider is skipped for the rest of this walk AND across the next
        # walks during its cooldown (it would fail identically otherwise).
        if _is_balance_dead_error(attempt):
            _mark_provider_dead(provider)
            from v2 import provider_account_dead as _pad  # noqa: PLC0415
            _pad.mark_dead(provider, stage=stage, model=model, error=str(attempt.exception)[:300])
            print(
                f"[chain-walk] stage={stage} provider={provider} "
                f"BALANCE-DEAD — tripping circuit-breaker for "
                f"{int(_dead_cooldown_s())}s",
                flush=True,
            )
        model, provider = _get_litellm_fallback(model, stage)
        model, provider = _skip_dead_providers(
            model, provider, stage, _get_litellm_fallback)

    # Chain exhausted.
    if last is None:
        # No model resolved at all — stage_model_config empty or every
        # provider's creds missing.
        empty_attempt = CallAttempt(model="", provider="", exception=None)
        if _lt_run and _lt is not None:
            try:
                _lt.finish_loop_run(
                    _lt_run, outcome="failed", iteration_count=len(tried),
                    detail_update={"error": "no_model_available", "tried": tried},
                )
            except Exception:
                pass
        return WalkResult(
            ok=False,
            last_attempt=empty_attempt,
            tried=tried,
            providers=providers,
            error=f"no model available for stage={stage!r}",
            exhausted=True,
        )

    err = (last_verdict.reason if last_verdict else "") or "chain exhausted"
    # When the WHOLE chain agreed the answer is low/near-zero confidence (a
    # SEMANTIC verdict, not a transient/provider error), re-running won't
    # help — every model already converged on "I can't spec this." Flag
    # needs_clarification so the caller ASKS the user instead of blindly
    # re-invoking the same chain (2026-06-29: a non-actionable message that
    # slipped past the ambiguity floor exhausted 4 models then re-ran).
    _conf_exhaust = bool(last_verdict) and not (last_verdict and last_verdict.needs_clarification) and (
        "confidence" in (err or "").lower() or "ambiguous" in (err or "").lower()
    )
    print(
        f"[chain-walk] stage={stage} CHAIN EXHAUSTED — tried "
        f"{tried} — last failure: {err}"
        f"{' — confidence-exhausted → needs_clarification' if _conf_exhaust else ''}",
        flush=True,
    )
    if _lt_run and _lt is not None:
        try:
            _lt.finish_loop_run(
                _lt_run, outcome="failed", iteration_count=len(tried),
                detail_update={"error": "chain_exhausted:" + err[:200], "tried": tried},
            )
        except Exception:
            pass
    return WalkResult(
        ok=False,
        last_attempt=last,
        tried=tried,
        providers=providers,
        error=(
            f"every model in the {stage} chain failed — "
            f"{err}"
        ),
        exhausted=True,
        needs_clarification=(
            (last_verdict.needs_clarification if last_verdict else False)
            or _conf_exhaust
        ),
    )


__all__ = [
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_CONFIDENCE_FLOOR",
    "CallAttempt",
    "GateVerdict",
    "WalkResult",
    "gate_provider_error",
    "gate_empty",
    "gate_too_short",
    "gate_low_confidence",
    "compose_gates",
    "walk_chain",
    "get_max_attempts",
    "get_confidence_floor",
]
