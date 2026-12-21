"""tools/model_bench.py — DeepSeek vs GLM vs Kimi full comparison suite.

Runs REAL calls against each openai_compatible provider from inside the
prod container (where the API keys + DB live). Four dimensions:

  1. Latency + cost + throughput  (10 trials, identical prompt)
  2. Tool-call reliability         (submit_* tools, tool_choice=auto)
  3. Quality on real stage prompts (blind-judged by a judge model)
  4. JSON / format adherence       (strict-envelope stress)

NEVER forces tool_choice (DeepSeek/Kimi/GLM reject it in thinking mode).
Pins temperature via the same rule the app uses: Kimi K2 + any model
that 400s on temp!=1 gets temperature omitted/=1. Each call is wrapped
so one model's failure never aborts the suite.

Output: a JSON blob (BENCH_RESULT_JSON: {...}) the caller parses + an
inline human-readable summary.

Usage (inside container):  python3 tools/model_bench.py
Reads MODELS / TRIALS / PROMPTS from the embedded config below.
"""
from __future__ import annotations

import json
import os
import statistics
import time
import urllib.error
import urllib.request

# ── Config (model_id -> (provider base, key env)) ───────────────────────
PROVIDERS = {
    "deepseek_direct": ("https://api.deepseek.com/v1", "DEEPSEEK_API_KEY"),
    "zhipu_direct":    ("https://open.bigmodel.cn/api/paas/v4", "ZHIPU_API_KEY"),
    "moonshot_direct": ("https://api.moonshot.ai/v1", "MOONSHOT_API_KEY"),
}
MODELS = [
    ("deepseek-v4-pro",   "deepseek_direct"),
    ("deepseek-v4-flash", "deepseek_direct"),
    ("glm-5",             "zhipu_direct"),
    ("glm-4.7",           "zhipu_direct"),
    ("glm-4.5-flash",     "zhipu_direct"),
    ("kimi-k2.7-code",    "moonshot_direct"),
]
TRIALS = 10
JUDGE_MODEL = ("us.anthropic.claude-sonnet-4-6", "bedrock")  # impartial judge

# Cost per 1M tokens (USD), from v2/roi.py TOKEN_PRICING + provider sheets.
PRICING = {
    "deepseek-v4-pro":   {"in": 0.28, "out": 0.42},   # deepseek pro tier
    "deepseek-v4-flash": {"in": 0.07, "out": 0.14},
    "glm-5":             {"in": 0.50, "out": 0.50},
    "glm-4.7":           {"in": 0.50, "out": 0.50},
    "glm-4.5-flash":     {"in": 0.00, "out": 0.00},   # free tier
    "kimi-k2.7-code":    {"in": 0.60, "out": 2.50},   # moonshot k2 coding
}

# Models that 400 on any temperature != 1 (verified live 2026-06-13).
TEMP_PINNED_1 = ("kimi-k2",)

# Real stage prompts (pulled live from completed specs — incl. Arabic).
PROMPTS = json.loads(os.environ.get("BENCH_PROMPTS", "[]")) or [
    "[hydrator-registry] no impl for stripe-hydrator — falling back to legacy dispatch.",
]


def _temp_for(model: str, base: float) -> float | None:
    m = model.lower()
    if any(t in m for t in TEMP_PINNED_1):
        return 1.0
    return base


def _call(model: str, provider: str, messages, *, tools=None, max_tokens=600,
          temperature=0.0, timeout=120):
    base, key_env = PROVIDERS[provider]
    key = os.environ.get(key_env, "")
    payload = {"model": model, "messages": messages, "max_tokens": max_tokens}
    t = _temp_for(model, temperature)
    if t is not None:
        payload["temperature"] = t
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"  # never force
    req = urllib.request.Request(
        base.rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.loads(r.read().decode())
    dt = time.perf_counter() - t0
    return d, dt


def _safe_call(*a, **k):
    """Returns (data|None, dt|None, err|None) — never raises."""
    try:
        d, dt = _call(*a, **k)
        return d, dt, None
    except urllib.error.HTTPError as e:
        return None, None, f"HTTP{e.code}:{e.read().decode()[:120]}"
    except Exception as e:
        return None, None, f"{type(e).__name__}:{str(e)[:120]}"


# ── Dimension 1: latency + cost + throughput ────────────────────────────
def bench_latency(model, provider):
    prompt = [{"role": "user", "content": "In one sentence, what is a race condition?"}]
    lat, out_toks, errs = [], [], 0
    for _ in range(TRIALS):
        d, dt, err = _safe_call(model, provider, prompt, max_tokens=150)
        if err:
            errs += 1
            continue
        lat.append(dt)
        out_toks.append((d.get("usage") or {}).get("completion_tokens", 0))
    if not lat:
        return {"ok": False, "errors": errs}
    lat.sort()
    p50 = statistics.median(lat)
    p99 = lat[min(len(lat) - 1, int(len(lat) * 0.99))]
    tps = (sum(out_toks) / sum(lat)) if sum(lat) else 0
    pr = PRICING.get(model, {"in": 1.0, "out": 3.0})
    # cost of a representative 2k-in / 500-out call
    cost_2k500 = (2000 * pr["in"] + 500 * pr["out"]) / 1_000_000
    return {
        "ok": True, "p50_s": round(p50, 2), "p99_s": round(p99, 2),
        "min_s": round(lat[0], 2), "max_s": round(lat[-1], 2),
        "tok_per_s": round(tps, 1), "errors": errs,
        "price_in_per_m": pr["in"], "price_out_per_m": pr["out"],
        "cost_2k_in_500_out_usd": round(cost_2k500, 5),
    }


# ── Dimension 2: tool-call reliability ──────────────────────────────────
_SUBMIT_ANALYSIS = [{
    "type": "function",
    "function": {
        "name": "submit_analysis",
        "description": "Submit your structured analysis.",
        "parameters": {
            "type": "object",
            "properties": {
                "intent": {"type": "string"},
                "root_cause": {"type": "string"},
                "confidence": {"type": "number"},
            },
            "required": ["intent", "root_cause", "confidence"],
        },
    },
}]


def bench_toolcall(model, provider):
    msg = [{"role": "user", "content":
            "Analyze this log and call submit_analysis with your findings: "
            "'[hydrator-registry] no impl for stripe-hydrator — falling back to legacy dispatch.'"}]
    emitted, schema_ok, errs = 0, 0, 0
    for _ in range(TRIALS):
        d, dt, err = _safe_call(model, provider, msg, tools=_SUBMIT_ANALYSIS, max_tokens=900)
        if err:
            errs += 1
            continue
        m = (d.get("choices") or [{}])[0].get("message", {})
        tcs = m.get("tool_calls") or []
        if tcs:
            emitted += 1
            try:
                a = json.loads(tcs[0].get("function", {}).get("arguments", ""))
                if all(k in a for k in ("intent", "root_cause", "confidence")):
                    schema_ok += 1
            except Exception:
                pass
    n = TRIALS - errs
    return {
        "trials": TRIALS, "errors": errs,
        "emit_rate": round(emitted / n, 2) if n else 0.0,
        "schema_valid_rate": round(schema_ok / n, 2) if n else 0.0,
    }


# ── Dimension 4: JSON adherence ─────────────────────────────────────────
def bench_json(model, provider):
    msg = [{"role": "user", "content":
            'Return ONLY this JSON, no prose, no markdown fence: '
            '{"status":"ok","severity":<1-5 int>,"summary":"<one line>"}'}]
    parseable, conformant, errs = 0, 0, 0
    for _ in range(TRIALS):
        d, dt, err = _safe_call(model, provider, msg, max_tokens=400)
        if err:
            errs += 1
            continue
        txt = (d.get("choices") or [{}])[0].get("message", {}).get("content", "") or ""
        s = txt.strip()
        # tolerate a markdown fence
        if s.startswith("```"):
            s = s.strip("`")
            s = s[s.find("{"):s.rfind("}") + 1] if "{" in s else s
        try:
            obj = json.loads(s[s.find("{"):s.rfind("}") + 1]) if "{" in s else json.loads(s)
            parseable += 1
            if isinstance(obj, dict) and "status" in obj and "severity" in obj and "summary" in obj:
                conformant += 1
        except Exception:
            pass
    n = TRIALS - errs
    return {
        "trials": TRIALS, "errors": errs,
        "parseable_rate": round(parseable / n, 2) if n else 0.0,
        "conformant_rate": round(conformant / n, 2) if n else 0.0,
    }


# ── Dimension 3: quality (blind-judged) ─────────────────────────────────
def _judge(prompt, answer):
    """Score an answer 1-10 via the judge model (bedrock, litellm)."""
    try:
        import litellm
        jm, _ = JUDGE_MODEL
        rubric = (
            "You are grading an AI answer to a software-engineering request. "
            "Score 1-10 on: correctness, concreteness, completeness, and "
            "following the request. Reply with ONLY a JSON object "
            '{"score": <int 1-10>, "reason": "<one line>"}.\n\n'
            f"REQUEST:\n{prompt}\n\nANSWER:\n{answer}\n"
        )
        r = litellm.completion(
            model=f"bedrock/{jm}" if not jm.startswith("bedrock") else jm,
            messages=[{"role": "user", "content": rubric}],
            max_tokens=200, temperature=0,
        )
        txt = r["choices"][0]["message"]["content"]
        o = json.loads(txt[txt.find("{"):txt.rfind("}") + 1])
        return int(o.get("score", 0)), str(o.get("reason", ""))[:120]
    except Exception as e:
        return None, f"judge_err:{type(e).__name__}"


def bench_quality(model, provider, prompts):
    """Run each real prompt once (quality is judged, not timed for stats),
    judge blind. Returns mean score + per-prompt detail."""
    scores, details, errs = [], [], 0
    for p in prompts:
        instr = (
            "You are a senior engineer. Given the request below, respond "
            "with a concrete, actionable analysis in 3-5 bullet points "
            "(root cause / what to do / risks). Be specific.\n\n"
            f"REQUEST:\n{p}"
        )
        d, dt, err = _safe_call(model, provider, [{"role": "user", "content": instr}], max_tokens=700)
        if err:
            errs += 1
            details.append({"prompt": p[:40], "err": err})
            continue
        ans = (d.get("choices") or [{}])[0].get("message", {}).get("content", "") or ""
        sc, reason = _judge(p, ans)
        if sc is not None:
            scores.append(sc)
        details.append({
            "prompt": p[:40], "score": sc, "reason": reason,
            "ans_len": len(ans), "out_toks": (d.get("usage") or {}).get("completion_tokens", 0),
        })
    return {
        "mean_score": round(statistics.mean(scores), 2) if scores else None,
        "n_scored": len(scores), "errors": errs, "detail": details,
    }


def main():
    results = {}
    for model, provider in MODELS:
        print(f"### {model} ({provider})", flush=True)
        r = {}
        r["latency"] = bench_latency(model, provider)
        print(f"  latency: {r['latency']}", flush=True)
        r["toolcall"] = bench_toolcall(model, provider)
        print(f"  toolcall: {r['toolcall']}", flush=True)
        r["json"] = bench_json(model, provider)
        print(f"  json: {r['json']}", flush=True)
        r["quality"] = bench_quality(model, provider, PROMPTS)
        print(f"  quality: mean={r['quality']['mean_score']} n={r['quality']['n_scored']} err={r['quality']['errors']}", flush=True)
        results[model] = r
    print("BENCH_RESULT_JSON: " + json.dumps(results), flush=True)


if __name__ == "__main__":
    main()
