"""
benchmark_models.py — E2E model comparison for Squad analysis.

Tests the same task across all available Bedrock + Gemini models.
Measures: response quality, speed, cost, and accuracy.

Run on EB:
  sudo docker exec $(sudo docker ps -q --filter name=agent) python3 /app/scripts/benchmark_models.py

Or locally with DATABASE_URL set.
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# ── Test Tasks ──────────────────────────────────────────────────────

TASKS = [
    {
        "id": "arabic_attendance",
        "original": "احتساب نسبة الحضور غير صحيح احضر فيديو 20 دقيقة نفس نسبة زيادة 3دقائق",
        "english": "The attendance percentage calculation is incorrect - watching a 20 minute video gives the same percentage increase as watching 3 minutes",
        "expected_domain": "progress_tracking",
        "expected_type": "calculation_bug",
        "expected_sensitivity": "backend",
        "expected_files": ["progress", "attendance", "watch", "duration"],
    },
    {
        "id": "arabic_attachments",
        "original": "المرفقات غير واضحة واذا لم يذهب العميل في كل درس لخانة المرفقات لا يعرف انه هناك مرفقات",
        "english": "The attachments are unclear, and if the client doesn't go to the attachments tab in each lesson, they won't know there are attachments",
        "expected_domain": "content",
        "expected_type": "ui_bug",
        "expected_sensitivity": "frontend",
        "expected_files": ["attachment", "lesson", "course", "tab"],
    },
]

# ── Models to Test ──────────────────────────────────────────────────

MODELS = [
    {
        "name": "Gemini 3.1 Pro",
        "provider": "gemini",
        "model_id": "gemini/gemini-3.1-pro-preview",
        "tier": "analysis",
        "cost_per_1m_input": 1.25,
        "cost_per_1m_output": 5.00,
    },
    {
        "name": "Gemini 2.5 Flash",
        "provider": "gemini",
        "model_id": "gemini/gemini-2.5-flash",
        "tier": "metadata",
        "cost_per_1m_input": 0.075,
        "cost_per_1m_output": 0.30,
    },
    {
        "name": "Claude Sonnet 4 (Bedrock)",
        "provider": "bedrock",
        "model_id": "bedrock/us.anthropic.claude-sonnet-4-20250514-v1:0",
        "tier": "execution",
        "cost_per_1m_input": 3.00,
        "cost_per_1m_output": 15.00,
    },
    {
        "name": "Claude Haiku 4.5 (Bedrock)",
        "provider": "bedrock",
        "model_id": "bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0",
        "tier": "metadata",
        "cost_per_1m_input": 0.80,
        "cost_per_1m_output": 4.00,
    },
    {
        "name": "Amazon Nova Pro (Bedrock)",
        "provider": "bedrock",
        "model_id": "bedrock/us.amazon.nova-pro-v1:0",
        "tier": "analysis",
        "cost_per_1m_input": 0.80,
        "cost_per_1m_output": 3.20,
    },
    {
        "name": "Amazon Nova Lite (Bedrock)",
        "provider": "bedrock",
        "model_id": "bedrock/us.amazon.nova-lite-v1:0",
        "tier": "metadata",
        "cost_per_1m_input": 0.06,
        "cost_per_1m_output": 0.24,
    },
    {
        "name": "Llama 3.3 70B (Bedrock)",
        "provider": "bedrock",
        "model_id": "bedrock/us.meta.llama3-3-70b-instruct-v1:0",
        "tier": "analysis",
        "cost_per_1m_input": 0.72,
        "cost_per_1m_output": 0.72,
    },
]

# ── Classification Prompt ───────────────────────────────────────────

CLASSIFY_PROMPT = """Classify this software task. Return ONLY valid JSON.

Task: {task}

Return:
{{
  "problem_type": "calculation_bug|ui_bug|missing_feature|api_error|performance|security",
  "domain": "one or two words (e.g. progress_tracking, auth, billing)",
  "sensitivity": "backend|frontend|database|full_stack",
  "keywords": ["code-level search terms", "max 10"],
  "likely_files": ["file name patterns", "max 5"],
  "reasoning": "one sentence"
}}"""

# ── Search Term Expansion Prompt ────────────────────────────────────

EXPAND_PROMPT = """Given this task for a software project, generate search terms to find relevant source code.

Task: {task}

Return ONLY a JSON array of 10-15 lowercase strings:
["function_name", "variable_name", "file_pattern", "api_endpoint"]"""

# ── Run Benchmark ───────────────────────────────────────────────────

def call_model(model_id: str, prompt: str, max_tokens: int = 400) -> tuple[str, float, dict]:
    """Call a model and return (response, latency_seconds, usage)."""
    import litellm

    from claude_runner import _safe_temperature

    start = time.time()
    try:
        temp = _safe_temperature(model_id, 0)
        resp = litellm.completion(
            model=model_id,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=max_tokens,
            temperature=temp,
        )
        latency = time.time() - start
        text = resp.choices[0].message.content or ""
        usage = {
            "input_tokens": resp.usage.prompt_tokens if resp.usage else 0,
            "output_tokens": resp.usage.completion_tokens if resp.usage else 0,
        }
        return text, latency, usage
    except Exception as e:
        latency = time.time() - start
        return f"ERROR: {e}", latency, {"input_tokens": 0, "output_tokens": 0}


def score_classification(response: str, task: dict) -> dict:
    """Score classification accuracy."""
    import re
    scores = {"type": 0, "domain": 0, "sensitivity": 0, "keywords": 0, "total": 0}

    match = re.search(r'\{.*\}', response, re.DOTALL)
    if not match:
        return scores

    try:
        data = json.loads(match.group())
    except json.JSONDecodeError:
        return scores

    if data.get("problem_type") == task["expected_type"]:
        scores["type"] = 25
    if task["expected_domain"] in (data.get("domain", "") or "").lower():
        scores["domain"] = 25
    if data.get("sensitivity") == task["expected_sensitivity"]:
        scores["sensitivity"] = 25

    keywords = [k.lower() for k in (data.get("keywords") or [])]
    matches = sum(1 for exp in task["expected_files"] if any(exp in kw for kw in keywords))
    scores["keywords"] = min(25, int(matches / max(len(task["expected_files"]), 1) * 25))

    scores["total"] = sum(v for v in scores.values() if isinstance(v, int) and v != scores.get("total"))
    return scores


def score_expansion(response: str, task: dict) -> dict:
    """Score search term expansion quality."""
    import re
    match = re.search(r'\[.*?\]', response, re.DOTALL)
    if not match:
        return {"terms": 0, "relevance": 0, "total": 0}

    try:
        terms = json.loads(match.group())
    except json.JSONDecodeError:
        return {"terms": 0, "relevance": 0, "total": 0}

    term_score = min(50, len(terms) * 5)  # Up to 50 for having enough terms
    matches = sum(1 for exp in task["expected_files"] if any(exp in t.lower() for t in terms))
    relevance = min(50, int(matches / max(len(task["expected_files"]), 1) * 50))

    return {"terms": term_score, "relevance": relevance, "total": term_score + relevance}


def run_benchmark():
    print("=" * 90)
    print("SQUADCODE MODEL BENCHMARK")
    print("=" * 90)

    all_results = []

    for task in TASKS:
        print(f"\n{'─' * 90}")
        print(f"TASK: {task['id']}")
        print(f"  {task['english'][:80]}...")
        print(f"  Expected: type={task['expected_type']}, domain={task['expected_domain']}, sensitivity={task['expected_sensitivity']}")
        print(f"{'─' * 90}")

        for model in MODELS:
            print(f"\n  ▶ {model['name']}...")

            # Test 1: Classification
            classify_text, classify_time, classify_usage = call_model(
                model["model_id"],
                CLASSIFY_PROMPT.format(task=task["english"]),
            )
            classify_score = score_classification(classify_text, task)

            # Test 2: Search term expansion
            expand_text, expand_time, expand_usage = call_model(
                model["model_id"],
                EXPAND_PROMPT.format(task=task["english"]),
                max_tokens=200,
            )
            expand_score = score_expansion(expand_text, task)

            # Calculate cost
            total_input = classify_usage["input_tokens"] + expand_usage["input_tokens"]
            total_output = classify_usage["output_tokens"] + expand_usage["output_tokens"]
            cost = (total_input / 1_000_000 * model["cost_per_1m_input"] +
                    total_output / 1_000_000 * model["cost_per_1m_output"])

            total_time = classify_time + expand_time
            total_score = classify_score["total"] + expand_score["total"]

            result = {
                "task": task["id"],
                "model": model["name"],
                "classify_score": classify_score["total"],
                "expand_score": expand_score["total"],
                "total_score": total_score,
                "total_time": round(total_time, 2),
                "cost": round(cost, 6),
                "tokens": total_input + total_output,
                "error": "ERROR" in classify_text or "ERROR" in expand_text,
            }
            all_results.append(result)

            status = "✅" if not result["error"] else "❌"
            print(f"    {status} Score: {total_score}/200 | Time: {total_time:.1f}s | Cost: ${cost:.5f} | Tokens: {total_input + total_output}")
            print(f"       Classification: {classify_score} | Expansion: {expand_score}")

            if "ERROR" in classify_text:
                print(f"       ⚠️ Classify error: {classify_text[:100]}")
            if "ERROR" in expand_text:
                print(f"       ⚠️ Expand error: {expand_text[:100]}")

    # ── Summary ─────────────────────────────────────────────────────
    print(f"\n{'=' * 90}")
    print("SUMMARY — Ranked by Score (higher = better)")
    print(f"{'=' * 90}")
    print(f"{'Model':<30} {'Avg Score':>10} {'Avg Time':>10} {'Avg Cost':>12} {'Errors':>8}")
    print(f"{'─' * 70}")

    model_agg = {}
    for r in all_results:
        name = r["model"]
        if name not in model_agg:
            model_agg[name] = {"scores": [], "times": [], "costs": [], "errors": 0}
        model_agg[name]["scores"].append(r["total_score"])
        model_agg[name]["times"].append(r["total_time"])
        model_agg[name]["costs"].append(r["cost"])
        if r["error"]:
            model_agg[name]["errors"] += 1

    ranked = sorted(model_agg.items(), key=lambda x: sum(x[1]["scores"]) / len(x[1]["scores"]), reverse=True)
    for name, agg in ranked:
        avg_score = sum(agg["scores"]) / len(agg["scores"])
        avg_time = sum(agg["times"]) / len(agg["times"])
        avg_cost = sum(agg["costs"]) / len(agg["costs"])
        print(f"{name:<30} {avg_score:>8.0f}/200 {avg_time:>8.1f}s ${avg_cost:>10.5f} {agg['errors']:>6}")

    print(f"\n{'=' * 90}")
    print("RECOMMENDATION")
    print(f"{'=' * 90}")
    best = ranked[0][0] if ranked else "N/A"
    cheapest = min(ranked, key=lambda x: sum(x[1]["costs"]) / len(x[1]["costs"]))[0]
    fastest = min(ranked, key=lambda x: sum(x[1]["times"]) / len(x[1]["times"]))[0]
    print(f"  Best accuracy:  {best}")
    print(f"  Cheapest:       {cheapest}")
    print(f"  Fastest:        {fastest}")


if __name__ == "__main__":
    run_benchmark()
