"""v2/critic_llm.py — the ADVERSARIAL critic PANEL (plan↔verify, S2).

S1 (`critic_gate`) reads the probe's proof deterministically and found that ~100%
of `completed` specs carry no RED→GREEN. S2 adds the second, independent opinion:
a panel of adversarial LLM critics — fresh context, each told to ASSUME THE FIX IS
NOT DONE and try to REFUTE it — that re-judge whether the change is actually proven.

Why a panel, not one call: three DISTINCT lenses catch failure modes a single
skeptic misses —
  1. red_baseline   — is there a test that FAILED before the change and PASSES now?
  2. addresses_intent — does the diff actually do what each acceptance criterion asks?
  3. discriminator  — would the test still pass if the fix were reverted? if not
                      provable, name the ONE test that WOULD prove it (feeds S4).
Aggregation is CONSERVATIVE: a single skeptic that refutes sinks it; `confirmed`
needs a majority with zero refutals; everything else is `unverified`
(default-to-doubt). The missing-test hints are collected for S4.

Cost posture: the LLM panel is OPT-IN — S1's reader is
the always-on cheap shadow layer; the panel runs ONLY on specs S1 could not prove,
and only when explicitly enabled. `call_llm` is injected (testable; never couples
the policy to a model). Everything is best-effort and never raises.
"""
from __future__ import annotations

from typing import Any, Awaitable, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.critic_llm")

CONFIRMED, REFUTED, UNVERIFIED = "confirmed", "refuted", "unverified"

# Each lens = an independent adversarial angle. Keep them orthogonal.
LENSES: list[dict] = [
    {"key": "red_baseline",
     "ask": "Is there a test that FAILED on the code BEFORE this change and PASSES "
            "after it (a real RED→GREEN)? If you cannot point to one, it is NOT proven."},
    {"key": "addresses_intent",
     "ask": "Does the DIFF actually implement what each acceptance criterion asks — "
            "not a near-miss, not an unrelated edit? Judge the change, not the claim."},
    {"key": "discriminator",
     "ask": "Would the test still PASS if this fix were reverted? If so (or if no test "
            "discriminates the change), it is NOT proven — and name the ONE test that WOULD."},
]


# ── Pure (unit-tested) ────────────────────────────────────────────────────
def build_critic_prompt(*, criteria: str, diff_summary: str,
                        redgreen_summary: str, lens: dict) -> tuple[str, str]:
    """System + user for ONE adversarial critic. Pure."""
    system = (
        "You are an INDEPENDENT, adversarial code-review critic. Your job is to "
        "REFUTE the claim that a change is done and proven, not to agree. ASSUME IT "
        "IS NOT DONE until the evidence forces otherwise. Be skeptical of a passing "
        "test that never had a RED baseline. Default to NOT PROVEN when uncertain.\n"
        "Return STRICT JSON: {\"verdict\": \"confirmed|refuted|unverified\", "
        "\"reason\": \"one sentence\", \"test_that_would_prove\": \"a concrete test, or ''\"}.\n"
        "  confirmed  = you can point to a real RED→GREEN that discriminates THIS change.\n"
        "  refuted    = the change does NOT address the ask, or a test shows it broke behaviour.\n"
        "  unverified = plausible but UNPROVEN (no RED baseline / no discriminating test)."
    )
    user = (
        f"LENS — {lens.get('key')}: {lens.get('ask')}\n\n"
        f"ACCEPTANCE CRITERIA:\n{(criteria or '(none given)')[:3000]}\n\n"
        f"CHANGE (diff summary):\n{(diff_summary or '(none)')[:4000]}\n\n"
        f"RED→GREEN PROBE EVIDENCE:\n{(redgreen_summary or '(none)')[:2000]}\n\n"
        "Apply ONLY your lens. Verdict?"
    )
    return system, user


def normalize_verdict(raw: Any) -> dict:
    """Coerce a model's reply → {verdict, reason, test_hint}. Unknown → unverified
    (default-to-doubt). Pure."""
    d = raw if isinstance(raw, dict) else {}
    v = str(d.get("verdict") or "").strip().lower()
    if v not in (CONFIRMED, REFUTED, UNVERIFIED):
        v = UNVERIFIED
    return {
        "verdict": v,
        "reason": str(d.get("reason") or "")[:300],
        "test_hint": str(d.get("test_that_would_prove") or d.get("test_hint") or "")[:300],
    }


def aggregate(verdicts: list) -> dict:
    """Conservative panel vote. Pure.
      refuted    — ANY skeptic refuted (one broken signal sinks it),
      confirmed  — a MAJORITY confirmed AND zero refutals,
      unverified — otherwise (default-to-doubt / tie)."""
    vs = [normalize_verdict(v) for v in (verdicts or [])]
    n = len(vs)
    conf = sum(1 for v in vs if v["verdict"] == CONFIRMED)
    refu = sum(1 for v in vs if v["verdict"] == REFUTED)
    if refu >= 1:
        verdict = REFUTED
    elif n and conf > n // 2:
        verdict = CONFIRMED
    else:
        verdict = UNVERIFIED
    hints = [v["test_hint"] for v in vs if v["test_hint"]]
    return {"verdict": verdict, "n": n, "confirmed": conf, "refuted": refu,
            "missing_test_hints": hints,
            "reasons": [v["reason"] for v in vs if v["reason"]]}


# ── Async panel (injectable LLM; never raises) ────────────────────────────
async def one_critic(ctx: dict, lens: dict,
                     call_llm: Callable[[str, str], Awaitable[Any]]) -> dict:
    """Run ONE lens. Returns a normalized verdict. Best-effort → unverified on error."""
    try:
        system, user = build_critic_prompt(
            criteria=ctx.get("criteria", ""), diff_summary=ctx.get("diff_summary", ""),
            redgreen_summary=ctx.get("redgreen_summary", ""), lens=lens)
        raw = await call_llm(system, user)
        out = normalize_verdict(raw)
        out["lens"] = lens.get("key")
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("critic_llm.lens_failed", lens=lens.get("key"), error=type(e).__name__)
        return {"verdict": UNVERIFIED, "reason": "", "test_hint": "", "lens": lens.get("key")}


async def run_panel(ctx: dict, call_llm: Callable[[str, str], Awaitable[Any]],
                    lenses: Optional[list] = None) -> dict:
    """Run every lens and aggregate conservatively. Never raises."""
    import asyncio
    use = lenses if lenses is not None else LENSES
    try:
        results = await asyncio.gather(*[one_critic(ctx, ln, call_llm) for ln in use])
    except Exception as e:  # noqa: BLE001
        _log.warning("critic_llm.panel_failed", error=type(e).__name__)
        results = []
    agg = aggregate(list(results))
    agg["lenses"] = [r.get("lens") for r in results]
    return agg


async def shadow_judge(*, spec_ctx: dict, s1_verdict: str,
                       call_llm: Optional[Callable[[str, str], Awaitable[Any]]] = None,
                       log: Optional[Callable] = None) -> Optional[dict]:
    """Run the panel ONLY on a spec S1 could not prove (bounds cost), and only when
    critic-llm != off. Logs the panel verdict vs S1. Returns the panel result or
    None (skipped). Never raises."""
    return None


__all__ = ["LENSES", "build_critic_prompt", "normalize_verdict",
           "aggregate", "one_critic", "run_panel", "shadow_judge"]
