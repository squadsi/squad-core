"""
v2/enhancements.py — Professional enhancements for Squad.

Each function wraps existing behavior. The original code is NEVER modified.
All features are behind feature flags — OFF by default.

Usage in orchestrator:
    from v2.feature_flags import is_enabled
    from v2.enhancements import check_scope, echo_feedback, check_revision_limit

    if is_enabled("scope_detection", tenant_id):
        scope_msg = check_scope(analysis_text, all_projects)
        if scope_msg:
            await self.wa_send(phone, scope_msg, channel, chat_id)
            return ""
"""

import re
from typing import Optional

# ══════════════════════════════════════════════════════════════════════
# 1. Auto Scope Detection — suggest !task when !bug is too big
# ══════════════════════════════════════════════════════════════════════

def estimate_scope(analysis_text: str, project_names: list[str]) -> dict:
    """
    Estimate the scope of an analysis result.

    Returns:
        {
            "level": "bug" | "task" | "feature",
            "file_count": int,
            "project_count": int,
            "has_migration": bool,
            "reason": str,
        }
    """
    # Count mentioned files
    files = re.findall(r'File:\s*\S+', analysis_text)
    file_count = len(files)

    # Count mentioned projects
    _analysis_lower = analysis_text.lower()
    projects_mentioned = set()
    for pname in project_names:
        if pname.lower() in _analysis_lower:
            projects_mentioned.add(pname)
    project_count = len(projects_mentioned)

    # Detect migration/schema changes
    _migration_signals = [
        "migration", "schema", "alter table", "new table", "database change",
        "add column", "create table", "drop column", "foreign key",
        "dbcontext", "modelbuilder", "makemigrations",
    ]
    has_migration = any(s in _analysis_lower for s in _migration_signals)

    # Determine scope level
    reasons = []
    if project_count > 1:
        reasons.append(f"{project_count} projects affected")
    if file_count > 8:
        reasons.append(f"{file_count} files to change")
    if has_migration:
        reasons.append("database migration needed")

    if project_count > 1 or file_count > 8 or has_migration:
        level = "feature" if (project_count > 2 or file_count > 12) else "task"
    elif file_count > 4:
        level = "task"
    else:
        level = "bug"

    return {
        "level": level,
        "file_count": file_count,
        "project_count": project_count,
        "has_migration": has_migration,
        "reason": ", ".join(reasons) if reasons else "small scope",
    }


def format_scope_warning(scope: dict) -> str:
    """Format a scope warning message for the user.

    Hierarchy (authoritative — see v2/entities.py):

        feature
          └── user_story  (many)
               └── bug / task  (siblings — identical state machines)
                    └── milestone  (one or more per bug/task)

    Bug and task are peers, NOT an upgrade path. Both own milestones.
    The only real "upgrade" from a single work unit is to a feature
    (umbrella over many user_stories) when the scope genuinely spans
    multiple independent work units.
    """
    if scope["level"] != "feature":
        # bug/task-sized scope — both handle one-or-more milestones
        # natively, so there is no upgrade path to warn about.
        return ""

    # Feature-sized scope — scope spans enough that grouping it under
    # a !feature umbrella (with user_stories + child bugs/tasks) is
    # worth suggesting.
    lines = [
        "This scope looks feature-sized:",
        f"  {scope['reason']}",
        "",
        "Recommended: use !feature to group this work under one umbrella",
        "(feature \u2192 user_stories \u2192 bugs/tasks \u2192 milestones).",
        "",
        "\u2705 Continue as-is",
        "\U0001f4cb Switch to !feature",
        "\u274c Cancel",
    ]
    return "\n".join(lines)


# ══════════════════════════════════════════════════════════════════════
# 2. Echo-Back on Revision — summarize what user corrected
# ══════════════════════════════════════════════════════════════════════

def generate_echo_back(feedback_text: str) -> str:
    """
    Generate a one-sentence echo of the user's feedback.
    Uses quick_llm (metadata tier, <$0.001).
    """
    try:
        from claude_runner import _get_litellm_model, model_out_limit, quick_llm
        _enh_model, _ = _get_litellm_model("metadata")
        echo = quick_llm(
            messages=[{
                "role": "user",
                "content": (
                    f"The user gave this feedback on a code analysis:\n\n"
                    f"\"{feedback_text[:500]}\"\n\n"
                    "Summarize in ONE short sentence what the user is correcting or requesting. "
                    "Start with 'Understood \u2014'. Keep it under 30 words. "
                    "Output ONLY the summary, nothing else."
                ),
            }],
            task_type="metadata",
            max_tokens=model_out_limit(_enh_model),
        )
        if echo and len(echo.strip()) > 10:
            return echo.strip()
    except Exception:
        pass
    return "Understood \u2014 re-analyzing with your feedback."


# ══════════════════════════════════════════════════════════════════════
# 3. Revision Counter — after N revisions, offer alternatives
# ══════════════════════════════════════════════════════════════════════

def count_revisions(messages: list) -> int:
    """Count how many revision messages the user has sent (excluding original task)."""
    user_msgs = sum(1 for m in (messages or []) if m.get("role") == "user")
    return max(0, user_msgs - 1)  # Subtract the original task


def format_revision_limit_message(revision_count: int) -> str:
    """Format message when revision limit is reached."""
    return (
        f"I've revised {revision_count} times on this task. Would you like to:\n"
        "  1. Start a completely fresh analysis\n"
        "  2. Tell me exactly which file to look at\n"
        "  3. Cancel and describe the task differently\n\n"
        "Reply with 1, 2, or 3."
    )


MAX_REVISIONS = 3


# ══════════════════════════════════════════════════════════════════════
# 4. Mid-Analysis Clarification — detect confusion, ask user
# ══════════════════════════════════════════════════════════════════════

def build_clarification_nudge(round_num: int, max_rounds: int, tool_calls: int) -> str:
    """
    Build a clarification nudge to inject into the analysis conversation
    when the agent appears stuck.
    """
    remaining = max_rounds - round_num
    return (
        f"SYSTEM NOTICE: You've used {round_num} of {max_rounds} investigation rounds "
        f"and made {tool_calls} tool calls without reaching a conclusion.\n"
        f"You have {remaining} rounds left.\n\n"
        "You MUST do ONE of these NOW:\n"
        "A) Write your COMPLETE analysis based on what you've found so far\n"
        "B) If you genuinely need user input to proceed, write EXACTLY:\n"
        "   CLARIFICATION_NEEDED: [your specific question for the user]\n\n"
        "Do NOT continue searching without direction."
    )


def extract_clarification_question(text: str) -> str | None:
    """
    Check if the model's output contains a clarification request.
    Returns the question if found, None otherwise.
    """
    m = re.search(r'CLARIFICATION_NEEDED:\s*(.+)', text, re.DOTALL)
    if m:
        question = m.group(1).strip()
        # Clean up — remove any trailing analysis text after the question
        question = question.split("\n\n")[0].strip()
        if len(question) > 10:
            return question
    return None


# ══════════════════════════════════════════════════════════════════════
# 5. Analysis Checkpointing — save progress for crash recovery
# ══════════════════════════════════════════════════════════════════════

def save_checkpoint(session_id: str, round_num: int, tool_calls: int, messages: list):
    """Save analysis checkpoint to DB for crash recovery."""
    try:
        from v2.orchestration import session_manager
        # Only save last 20 messages to keep size manageable
        _snapshot = messages[-20:] if len(messages) > 20 else messages
        checkpoint = {
            "round": round_num,
            "tool_calls": tool_calls,
            "messages_count": len(messages),
            "messages_snapshot": _snapshot,
        }
        session_manager.update(session_id, data={"analysis_checkpoint": checkpoint})
    except Exception as e:
        print(f"[checkpoint] Save failed (non-blocking): {e}", flush=True)


def load_checkpoint(session_id: str) -> dict | None:
    """Load analysis checkpoint from DB. Returns None if no checkpoint."""
    try:
        from v2.orchestration import session_manager
        session = session_manager.get_session_by_id(session_id)
        if session:
            data = session.get("data") or {}
            return data.get("analysis_checkpoint")
    except Exception:
        pass
    return None


# ══════════════════════════════════════════════════════════════════════
# 6. Two-Phase Analysis — investigate with tools, synthesize without
# ══════════════════════════════════════════════════════════════════════

def extract_investigation_findings(messages: list) -> str:
    """
    Extract tool results from the conversation as structured findings.
    Used by Phase 2 (synthesis) to produce the final analysis.
    """
    findings = []
    _seen_content = set()

    for m in messages:
        role = m.get("role", "")

        # Tool results = investigation findings
        if role == "tool":
            content = m.get("content", "")
            if isinstance(content, str) and content.strip():
                # Deduplicate — same content from repeated searches
                _hash = hash(content[:200])
                if _hash in _seen_content:
                    continue
                _seen_content.add(_hash)
                findings.append(content[:2000])

        # Assistant text that contains real analysis (not just tool call preamble)
        elif role == "assistant":
            content = m.get("content", "")
            if isinstance(content, str) and len(content) > 100:
                # Strip XML tool call tags — they leak into synthesis output
                _clean = re.sub(r'<[a-z_]+>.*?</[a-z_]+>', '', content, flags=re.DOTALL).strip()
                # Skip if it's just preamble ("I'll investigate...", "Let me search...")
                _preamble_signals = ["let me", "i'll ", "i will ", "let's ", "searching for", "looking at"]
                if len(_clean) > 200 and not any(_clean.lower().startswith(s) for s in _preamble_signals):
                    findings.append(f"[Agent notes]: {_clean[:1000]}")

    # Keep last 15 findings — most recent are most relevant
    return "\n\n---\n\n".join(findings[-15:])


def build_synthesis_prompt(
    task: str,
    findings: str,
    system_prompt: str,
    user_language_hint: str = "",
) -> list[dict]:
    """
    Build the message list for Phase 2 (synthesis).
    No tools — model MUST write the analysis.
    """
    synthesis_instruction = (
        "You have completed your investigation. Below are your findings from reading "
        "and searching the codebase.\n\n"
        "NOW WRITE YOUR COMPLETE ANALYSIS.\n\n"
        "CRITICAL RULES:\n"
        "- Start DIRECTLY with '## Root Cause' or '## 1. Root Cause' — NO preamble\n"
        "- Do NOT say 'I'll investigate' or 'Let me search' — you ALREADY searched\n"
        "- Do NOT include XML tags like <search_codebase> or <tool_call>\n"
        "- Do NOT say you don't have access — the findings below ARE from the code\n"
        "- Write: root cause, affected files, exact code changes\n"
        "- Use the format: File: path | Current: code | Change to: code\n"
        "- Minimum-delta: `Current` must show ONLY the lines being replaced, "
        "not the whole function/class/file. If 3 lines change in a 200-line "
        "file, `Current` is ~3 lines. Split scattered edits into multiple "
        "small blocks instead of one giant block.\n"
        "- NEW files (no existing version) use `File: path (NEW)` with the "
        "full body under `Content:` — there's nothing to diff against.\n"
        "- Be thorough — this is your final answer\n"
    )
    if user_language_hint:
        synthesis_instruction += f"\n- Reply in {user_language_hint}\n"

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": (
            f"## Task\n\n{task}\n\n"
            f"## Your Investigation Findings\n\n{findings}\n\n"
            f"---\n\n{synthesis_instruction}"
        )},
    ]
    return messages


async def run_synthesis(
    messages: list[dict],
    model: str,
    extra_kwargs: dict,
    timeout: Optional[int] = None,  # kept as a no-op kwarg; synthesis never times out
) -> str:
    """
    Phase 2: Synthesize findings into analysis. NO tools.
    Returns analysis text. Retries with reduced context on failure.
    """
    import asyncio

    import litellm

    import model_capabilities as _mcap  # noqa: PLC0415 — listed cap first, then the vendor-card table
    from claude_runner import _safe_temperature  # noqa: PLC0415
    from contracts.model_limits import model_out_limit as _mol  # noqa: PLC0415
    _out_limit = _mcap.max_output_tokens(model) or _mol(model)
    _kwargs = {
        "model": model,
        "max_tokens": _out_limit,
        # _safe_temperature pins BOTH gemini-3 and kimi-k2* to 1.0
        # (each 400s / empties on temperature != 1.0); others stay 0.
        # Supersedes the old inline gemini-3-only check — adds Kimi.
        "temperature": _safe_temperature(model, 0),
        "messages": messages,
        "stream": False,
        # NO tools — model MUST write
    }
    _kwargs.update(extra_kwargs)
    _kwargs.pop("tools", None)
    _kwargs.pop("tool_choice", None)

    _best = ""

    from cost import context as _cost_ctx
    for attempt in range(3):
        try:
            # NOTE: no asyncio.wait_for — synthesis must complete.
            # 2026-05-17: scope tags the cost row with stage so this
            # synthesis run shows up under 'analysis_synthesis' in admin
            # cost views instead of falling under 'unknown'.
            with _cost_ctx.scope(stage="analysis_synthesis"):
                # ── 2026-05-25 explicit-charge (Option B) ──
                from cost.explicit_charge import (  # noqa: PLC0415
                    charge_completion,
                    mark_skip_hook_charge,
                )
                mark_skip_hook_charge(_kwargs)
                # asyncio.to_thread (not run_in_executor) — propagates
                # contextvars to the worker thread so the LiteLLM hook
                # reads the right tenant_id / spec_id from cost.context.
                # Pre-fix: run_in_executor with a lambda dropped the
                # context → every analysis_synthesis charge landed
                # under tenant_id=NULL in the `costs` ledger.
                import time as _t_syn  # noqa: PLC0415
                _t0_syn = _t_syn.perf_counter()
                resp = await asyncio.to_thread(litellm.completion, **_kwargs)
                charge_completion(
                    kwargs=_kwargs,
                    resp=resp,
                    latency_ms=int(
                        (_t_syn.perf_counter() - _t0_syn) * 1000
                    ),
                )
            content = resp.choices[0].message.content or ""

            # GLM reasoning: fallback to reasoning_content
            if len(content.strip()) < 100:
                rc = getattr(resp.choices[0].message, "reasoning_content", None)
                if rc and len(rc) > len(content):
                    content = rc

            if len(content.strip()) > len(_best):
                _best = content

            if len(content.strip()) > 500:
                print(f"[synthesis] Produced {len(content)} chars (attempt {attempt + 1})", flush=True)
                return content

            print(f"[synthesis] Too short ({len(content)} chars, attempt {attempt + 1}/3)", flush=True)

        except Exception as e:
            if "429" in str(e) or "rate" in str(e).lower():
                import time as _wait_time
                _wait = 15 * (attempt + 1)
                print(f"[synthesis] Rate limited, waiting {_wait}s (attempt {attempt + 1}/3)", flush=True)
                await asyncio.sleep(_wait)
                continue
            print(f"[synthesis] Error: {e}", flush=True)
            break

        # Reduce context for retry
        if len(messages) > 1 and len(messages[-1].get("content", "")) > 10000:
            _content = messages[-1]["content"]
            _half = len(_content) // 2
            messages[-1] = {**messages[-1], "content": _content[:_half]}
            _kwargs["messages"] = messages

    return _best
