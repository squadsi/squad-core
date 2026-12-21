"""v2/prompt_cache.py — Anthropic (Bedrock) prompt-cache breakpoints.

Moved out of v2/agents/unified.py (cache audit 2026-10-27) so the policy has
one small home; unified re-exports every name for existing importers
(cost.litellm_hook, claude_runner, provider_adapter, tests).

Policy: breakpoints on tools (last schema) + system + first user message +
last tool result (≤ 4, Bedrock's max). The first-user breakpoint is placed only
when it can pay back — agent loops and continuing conversations; a one-shot
call caches its system/tools prefix only (see _first_user_breakpoint_pays).
"""
from __future__ import annotations

# ═══════════════════════════════════════════════════════════════════════
# Anthropic prompt caching (Bedrock)
# ═══════════════════════════════════════════════════════════════════════

def _is_anthropic_model(model: str) -> bool:
    """True for Bedrock Anthropic SKUs that support `cache_control: ephemeral`.
    Skip GLM/Qwen/Kimi/Gemma/Nova — different (or no) cache semantics."""
    if not model:
        return False
    m = model.lower()
    return ("anthropic.claude" in m) or ("/claude-" in m and "anthropic" in m)


def _strip_cache_control(messages: list) -> list:
    """Return a NEW message list with every `cache_control` block
    removed, collapsing single-block list content back to a plain
    string where possible.

    Makes `_apply_anthropic_cache_breakpoints` idempotent: re-running it
    on a message list that already carries breakpoints (the
    persistent-conversation reload path) no longer accumulates a 5th
    cache_control block and trips Bedrock's "max 4" 400.
    """
    if not messages:
        return messages
    out = []
    for m in messages:
        content = m.get("content") if isinstance(m, dict) else None
        if not isinstance(content, list):
            out.append(m)
            continue
        new_blocks = []
        for block in content:
            if isinstance(block, dict) and "cache_control" in block:
                block = {k: v for k, v in block.items() if k != "cache_control"}
            new_blocks.append(block)
        # Collapse `[{"type":"text","text":X}]` back to the plain string
        # form so downstream shape checks (role==user/system with str
        # content) behave exactly as on a fresh conversation.
        if (
            len(new_blocks) == 1
            and isinstance(new_blocks[0], dict)
            and new_blocks[0].get("type") == "text"
            and set(new_blocks[0].keys()) <= {"type", "text"}
        ):
            out.append({**m, "content": new_blocks[0].get("text", "")})
        else:
            out.append({**m, "content": new_blocks})
    return out


def _first_user_breakpoint_pays(
    messages: list, tools: list | None, agentic: bool | None,
) -> bool:
    """Should the FIRST user message carry a cache breakpoint?

    A breakpoint at the end of a single-shot prompt (system + one user
    message, nothing after it) is only ever read back by a byte-identical
    request inside the 5-minute TTL — yet every call pays the 1.25× write
    premium on the volatile user tokens. Prod 2026-10-20..27 (cache audit):
    the single-shot stages (validation, spec_generation, analysis sub-calls,
    classification, routing, conversation_summary) wrote ~5.3M cache tokens
    and read back ~0.2M — read/write 0.02-0.05, far below the ~0.28
    break-even. Agentic loops (planning/execution/discovery) read the same
    prefix every round and stay at 74-86 % hit.

    So: keep it for agent loops and continuing conversations, drop it for
    one-shot calls (the system breakpoint still caches a stable system
    prompt across calls).
      * explicit `agentic` from the caller wins (engine/executor pass True);
      * a message after the first user message → continuing conversation;
      * ≥ 2 tool schemas → an agent loop on its first round;
      * the caller already marked the first user message (hook re-entry
        after a call site applied its own breakpoints) → keep its decision.
    """
    if agentic is not None:
        return bool(agentic)
    first_user = -1
    for i, m in enumerate(messages):
        if isinstance(m, dict) and m.get("role") == "user":
            first_user = i
            break
    if first_user < 0:
        return False
    if first_user < len(messages) - 1:
        return True
    if tools and len(tools) >= 2:
        return True
    content = messages[first_user].get("content")
    return isinstance(content, list) and any(
        isinstance(b, dict) and b.get("cache_control") for b in content
    )


def _mark_last_text_block(content: list) -> list | None:
    """List-of-blocks content: return a copy with cache_control on the LAST
    block when it is a text block, else None (leave the message untouched)."""
    if not content or not isinstance(content[-1], dict) or content[-1].get("type") != "text":
        return None
    blocks = [dict(b) if isinstance(b, dict) else b for b in content]
    blocks[-1]["cache_control"] = {"type": "ephemeral"}
    return blocks


def _apply_anthropic_cache_breakpoints(
    messages: list, model: str, *, tools: list | None = None, agentic: bool | None = None,
) -> list:
    """Insert prompt-cache breakpoints for Bedrock Anthropic.

    Strategy (Anthropic supports up to 4 breakpoints per request):
      1. System prompt — static across all rounds of a session.
      2. First user message — the task description, also static.
      3. Tools array — see `_apply_anthropic_cache_to_tools` (called
         from the LLM call site, not from here, since tools live
         outside the messages list).
      4. Last tool result — re-cache the conversation up to here so
         subsequent rounds replay from this point at cache-read rate.

    Returns a NEW list of messages (does not mutate input). For non-
    Anthropic models, returns `messages` unchanged.

    Cost math: Sonnet 4.6 base is $3/1M input, cache-read is $0.30/1M.
    For a 40-round agentic loop where the system+tools+task is mostly
    stable, ~80% of input is cacheable → roughly 70% input-token savings.
    """
    if not _is_anthropic_model(model) or not messages:
        return messages

    # Decide BEFORE stripping: a caller-placed first-user breakpoint is intent.
    want_user = _first_user_breakpoint_pays(messages, tools, agentic)

    # 2026-06-10 — IDEMPOTENCY (root-cause fix, Bedrock "max 4 cache_control
    # blocks, found 5" 400s). The executor's persistent-conversation
    # feature saves the message list WITH cache_control blocks baked in,
    # reloads it for the next todo, appends a new task, and re-runs this
    # function — so breakpoints ACCUMULATED across todos: first todo 4
    # (ok), second+ → 5 (Bedrock 400). Reproduced directly:
    #   loaded breakpoints before re-apply: 3 → after: 4 → +1 tools = 5.
    # Fix: strip ALL existing cache_control blocks first, so this
    # function always produces exactly its own ≤4 (the tools breakpoint
    # added separately by _apply_anthropic_cache_to_tools makes the 4th;
    # we place at most 3 here — system + first user + last tool result).
    messages = _strip_cache_control(messages)

    out = []
    # 1) System message → list-of-blocks form with a cache breakpoint.
    sys_done = False
    user_done = not want_user  # single-shot: no breakpoint on the volatile task
    last_tool_idx = -1
    for i, m in enumerate(messages):
        if m.get("role") == "tool":
            last_tool_idx = i

    for i, m in enumerate(messages):
        role = m.get("role", "")
        content = m.get("content", "")

        if role == "system" and not sys_done and isinstance(content, str) and content:
            out.append({
                "role": "system",
                "content": [{
                    "type": "text",
                    "text": content,
                    "cache_control": {"type": "ephemeral"},
                }],
            })
            sys_done = True
            continue
        if role == "system" and not sys_done and isinstance(content, list):
            # Multi-block system prompt: mark its last text block (was left
            # without any breakpoint before).
            sys_done = True
            marked = _mark_last_text_block(content)
            out.append({**m, "content": marked} if marked is not None else m)
            continue

        if role == "user" and not user_done and isinstance(content, list) and content:
            user_done = True
            marked = _mark_last_text_block(content)
            out.append({**m, "content": marked} if marked is not None else m)
            continue

        if role == "user" and not user_done and isinstance(content, str) and content:
            # First user message = the task. Also static across rounds.
            out.append({
                "role": "user",
                "content": [{
                    "type": "text",
                    "text": content,
                    "cache_control": {"type": "ephemeral"},
                }],
            })
            user_done = True
            continue

        # 3) Last tool result gets a cache breakpoint so the running
        #    conversation up to here is cached for the next round.
        if i == last_tool_idx and role == "tool" and isinstance(content, str):
            out.append({
                **m,
                "content": [{
                    "type": "text",
                    "text": content,
                    "cache_control": {"type": "ephemeral"},
                }],
            })
            continue

        out.append(m)
    return out


def _count_cache_control_in_messages(messages: list | None) -> int:
    """Diagnostic helper — count cache_control blocks in the messages
    list. Used by the SQ_DEBUG_LITELLM_CACHE path to confirm that
    breakpoints are in the kwargs we pass to litellm.completion (i.e.
    LiteLLM either receives them or the caching break is downstream).
    """
    if not messages:
        return 0
    n = 0
    for m in messages:
        content = m.get("content") if isinstance(m, dict) else None
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("cache_control"):
                    n += 1
    return n


def _count_cache_control_in_tools(tools: list | None) -> int:
    """Diagnostic helper — count cache_control breakpoints in the
    tools array. See `_count_cache_control_in_messages`."""
    if not tools:
        return 0
    n = 0
    for t in tools:
        if isinstance(t, dict) and t.get("cache_control"):
            n += 1
    return n


def _apply_anthropic_cache_to_tools(tool_defs: list | None, model: str) -> list | None:
    """Add a `cache_control: ephemeral` breakpoint to the LAST tool
    definition for Anthropic models.

    Tool definitions are the largest static block in a typical agent
    request — ~10 tool schemas × 3-5 KB = 30-50 KB that previously
    re-billed at full input rate every round of a 20-round loop.
    Anthropic allows up to 4 cache breakpoints per request; this is
    the 4th (the other 3 are placed by `_apply_anthropic_cache_breakpoints`
    on system + first user + last tool result). Placing the cache
    marker on the LAST tool entry caches every preceding tool def
    too, so the whole tools array is one cache block.

    Returns a NEW list (shallow copies the entries it modifies). For
    non-Anthropic models, or empty/None input, returns the input as-is.
    LiteLLM forwards `cache_control` at the tool top-level through to
    Bedrock Anthropic without further transformation.
    """
    if not _is_anthropic_model(model) or not tool_defs:
        return tool_defs
    # 2026-06-10 — idempotency: drop any pre-existing cache_control on
    # every tool entry before re-marking the last one. Without this a
    # re-passed tools array (rare, but possible on retry paths) could
    # carry two breakpoints and contribute to the Bedrock "max 4" 400.
    out = [
        {k: v for k, v in dict(t).items() if k != "cache_control"}
        if isinstance(t, dict) else t
        for t in tool_defs
    ]
    last = dict(out[-1]) if isinstance(out[-1], dict) else out[-1]
    if isinstance(last, dict):
        last["cache_control"] = {"type": "ephemeral"}
        out[-1] = last
    return out
