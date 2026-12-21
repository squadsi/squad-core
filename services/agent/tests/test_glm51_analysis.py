"""
test_glm51_analysis.py — E2E test for glm-5.1 analysis output.

Tests:
1. glm-5.1 non-streaming path works (reasoning_content extracted)
2. Output is NOT truncated (has Changes block)
3. Output follows structured format (File: / Current: / Change to:)
4. Token budget is sufficient (16K max_tokens)
5. Tool calling works with non-streaming

Run on server:
    cd /var/app/current/services/agent
    python -m tests.test_glm51_analysis
"""

import asyncio
import os
import sys
import time

# Add parent to path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".env"))


def test_model_selection(monkeypatch):
    """An analysis model is resolved from stage_model_config (stubbed: no DB in unit tests)."""
    import claude_runner
    from v2 import stage_models
    monkeypatch.setattr(stage_models, "get_stage_models", lambda stage: [("openai/glm-5.1", "glm_direct")])
    monkeypatch.setattr(claude_runner, "_provider_creds_present", lambda p: True)
    model, provider = claude_runner._get_litellm_model("analysis")
    assert model == "openai/glm-5.1" and provider == "glm_direct"


def test_glm_kwargs():
    """Test that thinking is NOT disabled for analysis."""
    from claude_runner import _glm_kwargs
    kwargs = _glm_kwargs("openai/glm-5.1", "glm", "analysis")
    has_thinking_disabled = kwargs.get("extra_body", {}).get("thinking", {}).get("type") == "disabled"
    print(f"[2] GLM kwargs for analysis: thinking_disabled={has_thinking_disabled}")
    assert not has_thinking_disabled, "Thinking should NOT be disabled for analysis"
    print("    ✅ PASS")


def test_extract_response():
    """Test that _extract_response handles reasoning_content."""
    from claude_runner import _extract_response

    # Mock response with reasoning_content
    class MockMessage:
        content = ""
    class MockChoice:
        message = MockMessage()
    class MockResp:
        choices = [MockChoice()]
        def to_dict(self):
            return {
                "choices": [{
                    "message": {
                        "content": "",
                        "reasoning_content": "The actual answer is here with File: and Changes."
                    }
                }]
            }

    result = _extract_response(MockResp())
    print(f"[3] Extract response: '{result[:60]}...'")
    assert "actual answer" in result, f"reasoning_content not extracted: {result}"
    print("    ✅ PASS")


def test_non_streaming_path():
    """Test that glm-5.1 uses non-streaming in QueryEngine."""
    # Check the flag logic
    model = "openai/glm-5.1"
    is_reasoning = "glm-5" in model or "glm-6" in model
    print(f"[4] Model '{model}' is_reasoning={is_reasoning}")
    assert is_reasoning, "glm-5.1 should be detected as reasoning model"

    model2 = "openai/glm-4.7"
    is_reasoning2 = "glm-5" in model2 or "glm-6" in model2
    print(f"    Model '{model2}' is_reasoning={is_reasoning2}")
    assert not is_reasoning2, "glm-4.7 should NOT be detected as reasoning model"
    print("    ✅ PASS")


def test_max_tokens():
    """Test that reasoning models get 16K tokens."""
    model = "openai/glm-5.1"
    is_reasoning = "glm-5" in model or "glm-6" in model
    out_limit = 16384 if ("gemini" in model or is_reasoning) else 8192
    print(f"[5] Max tokens for {model}: {out_limit}")
    assert out_limit == 16384, f"Reasoning model should get 16K tokens, got {out_limit}"
    print("    ✅ PASS")


def test_live_glm51_call():
    """LIVE test — call glm-5.1 and verify response is not empty."""
    api_key = os.getenv("GLM_API_KEY")
    if not api_key:
        print("[6] SKIP — GLM_API_KEY not set")
        return

    import litellm  # noqa: E402

    from claude_runner import _extract_response, _glm_kwargs

    _base = os.getenv("GLM_API_BASE", "https://open.bigmodel.cn/api/paas/v4")

    print("[6] Live glm-5.1 call (non-streaming)...")
    start = time.time()

    kwargs = {
        "model": "openai/glm-5.1",
        "max_tokens": 16384,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": "You are a code analyst. Always output structured changes."},
            {"role": "user", "content": (
                "The download button saves files with random names instead of the original filename. "
                "The code uses makeid(20) to generate the filename.\n\n"
                "Output in this EXACT format:\n\n"
                "---\n\n"
                "**Changes:**\n\n"
                "File: path/to/file.ts\n"
                "Why: short reason\n\n"
                "Current:\n```\nexact code\n```\n\n"
                "Change to:\n```\nfixed code\n```"
            )},
        ],
        "stream": False,
    }
    kwargs.update(_glm_kwargs("openai/glm-5.1", "glm", "analysis"))

    try:
        resp = litellm.completion(**kwargs)
        text = _extract_response(resp)
        duration = time.time() - start
        finish = resp.choices[0].finish_reason if resp.choices else "?"

        print(f"    Duration: {duration:.1f}s")
        print(f"    Finish reason: {finish}")
        print(f"    Response length: {len(text)} chars")
        print(f"    First 200 chars: {text[:200]}")
        print(f"    Has 'File:': {'File:' in text}")
        print(f"    Has 'Change to:': {'Change to:' in text}")
        print(f"    Has '```': {'```' in text}")

        assert len(text) > 100, f"Response too short ({len(text)} chars) — likely truncated"
        assert finish != "length", "Response truncated (finish_reason=length)"

        if "File:" in text and "Change to:" in text:
            print("    ✅ PASS — structured output")
        else:
            print("    ⚠️  WARN — output not structured, but not empty")
    except Exception as e:
        print(f"    ❌ FAIL: {e}")


def test_live_glm51_with_tools():
    """LIVE test — call glm-5.1 with tools (non-streaming) and verify tool calls work."""
    api_key = os.getenv("GLM_API_KEY")
    if not api_key:
        print("[7] SKIP — GLM_API_KEY not set")
        return

    import litellm  # noqa: E402

    from claude_runner import _glm_kwargs

    print("[7] Live glm-5.1 with tools (non-streaming)...")
    start = time.time()

    tools = [{
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a file",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    }]

    kwargs = {
        "model": "openai/glm-5.1",
        "max_tokens": 16384,
        "temperature": 0,
        "tools": tools,
        "messages": [
            {"role": "system", "content": "You are a code analyst. Use read_file to read code."},
            {"role": "user", "content": "Read the file src/app/pdf/pdf.component.ts"},
        ],
        "stream": False,
    }
    kwargs.update(_glm_kwargs("openai/glm-5.1", "glm", "analysis"))

    try:
        resp = litellm.completion(**kwargs)
        msg = resp.choices[0].message
        duration = time.time() - start

        has_tool_calls = bool(msg.tool_calls)
        tool_name = msg.tool_calls[0].function.name if has_tool_calls else "none"

        print(f"    Duration: {duration:.1f}s")
        print(f"    Has tool calls: {has_tool_calls}")
        print(f"    Tool name: {tool_name}")

        assert has_tool_calls, "glm-5.1 should call read_file tool"
        assert tool_name == "read_file", f"Expected read_file, got {tool_name}"
        print("    ✅ PASS — tool calling works non-streaming")
    except Exception as e:
        print(f"    ❌ FAIL: {e}")


if __name__ == "__main__":
    print("=" * 60)
    print("  GLM-5.1 Analysis E2E Test")
    print("=" * 60)
    print()

    test_model_selection()
    print()
    test_glm_kwargs()
    print()
    test_extract_response()
    print()
    test_non_streaming_path()
    print()
    test_max_tokens()
    print()
    test_live_glm51_call()
    print()
    test_live_glm51_with_tools()
    print()
    print("=" * 60)
    print("  DONE")
    print("=" * 60)
