"""Guarantee OpenAI-schema tool-call id integrity before an LLM call (2026-07-18).

Root cause of the multi-project discovery failure (Acme, 2026-07-18): on a
long (13-round / 43-message) discovery loop, DeepSeek-v4-pro — reached via the
litellm openai_compatible path — rejected the payload with:

    litellm.BadRequestError: OpenAIException - Failed to deserialize the JSON
    body into the target type: messages[43]: missing field `id`

DeepSeek's strict serde deserializer REQUIRES every assistant `tool_calls[].id`
(and every `tool` message's `tool_call_id`); Anthropic tolerates a missing/empty
one, so single-model Claude loops never hit it. When the model streamed a
tool_call with an empty id (or a tool result was appended without linkage), the
whole discovery bailed — a 400 is treated as PERMANENT (no fallback), so the
customer saw the honest "issue on my side" message.

This walks the message list right before the call and guarantees the invariant:
every assistant tool_call has a non-empty id, and every following tool message
references one — pairing tool results to tool_calls IN ORDER (the OpenAI wire
shape: assistant(tool_calls=[a,b]) → tool(a) → tool(b)). Pure, in-place,
idempotent (a no-op when ids are already present), never raises.
"""
from __future__ import annotations


def ensure_tool_call_ids(messages: list) -> list:
    """Repair missing tool-call ids in place so a strict openai_compatible
    provider (DeepSeek/GLM/Qwen) accepts the payload. No-op when every id is
    already present. Never raises."""
    if not isinstance(messages, list):
        return messages
    try:
        pending: list[str] = []  # assistant tool_call ids awaiting a tool msg
        for i, m in enumerate(messages):
            if not isinstance(m, dict):
                continue
            role = m.get("role")
            if role == "assistant" and m.get("tool_calls"):
                pending = []
                for j, tc in enumerate(m.get("tool_calls") or []):
                    if not isinstance(tc, dict):
                        continue
                    if not tc.get("id"):
                        tc["id"] = f"call_{i}_{j}"
                    pending.append(tc["id"])
            elif role == "tool":
                tcid = m.get("tool_call_id")
                if not tcid:
                    m["tool_call_id"] = pending.pop(0) if pending else f"call_orphan_{i}"
                elif tcid in pending:
                    pending.remove(tcid)
    except Exception:
        return messages
    return messages
