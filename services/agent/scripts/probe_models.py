"""
scripts/probe_models.py — Verify GLM model availability + latency + cost.

Run BEFORE wiring a new model into v2/brain.py. If a model is not
accessible on the current GLM_API_KEY account, this surfaces it in
60 seconds instead of during a live user's analysis round.

Usage:
    python scripts/probe_models.py
    python scripts/probe_models.py --models glm-4.7-flashx,glm-5-turbo
    python scripts/probe_models.py --runs 5

The probe runs N completions per model (default 3), measures p50
latency, captures the response text so you can eyeball quality, and
computes the dollar cost from the published Z.ai pricing table.
"""
from __future__ import annotations

import argparse
import os
import statistics
import sys
import time

# Pricing pulled from https://docs.z.ai/guides/overview/pricing on 2026-04-15.
# $ per million tokens. Bump when Z.ai updates the page.
PRICING: dict[str, tuple[float, float]] = {
    "glm-5.1":         (1.40, 4.40),
    "glm-5-turbo":     (1.20, 4.00),
    "glm-4.7":         (0.60, 2.20),
    "glm-4.7-flashx":  (0.07, 0.40),
    "glm-4.7-flash":   (0.00, 0.00),
    "glm-4.6":         (0.60, 2.20),
}

# Default probe set — exactly the models the brain migration wires up.
DEFAULT_MODELS = ["glm-4.7-flashx", "glm-5-turbo", "glm-5.1", "glm-4.6"]

PROBE_PROMPT = (
    "Reply with valid JSON only. Schema: "
    '{"intent": "new_task|feedback|approve|cancel|chat", '
    '"project_id": "proj_xxx|null", "confidence": 0.0}. '
    "Message: 'there is a bug in the learners endpoint, users aren't in MAS_B2B_ASI_Users'."
)


def _estimate_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    in_price, out_price = PRICING.get(model, (0.0, 0.0))
    return (input_tokens / 1_000_000) * in_price + (output_tokens / 1_000_000) * out_price


def probe_one(model: str, runs: int) -> dict:
    """Run `runs` completions, return stats dict."""
    import litellm  # imported lazily so --help works without deps

    api_base = os.getenv("GLM_BASE", "https://open.bigmodel.cn/api/paas/v4/")
    api_key = os.getenv("GLM_API_KEY", "")
    if not api_key:
        return {"model": model, "ok": False, "error": "GLM_API_KEY not set"}

    latencies: list[float] = []
    last_text = ""
    last_in = 0
    last_out = 0
    last_err = ""

    for i in range(runs):
        t0 = time.perf_counter()
        try:
            resp = litellm.completion(
                model=f"openai/{model}",
                api_base=api_base,
                api_key=api_key,
                messages=[{"role": "user", "content": PROBE_PROMPT}],
                max_tokens=200,
                temperature=0,
                # FlashX / 5-Turbo are reasoning models — disable thinking
                # for structured JSON output so tokens land in `content`
                # instead of `reasoning_content`.
                extra_body={"thinking": {"type": "disabled"}},
            )
            latencies.append(time.perf_counter() - t0)
            msg = resp.choices[0].message
            text = msg.content or ""
            if not text:
                try:
                    raw = resp.to_dict()
                    text = raw.get("choices", [{}])[0].get("message", {}).get("reasoning_content", "") or ""
                except Exception:
                    pass
            last_text = text
            usage = getattr(resp, "usage", None) or {}
            if hasattr(usage, "prompt_tokens"):
                last_in = usage.prompt_tokens
                last_out = usage.completion_tokens
            elif isinstance(usage, dict):
                last_in = usage.get("prompt_tokens", 0)
                last_out = usage.get("completion_tokens", 0)
        except Exception as e:
            last_err = f"{type(e).__name__}: {str(e)[:200]}"
            break

    if not latencies:
        return {"model": model, "ok": False, "error": last_err or "no successful calls"}

    p50 = statistics.median(latencies) * 1000
    p_max = max(latencies) * 1000
    cost_per_call = _estimate_cost(model, last_in, last_out)

    return {
        "model": model,
        "ok": True,
        "runs": len(latencies),
        "p50_ms": round(p50),
        "max_ms": round(p_max),
        "in_tokens": last_in,
        "out_tokens": last_out,
        "cost_per_call_usd": round(cost_per_call, 6),
        "cost_per_1k_calls_usd": round(cost_per_call * 1000, 4),
        "sample_text": last_text[:160].replace("\n", " "),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--models",
        default=",".join(DEFAULT_MODELS),
        help="Comma-separated model names (without provider prefix)",
    )
    parser.add_argument("--runs", type=int, default=3, help="Calls per model")
    args = parser.parse_args()

    models = [m.strip() for m in args.models.split(",") if m.strip()]

    print(f"Probing {len(models)} models × {args.runs} runs each...\n")
    results = [probe_one(m, args.runs) for m in models]

    print(f"{'model':<18} {'ok':<4} {'p50ms':<7} {'max':<7} {'in':<5} {'out':<5} {'$/call':<10} {'$/1k':<9} sample")
    print("─" * 110)
    exit_code = 0
    for r in results:
        if not r["ok"]:
            print(f"{r['model']:<18} {'NO':<4} {'-':<7} {'-':<7} {'-':<5} {'-':<5} {'-':<10} {'-':<9} {r.get('error', '')}")
            exit_code = 1
            continue
        print(
            f"{r['model']:<18} {'YES':<4} "
            f"{r['p50_ms']:<7} {r['max_ms']:<7} "
            f"{r['in_tokens']:<5} {r['out_tokens']:<5} "
            f"${r['cost_per_call_usd']:<9.6f} ${r['cost_per_1k_calls_usd']:<8.4f} "
            f"{r['sample_text']}"
        )

    print()
    ok_models = [r["model"] for r in results if r["ok"]]
    bad_models = [r["model"] for r in results if not r["ok"]]
    print(f"Accessible: {ok_models}")
    if bad_models:
        print(f"NOT accessible: {bad_models}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
