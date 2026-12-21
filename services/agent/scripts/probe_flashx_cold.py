"""
scripts/probe_flashx_cold.py — Isolate FlashX cold-burst behavior.

Motivation: the original scripts/probe_models.py fired the SAME prompt
N times, which inadvertently hit Z.ai's prompt cache on calls 2..N and
made FlashX look ~1s p50. In production, every brain call has a fresh
prompt (different message + history + project list), so the prompt
cache never helps. On 2026-04-15 we measured 4/5 cold-cache FlashX
calls timing out or stalling > 15s on our GLM_API_KEY account.

This script reproduces that evidence by firing N DISTINCT prompts
(varied message + nonce) in rapid succession, measuring each call
independently, and printing a per-call table. It also runs the same
burst against glm-5-turbo as a baseline so you can see the contrast.

Usage:
    python scripts/probe_flashx_cold.py
    python scripts/probe_flashx_cold.py --burst 10            # more calls
    python scripts/probe_flashx_cold.py --models glm-4.7-flashx,glm-5-turbo,glm-5.1
    python scripts/probe_flashx_cold.py --gap-seconds 0.5     # spacing between calls

Exit code:
    0 — all probed models stayed under the stall threshold (default 15s p95)
    1 — at least one model exceeded the stall threshold (reproducible evidence)

Pair this with scripts/probe_models.py (warm probe) to see the gap
between cached and cold-cache behavior per model.
"""
from __future__ import annotations

import argparse
import os
import statistics
import sys
import time
import uuid

# Same pricing table as scripts/probe_models.py. Keep in sync.
PRICING: dict[str, tuple[float, float]] = {
    "glm-5.1":         (1.40, 4.40),
    "glm-5-turbo":     (1.20, 4.00),
    "glm-4.7":         (0.60, 2.20),
    "glm-4.7-flashx":  (0.07, 0.40),
    "glm-4.6":         (0.60, 2.20),
}

# A rotating pool of production-shaped messages. Each burst call picks
# one and appends a UUID nonce so the prompt hash is unique — prompt
# cache never applies.
_PROMPT_BODIES = [
    "the /api/learners endpoint is returning 500 for users not in MAS_B2B_ASI_Users",
    "sidebar menu is cut off on mobile Safari in the admin panel",
    "add a rate limiter to the webhook receiver so we don't drop burst traffic",
    "marketing homepage loads slow on Lighthouse — p75 LCP is 4.1s",
    "learner enrollment status shows as 'pending' even after payment captured",
    "the oauth callback races and sometimes creates duplicate user rows",
    "refactor the notification dispatcher to batch SMS sends on backoff",
    "add a CSV export button to the progress report page",
    "websocket reconnect loop on tab-focus spams the server with auth handshakes",
    "audit log retention policy needs to drop rows older than 90 days",
]


def _make_prompt(i: int) -> str:
    body = _PROMPT_BODIES[i % len(_PROMPT_BODIES)]
    nonce = uuid.uuid4().hex[:10]
    return (
        "Reply with valid JSON only. Schema: "
        '{"intent": "new_task|feedback|approve|cancel|chat", '
        '"project_id": "proj_xxx|null", "confidence": 0.0}. '
        f"Message: '{body} [nonce={nonce}]'."
    )


def _estimate_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    in_price, out_price = PRICING.get(model, (0.0, 0.0))
    return (input_tokens / 1_000_000) * in_price + (output_tokens / 1_000_000) * out_price


def cold_burst(model: str, burst: int, gap_seconds: float, timeout: float) -> dict:
    """Fire `burst` distinct prompts sequentially, return per-call stats."""
    import litellm

    api_base = os.getenv("GLM_BASE", "https://open.bigmodel.cn/api/paas/v4/")
    api_key = os.getenv("GLM_API_KEY", "")
    if not api_key:
        return {"model": model, "ok": False, "error": "GLM_API_KEY not set"}

    calls: list[dict] = []
    for i in range(burst):
        prompt = _make_prompt(i)
        t0 = time.perf_counter()
        entry: dict = {"n": i + 1, "latency_ms": 0, "ok": False, "error": "", "in_tokens": 0, "out_tokens": 0}
        try:
            resp = litellm.completion(
                model=f"openai/{model}",
                api_base=api_base,
                api_key=api_key,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=200,
                temperature=0,
                request_timeout=timeout,
                num_retries=0,
                extra_body={"thinking": {"type": "disabled"}},
            )
            elapsed = time.perf_counter() - t0
            entry["latency_ms"] = round(elapsed * 1000)
            entry["ok"] = True
            usage = getattr(resp, "usage", None) or {}
            if hasattr(usage, "prompt_tokens"):
                entry["in_tokens"] = usage.prompt_tokens
                entry["out_tokens"] = usage.completion_tokens
            elif isinstance(usage, dict):
                entry["in_tokens"] = usage.get("prompt_tokens", 0)
                entry["out_tokens"] = usage.get("completion_tokens", 0)
        except Exception as e:
            entry["latency_ms"] = round((time.perf_counter() - t0) * 1000)
            entry["error"] = f"{type(e).__name__}: {str(e)[:150]}"
        calls.append(entry)

        # Spacing between calls. The default 0s is "as fast as possible"
        # which most faithfully reproduces production burst patterns.
        if gap_seconds > 0 and i < burst - 1:
            time.sleep(gap_seconds)

    successes = [c for c in calls if c["ok"]]
    if not successes:
        return {
            "model": model,
            "burst": burst,
            "calls": calls,
            "ok_count": 0,
            "p50_ms": None,
            "p95_ms": None,
            "max_ms": max((c["latency_ms"] for c in calls), default=0),
            "stalled": True,
        }

    lat = [c["latency_ms"] for c in successes]
    p50 = statistics.median(lat)
    p95 = sorted(lat)[max(0, int(round(len(lat) * 0.95)) - 1)]
    total_in = sum(c["in_tokens"] for c in successes)
    total_out = sum(c["out_tokens"] for c in successes)
    total_cost = _estimate_cost(model, total_in, total_out)

    return {
        "model": model,
        "burst": burst,
        "calls": calls,
        "ok_count": len(successes),
        "p50_ms": round(p50),
        "p95_ms": round(p95),
        "max_ms": max(lat),
        "total_cost_usd": round(total_cost, 6),
        "stalled": False,
    }


def _print_result(result: dict, stall_threshold_ms: int) -> bool:
    """Render one model's burst result. Returns True if the model passed."""
    model = result["model"]
    print(f"\n━━━ {model} ({result['burst']} cold-burst calls) ━━━")
    if "error" in result:
        print(f"  ✗ setup error: {result['error']}")
        return False

    for c in result["calls"]:
        if c["ok"]:
            marker = "✓" if c["latency_ms"] < stall_threshold_ms else "⚠"
            print(f"  {marker} call {c['n']:>2}: {c['latency_ms']:>6}ms   "
                  f"in={c['in_tokens']:>4}  out={c['out_tokens']:>4}")
        else:
            print(f"  ✗ call {c['n']:>2}: {c['latency_ms']:>6}ms  FAIL — {c['error']}")

    ok_count = result["ok_count"]
    total = result["burst"]
    if ok_count == 0:
        print(f"  ✗ ALL {total} calls failed — model unusable")
        return False

    p50 = result["p50_ms"]
    p95 = result["p95_ms"]
    max_ms = result["max_ms"]
    cost = result.get("total_cost_usd", 0.0)
    print(f"  summary: ok={ok_count}/{total}  p50={p50}ms  p95={p95}ms  max={max_ms}ms  "
          f"burst_cost=${cost:.6f}")

    passed = (p95 < stall_threshold_ms) and (ok_count == total)
    if not passed:
        reasons = []
        if ok_count < total:
            reasons.append(f"{total - ok_count} hard failures")
        if p95 >= stall_threshold_ms:
            reasons.append(f"p95 {p95}ms ≥ {stall_threshold_ms}ms stall threshold")
        print(f"  ✗ FAIL — {', '.join(reasons)}")
    else:
        print("  ✓ PASS")
    return passed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--models",
        default="glm-4.7-flashx,glm-5-turbo",
        help="Comma-separated model names (without provider prefix)",
    )
    parser.add_argument("--burst", type=int, default=5, help="Cold calls per model")
    parser.add_argument("--gap-seconds", type=float, default=0.0,
                        help="Wait between calls (default 0 = back-to-back)")
    parser.add_argument("--timeout", type=float, default=20.0,
                        help="Per-call hard timeout (seconds)")
    parser.add_argument("--stall-ms", type=int, default=15000,
                        help="p95 latency above this = FAIL (default 15s)")
    args = parser.parse_args()

    models = [m.strip() for m in args.models.split(",") if m.strip()]
    print(f"Cold-burst probe: {len(models)} models × {args.burst} calls, "
          f"timeout={args.timeout}s, stall={args.stall_ms}ms")

    all_passed = True
    for m in models:
        result = cold_burst(m, args.burst, args.gap_seconds, args.timeout)
        passed = _print_result(result, args.stall_ms)
        all_passed = all_passed and passed

    print()
    if all_passed:
        print("RESULT: all models passed cold-burst. Any can be primary.")
        return 0
    print("RESULT: at least one model failed cold-burst. Do NOT use failing models as brain primary.")
    print("        (This is the reproducible evidence behind the claude_runner.py comment at line 206.)")
    return 1


if __name__ == "__main__":
    sys.exit(main())
