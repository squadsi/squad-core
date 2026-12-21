"""tools/quality_bench.py — ROBUST quality comparison (2026-06-13).

Fixes the weaknesses of the first quality pass:
  - n=12 real prod prompts (was 3), EN + AR
  - max_tokens=3000 (no reasoning-model starvation)
  - EACH answer judged 3x by Sonnet, scores averaged (cuts judge variance)
  - stricter rubric + explicit language-match penalty
  - reports mean, stdev, min, max per model + per-prompt detail

Run inside the prod container. Reads prompts from QBENCH_PROMPTS env
(JSON list). Prints QBENCH_JSON: {...} at the end.
"""
from __future__ import annotations

import json
import os
import statistics
import urllib.error
import urllib.request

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
JUDGE_PASSES = 3
GEN_MAX_TOKENS = 3000
PROMPTS = json.loads(os.environ.get("QBENCH_PROMPTS", "[]"))


def _is_ar(s: str) -> bool:
    return any('؀' <= c <= 'ۿ' for c in s)


def _temp(model: str, base: float):
    return 1.0 if "kimi-k2" in model.lower() else base


def _post(model, provider, messages, max_tokens, temperature=0.0, timeout=120):
    base, key_env = PROVIDERS[provider]
    payload = {"model": model, "messages": messages, "max_tokens": max_tokens}
    t = _temp(model, temperature)
    if t is not None:
        payload["temperature"] = t
    req = urllib.request.Request(
        base.rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {os.environ.get(key_env,'')}",
                 "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _safe_post(*a, **k):
    try:
        return _post(*a, **k), None
    except urllib.error.HTTPError as e:
        return None, f"HTTP{e.code}:{e.read().decode()[:80]}"
    except Exception as e:
        return None, f"{type(e).__name__}:{str(e)[:80]}"


def _judge_once(prompt, answer, want_lang):
    """One judge pass via litellm (bedrock Sonnet). Returns int score or None."""
    try:
        import litellm
        rubric = (
            "Grade this AI answer to a software-engineering request, 1-10.\n"
            "Criteria: (a) correctly diagnoses the real issue; (b) concrete "
            "and actionable (names files/endpoints/causes, not vague); "
            "(c) complete (not cut off, not empty); (d) follows the request. "
            f"(e) LANGUAGE: the request is in {want_lang}; the answer MUST be "
            f"in {want_lang} — if it answers in the wrong language, cap the "
            "score at 3.\n"
            "An empty or near-empty answer scores 1.\n"
            'Reply ONLY JSON: {"score": <int 1-10>}.\n\n'
            f"REQUEST:\n{prompt}\n\nANSWER:\n{answer}\n"
        )
        r = litellm.completion(
            model="bedrock/us.anthropic.claude-sonnet-4-6",
            messages=[{"role": "user", "content": rubric}],
            max_tokens=120, temperature=0,
        )
        txt = r["choices"][0]["message"]["content"]
        o = json.loads(txt[txt.find("{"):txt.rfind("}") + 1])
        s = int(o.get("score", 0))
        return s if 1 <= s <= 10 else None
    except Exception:
        return None


def score_model(model, provider):
    per_prompt = []
    all_scores = []
    gen_errs = 0
    for p in PROMPTS:
        want_lang = "Arabic" if _is_ar(p) else "English"
        instr = (
            "You are a senior engineer. Given the request below, respond with "
            "a concrete, actionable analysis in 3-5 bullet points (root cause "
            "/ what to check / fix / risks). Be specific. Answer in the SAME "
            f"language as the request ({want_lang}).\n\nREQUEST:\n{p}"
        )
        d, err = _safe_post(model, provider, [{"role": "user", "content": instr}], GEN_MAX_TOKENS)
        if err:
            gen_errs += 1
            per_prompt.append({"p": p[:35], "err": err})
            continue
        ans = (d.get("choices") or [{}])[0].get("message", {}).get("content", "") or ""
        # 3 judge passes, average
        passes = [s for s in (_judge_once(p, ans, want_lang) for _ in range(JUDGE_PASSES)) if s is not None]
        if passes:
            m = statistics.mean(passes)
            all_scores.append(m)
            per_prompt.append({"p": p[:35], "lang": want_lang,
                               "judge_passes": passes, "mean": round(m, 2),
                               "ans_len": len(ans)})
        else:
            per_prompt.append({"p": p[:35], "judge": "all_failed", "ans_len": len(ans)})
    return {
        "mean": round(statistics.mean(all_scores), 2) if all_scores else None,
        "stdev": round(statistics.stdev(all_scores), 2) if len(all_scores) > 1 else 0.0,
        "min": round(min(all_scores), 2) if all_scores else None,
        "max": round(max(all_scores), 2) if all_scores else None,
        "n_prompts": len(all_scores), "gen_errors": gen_errs,
        "detail": per_prompt,
    }


def main():
    print(f"=== ROBUST QUALITY ({len(PROMPTS)} prompts, {JUDGE_PASSES}x judge, 3000 tok) ===", flush=True)
    out = {}
    for model, provider in MODELS:
        r = score_model(model, provider)
        out[model] = r
        print(f"{model}: mean={r['mean']} stdev={r['stdev']} "
              f"range=[{r['min']},{r['max']}] n={r['n_prompts']} gen_err={r['gen_errors']}", flush=True)
    print("QBENCH_JSON:" + json.dumps(out), flush=True)


if __name__ == "__main__":
    main()
