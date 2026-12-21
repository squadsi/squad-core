"""
# ⚠️ DEPRECATED:LEGACY — Replace with inline quick_llm() call. Used by: session history summarization.

summarizer.py — Compresses conversation history to free up context window

Mechanism:
- Every 20 messages → Haiku compresses the oldest 15 into a single summary
- Keeps the last 5 messages complete (recent context)
- Summary is added as the first message (system context)
- Result: 20 messages → 1 summary + 5 messages ≈ 70% reduction

Direct imitation of Claude Code approach.
"""

SUMMARIZE_THRESHOLD = 40   # Number of messages that trigger summarization (was 20)
KEEP_RECENT        = 10    # Number of complete messages to keep (was 5)
MAX_MSG_CHARS      = 1200  # Single message limit for compression (was 800)

# Note: the LLM call goes through claude_runner.quick_llm (see
# summarize_history below), which consults the active MODEL_PLAN.
# The orphaned `_client = anthropic.Anthropic(...)` / `_get_client`
# / `import anthropic` sat here unused since the quick_llm
# migration; removed 2026-04-22 so the Kimi-coverage audit doesn't
# keep flagging this file as a direct-Anthropic leak.


def should_summarize(history: list) -> bool:
    return len(history) >= SUMMARIZE_THRESHOLD


def summarize_history(history: list, project_name: str = "", lang: str = "en") -> list:
    """
    Compresses history and returns a compressed version.
    Input:  list of {role, content}
    Output: compressed list = [summary_msg] + history[-KEEP_RECENT:]
    """
    if not should_summarize(history):
        return history

    # The section we'll compress
    to_compress = history[:-KEEP_RECENT]
    to_keep     = history[-KEEP_RECENT:]

    # Prepare conversation text for compression
    conversation_text = ""
    for msg in to_compress:
        role    = msg.get("role", "user")
        content = msg.get("content", "")
        # Truncate long messages
        if isinstance(content, str) and len(content) > MAX_MSG_CHARS:
            content = content[:MAX_MSG_CHARS] + "...[truncated]"
        conversation_text += f"[{role.upper()}]: {content}\n\n"

    prompt = f"""You are summarizing a developer support conversation for an AI coding assistant.
Project: {project_name}

Summarize the following conversation into a compact context block.
The summary will replace the conversation history to free up context window.

Conversation to summarize:
---
{conversation_text}
---

Write a summary in this exact format:

[CONVERSATION SUMMARY]
Task: <what the user is trying to accomplish>
Discovered: <key findings from the codebase — files, functions, root causes>
Plan: <agreed steps / proposed solution>
Status: <current state — what's done, what's pending, what's waiting>
Key facts: <critical technical details to remember>
Language: {lang}
[END SUMMARY]

Be concise. Focus on facts, not conversation pleasantries.
Preserve all technical details: file paths, function names, line numbers, error messages."""

    try:
        from claude_runner import _get_litellm_model, model_out_limit, quick_llm
        _sum_model, _ = _get_litellm_model("metadata")
        summary_text = quick_llm([{"role": "user", "content": prompt}], task_type="metadata", max_tokens=model_out_limit(_sum_model)).strip()
    except Exception as e:
        # If compression fails, don't break the session — return history with simple truncation
        print(f"[summarizer] Compression failed: {e}")
        return history[-KEEP_RECENT:]

    # Build the new history
    summary_message = {
        "role": "user",
        "content": f"[Previous conversation context — read before responding]\n\n{summary_text}"
    }
    # Short dummy assistant response (must alternate user/assistant)
    ack_message = {
        "role": "assistant",
        "content": "Understood. I have the context from the previous conversation."
    }

    new_history = [summary_message, ack_message] + list(to_keep)
    print(f"[summarizer] Compressed: {len(history)} messages → {len(new_history)} (saved {len(history)-len(new_history)} slots)")
    return new_history
