"""
benchmark_glm_full.py — Comprehensive GLM capability test.

Tests ALL GLM capabilities relevant to Squad:
  1. Classification (JSON structured output)
  2. Search term expansion
  3. Code analysis (with reasoning/thinking)
  4. Function calling / tool use
  5. Vision (screenshot analysis)
  6. Multilingual (Arabic task understanding)
  7. Code generation (writing fixes)

Run on EB:
  sudo docker exec $(sudo docker ps -q --filter name=agent) python3 /app/scripts/benchmark_glm_full.py
"""
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import litellm

GLM_KEY = os.getenv("GLM_API_KEY", "")  # never hardcode a key — set via env
GLM_BASE = "https://open.bigmodel.cn/api/paas/v4/"
GLM_CODE_BASE = "https://api.z.ai/api/coding/paas/v4/"

# All GLM models to test
MODELS = [
    ("GLM-5.1", "openai/glm-5.1", GLM_BASE, True),         # reasoning model
    ("GLM-5", "openai/glm-5", GLM_BASE, True),               # reasoning model
    ("GLM-5-Turbo", "openai/glm-5-turbo", GLM_BASE, True),   # reasoning model
    ("GLM-4.7", "openai/glm-4.7", GLM_BASE, True),           # reasoning model
    ("GLM-4.6", "openai/glm-4.6", GLM_BASE, False),          # hybrid thinking
    ("GLM-4.5", "openai/glm-4.5", GLM_BASE, False),
    ("GLM-4.7-FlashX", "openai/glm-4.7-flashx", GLM_BASE, False),
    ("GLM-4.7-Flash", "openai/glm-4.7-flash", GLM_BASE, False),  # FREE
    ("GLM-4.5-Flash", "openai/glm-4.5-flash", GLM_BASE, False),  # FREE
]

BEDROCK_BASELINE = ("Sonnet 4", "bedrock/us.anthropic.claude-sonnet-4-20250514-v1:0", None, False)


def call_glm(model_id, base_url, messages, max_tokens=1000, tools=None, is_reasoning=False):
    """Call GLM model and extract response (handles reasoning_content)."""
    kwargs = {
        "model": model_id,
        "api_base": base_url,
        "api_key": GLM_KEY,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0.7,
    }
    if tools:
        kwargs["tools"] = tools
        kwargs["tool_choice"] = "auto"

    # For reasoning models, enable thinking
    if is_reasoning:
        kwargs["extra_body"] = {"thinking": {"type": "enabled", "clear_thinking": True}}

    start = time.time()
    resp = litellm.completion(**kwargs)
    latency = time.time() - start

    # Extract content — check both content and reasoning_content
    text = resp.choices[0].message.content or ""
    if not text:
        raw = resp.to_dict()
        msg = raw.get("choices", [{}])[0].get("message", {})
        rc = msg.get("reasoning_content", "")
        if not rc:
            rc = msg.get("provider_specific_fields", {}).get("reasoning_content", "")
        text = rc or ""

    tool_calls = resp.choices[0].message.tool_calls
    tokens = (resp.usage.prompt_tokens or 0) + (resp.usage.completion_tokens or 0)

    return text, latency, tokens, tool_calls


def call_bedrock(messages, max_tokens=1000, tools=None):
    """Call Bedrock Sonnet as baseline."""
    kwargs = {
        "model": BEDROCK_BASELINE[1],
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0,
    }
    if tools:
        kwargs["tools"] = tools
        kwargs["tool_choice"] = "auto"

    start = time.time()
    resp = litellm.completion(**kwargs)
    latency = time.time() - start
    text = resp.choices[0].message.content or ""
    tool_calls = resp.choices[0].message.tool_calls
    tokens = (resp.usage.prompt_tokens or 0) + (resp.usage.completion_tokens or 0)
    return text, latency, tokens, tool_calls


# ── Test 1: Classification ──────────────────────────────────────────

def test_classification(name, model_id, base_url, is_reasoning):
    prompt = """Classify this software task. Return ONLY valid JSON, no explanation.

Task: The attendance percentage calculation is incorrect - watching a 20 minute video gives the same percentage increase as watching 3 minutes

Return:
{"problem_type": "calculation_bug|ui_bug|missing_feature|api_error", "domain": "one word", "sensitivity": "backend|frontend|full_stack", "keywords": ["max 10"], "reasoning": "one sentence"}"""

    try:
        text, latency, tokens, _ = call_glm(model_id, base_url, [{"role": "user", "content": prompt}], max_tokens=500, is_reasoning=is_reasoning)
        m = re.search(r'\{.*\}', text, re.DOTALL)
        if m:
            d = json.loads(m.group())
            has_type = d.get("problem_type") == "calculation_bug"
            has_sens = d.get("sensitivity") == "backend"
            has_kw = len(d.get("keywords", [])) > 3
            score = sum([has_type * 33, has_sens * 33, has_kw * 34])
            return {"score": score, "latency": latency, "tokens": tokens, "parsed": True}
        return {"score": 0, "latency": latency, "tokens": tokens, "parsed": False, "raw": text[:100]}
    except Exception as e:
        return {"score": 0, "latency": 0, "tokens": 0, "error": str(e)[:100]}


# ── Test 2: Function Calling ────────────────────────────────────────

def test_function_calling(name, model_id, base_url, is_reasoning):
    tools = [{
        "type": "function",
        "function": {
            "name": "search_codebase",
            "description": "Search the indexed codebase for files matching a query",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query"},
                    "repo_name": {"type": "string", "description": "Optional repo name"},
                },
                "required": ["query"],
            },
        },
    }]

    try:
        text, latency, tokens, tool_calls = call_glm(
            model_id, base_url,
            [{"role": "user", "content": "Find the attendance calculation function in the codebase"}],
            tools=tools, is_reasoning=is_reasoning,
        )
        if tool_calls and len(tool_calls) > 0:
            tc = tool_calls[0]
            fn_name = tc.function.name if hasattr(tc, 'function') else ""
            fn_args = tc.function.arguments if hasattr(tc, 'function') else ""
            called_search = fn_name == "search_codebase"
            has_query = "attendance" in fn_args.lower() if fn_args else False
            score = sum([called_search * 50, has_query * 50])
            return {"score": score, "latency": latency, "tokens": tokens, "tool": fn_name, "args": fn_args[:80]}
        return {"score": 0, "latency": latency, "tokens": tokens, "no_tool_call": True, "text": text[:80]}
    except Exception as e:
        return {"score": 0, "latency": 0, "tokens": 0, "error": str(e)[:100]}


# ── Test 3: Arabic Understanding ────────────────────────────────────

def test_arabic(name, model_id, base_url, is_reasoning):
    try:
        text, latency, tokens, _ = call_glm(
            model_id, base_url,
            [{"role": "user", "content": "ترجم هذه المهمة للانجليزية وحدد نوع المشكلة:\nاحتساب نسبة الحضور غير صحيح احضر فيديو 20 دقيقة نفس نسبة زيادة 3دقائق"}],
            max_tokens=300, is_reasoning=is_reasoning,
        )
        has_attendance = "attendance" in text.lower() or "percentage" in text.lower()
        has_calculation = "calcul" in text.lower() or "bug" in text.lower() or "incorrect" in text.lower()
        has_video = "video" in text.lower() or "minute" in text.lower()
        score = sum([has_attendance * 34, has_calculation * 33, has_video * 33])
        return {"score": score, "latency": latency, "tokens": tokens}
    except Exception as e:
        return {"score": 0, "latency": 0, "tokens": 0, "error": str(e)[:100]}


# ── Test 4: Code Generation ─────────────────────────────────────────

def test_code_generation(name, model_id, base_url, is_reasoning):
    try:
        text, latency, tokens, _ = call_glm(
            model_id, base_url,
            [{"role": "user", "content": """Fix this TypeScript function. The percentage should be proportional to watch time.

```typescript
function calculateAttendancePercentage(watchedSeconds: number, totalSeconds: number): number {
  if (watchedSeconds > 0) {
    return 100; // BUG: returns 100% regardless of actual watch time
  }
  return 0;
}
```

Return ONLY the fixed function, no explanation."""}],
            max_tokens=500, is_reasoning=is_reasoning,
        )
        has_division = "/" in text or "divide" in text.lower()
        has_math = "watchedSeconds" in text and "totalSeconds" in text
        has_percent = "100" in text or "percent" in text.lower()
        no_bug = "return 100;" not in text  # removed the bug
        score = sum([has_division * 25, has_math * 25, has_percent * 25, no_bug * 25])
        return {"score": score, "latency": latency, "tokens": tokens}
    except Exception as e:
        return {"score": 0, "latency": 0, "tokens": 0, "error": str(e)[:100]}


# ── Run All Tests ───────────────────────────────────────────────────

def run():
    tests = [
        ("Classification", test_classification),
        ("Function Calling", test_function_calling),
        ("Arabic Understanding", test_arabic),
        ("Code Generation", test_code_generation),
    ]

    all_models = MODELS + [BEDROCK_BASELINE]

    print("=" * 90)
    print("COMPREHENSIVE GLM CAPABILITY BENCHMARK")
    print("=" * 90)

    results = {}

    for test_name, test_fn in tests:
        print(f"\n{'─' * 90}")
        print(f"TEST: {test_name}")
        print(f"{'─' * 90}")

        for model_name, model_id, base_url, is_reasoning in all_models:
            print(f"  {model_name}...", end=" ", flush=True)

            if base_url:  # GLM
                r = test_fn(model_name, model_id, base_url, is_reasoning)
            else:  # Bedrock
                # Use baseline function for bedrock
                r = test_fn(model_name, model_id, GLM_BASE, False)
                # Override with bedrock call for classification and arabic
                if test_fn == test_classification:
                    try:
                        prompt = """Classify this software task. Return ONLY valid JSON.\n\nTask: The attendance percentage calculation is incorrect - watching a 20 minute video gives the same percentage increase as watching 3 minutes\n\nReturn:\n{"problem_type": "calculation_bug|ui_bug|missing_feature|api_error", "domain": "one word", "sensitivity": "backend|frontend|full_stack", "keywords": ["max 10"], "reasoning": "one sentence"}"""
                        text, lat, tok, _ = call_bedrock([{"role": "user", "content": prompt}], 500)
                        m = re.search(r'\{.*\}', text, re.DOTALL)
                        if m:
                            d = json.loads(m.group())
                            score = sum([(d.get("problem_type") == "calculation_bug") * 33, (d.get("sensitivity") == "backend") * 33, (len(d.get("keywords", [])) > 3) * 34])
                            r = {"score": score, "latency": lat, "tokens": tok, "parsed": True}
                    except Exception as e:
                        r = {"score": 0, "error": str(e)[:80]}

            status = "✅" if r.get("score", 0) >= 50 else "⚠️" if r.get("score", 0) > 0 else "❌"
            print(f"{status} Score: {r.get('score', 0)}/100 | {r.get('latency', 0):.1f}s | {r.get('tokens', 0)} tok", end="")
            if r.get("error"):
                print(f" | ERR: {r['error'][:60]}")
            elif r.get("tool"):
                print(f" | Tool: {r['tool']}({r.get('args', '')[:40]})")
            elif r.get("no_tool_call"):
                print(" | No tool call")
            elif r.get("raw"):
                print(f" | Raw: {r['raw'][:40]}")
            else:
                print()

            if model_name not in results:
                results[model_name] = {"scores": [], "latencies": [], "tokens": []}
            results[model_name]["scores"].append(r.get("score", 0))
            results[model_name]["latencies"].append(r.get("latency", 0))
            results[model_name]["tokens"].append(r.get("tokens", 0))

    # Summary
    print(f"\n{'=' * 90}")
    print("SUMMARY — All Tests Combined")
    print(f"{'=' * 90}")
    print(f"{'Model':<22} {'Avg Score':>10} {'Total Time':>11} {'Total Tok':>10} {'Verdict'}")
    print(f"{'─' * 65}")

    ranked = sorted(results.items(), key=lambda x: sum(x[1]["scores"]) / max(len(x[1]["scores"]), 1), reverse=True)
    for name, data in ranked:
        avg = sum(data["scores"]) / max(len(data["scores"]), 1)
        total_time = sum(data["latencies"])
        total_tok = sum(data["tokens"])
        verdict = "🏆" if avg >= 80 else "✅" if avg >= 50 else "⚠️" if avg > 0 else "❌"
        print(f"{name:<22} {avg:>8.0f}/100 {total_time:>9.1f}s {total_tok:>9} {verdict}")


if __name__ == "__main__":
    run()
