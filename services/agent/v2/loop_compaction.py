"""Reusable in-loop context compaction (2026-07-17).

Same technique as claude_runner's executor compaction (#183), extracted so the
OTHER round-based agentic loops can use it under their OWN flags — starting with
discovery (the spec_gen loop: up to 100 rounds re-sending a growing context,
the biggest remaining token/latency driver, and the stage the founder felt as
"slow spec_gen").

Mechanism: once a message list exceeds a trigger token estimate, replace the
CONTENT of the OLDEST tool-result messages (role == "tool") with a short stub,
keeping the most recent ones full. Every message is preserved — so tool_use ↔
tool_result pairing stays intact — only stale tool-output BODIES shrink. Pure,
mutates in place, never raises.
"""
from __future__ import annotations

_TRIGGER_TOKENS = 110_000   # only compact once the running context is large
_KEEP_RECENT = 6            # keep the last N tool-results full
_STUB = (
    "[older tool output elided to save context — re-read the file/range or "
    "re-run the search if you need it again]"
)


def estimate_tokens(messages: list[dict]) -> int:
    """Rough ~4 chars/token estimate over the JSON-serialized messages. Generous
    overcount; used only as a soft trigger. Never raises."""
    try:
        import json
        return sum(len(json.dumps(m, ensure_ascii=False)) // 4 for m in messages)
    except Exception:
        return 0


def compact_tool_messages(
    messages: list[dict],
    *,
    enabled: bool,
    trigger_tokens: int = _TRIGGER_TOKENS,
    keep_recent: int = _KEEP_RECENT,
) -> list[dict]:
    """Stub the oldest tool-result bodies once the running context exceeds the
    trigger, keeping the most recent `keep_recent` full. No-op when disabled or
    under budget. Preserves message count + structure (only shrinks stale
    tool-output strings). Mutates in place and returns the list. Never raises."""
    if not messages or not enabled:
        return messages
    try:
        if estimate_tokens(messages) <= trigger_tokens:
            return messages
        tool_idxs = [i for i, m in enumerate(messages)
                     if isinstance(m, dict) and m.get("role") == "tool"]
        if len(tool_idxs) <= keep_recent:
            return messages
        for i in tool_idxs[:-keep_recent]:  # all but the most recent N
            c = messages[i].get("content")
            if isinstance(c, str) and len(c) > len(_STUB) and c != _STUB:
                messages[i]["content"] = _STUB
    except Exception:
        return messages
    return messages
