"""
v2/roi.py — ROI Task Summary Calculator

Calculates time saved, human interaction time, and generates
a completion report for each task.
"""

from datetime import datetime

# Token pricing per 1M tokens (USD) — matches actual provider pricing
# Updated: April 2026
TOKEN_PRICING = {
    # Anthropic (Bedrock + direct)
    "sonnet-4":       {"input": 3.00, "output": 15.00},
    "haiku-4.5":      {"input": 0.80, "output": 4.00},
    "opus":           {"input": 15.00, "output": 75.00},
    # GLM (ZhipuAI)
    "glm-5.1":        {"input": 0.50, "output": 0.50},     # ¥3.5/M → ~$0.50
    "glm-4.7":        {"input": 0.50, "output": 0.50},     # ¥3.5/M → ~$0.50
    "glm-4.7-flash":  {"input": 0.00, "output": 0.00},     # FREE
    "glm-4.6":        {"input": 0.07, "output": 0.07},     # ¥0.5/M → ~$0.07
    "glm-4.5":        {"input": 0.07, "output": 0.07},
    # Amazon Nova (Bedrock)
    "nova-pro":       {"input": 0.80, "output": 3.20},
    "nova-lite":      {"input": 0.06, "output": 0.24},
    # Google Gemini
    "gemini-2.5":     {"input": 1.25, "output": 10.00},
    "gemini-2.0":     {"input": 0.10, "output": 0.40},
    # Fallback
    "unknown":        {"input": 1.00, "output": 3.00},
}


def _match_pricing(model_name: str) -> dict:
    """Match a model string to its pricing tier."""
    m = model_name.lower()
    if "glm-5" in m or "glm-6" in m:
        return TOKEN_PRICING["glm-5.1"]
    if "glm-4.7-flash" in m:
        return TOKEN_PRICING["glm-4.7-flash"]
    if "glm-4.7" in m:
        return TOKEN_PRICING["glm-4.7"]
    if "glm-4.6" in m or "glm-4.5" in m:
        return TOKEN_PRICING["glm-4.6"]
    if "nova-pro" in m:
        return TOKEN_PRICING["nova-pro"]
    if "nova-lite" in m:
        return TOKEN_PRICING["nova-lite"]
    if "haiku" in m:
        return TOKEN_PRICING["haiku-4.5"]
    if "opus" in m:
        return TOKEN_PRICING["opus"]
    if "sonnet" in m or "claude" in m:
        return TOKEN_PRICING["sonnet-4"]
    if "gemini-2.5" in m:
        return TOKEN_PRICING["gemini-2.5"]
    if "gemini" in m:
        return TOKEN_PRICING["gemini-2.0"]
    return TOKEN_PRICING["unknown"]


def calculate_cost(input_tokens: int, output_tokens: int, model: str = "") -> float:
    """Calculate USD cost from token counts and model name."""
    p = _match_pricing(model)
    return (input_tokens * p["input"] + output_tokens * p["output"]) / 1_000_000


# Base time estimates by intent (hours). Scaled by complexity signals below.
_BASE_ESTIMATES = {
    "bug_fix": 1.5,
    "feature": 4.0,
    "refactor": 3.0,
    "url_change": 1.0,
    "api_change": 2.5,
    "style_change": 0.5,
    "config_change": 0.5,
    "unknown": 1.5,
}


def estimate_human_hours(intent: str, n_files: int, tool_calls: int,
                         is_cross: bool = False, analysis_text: str = "") -> float:
    """
    Estimate human dev time from real analysis signals.
    Called right after analysis completes — all numbers come from the agent run.

    Args:
        intent: task intent (bug_fix, feature, etc.)
        n_files: number of files the analysis says need changing
        tool_calls: how many tool calls the agent made (proxy for trace complexity)
        is_cross: cross-project task
        analysis_text: the raw analysis — used to count file references if n_files is 0
    """
    import re

    base = _BASE_ESTIMATES.get(intent, _BASE_ESTIMATES["unknown"])

    # If n_files not provided, count from analysis text
    if n_files == 0 and analysis_text:
        _file_refs = set(re.findall(
            r'(?:File|path):\s*`?([^\s`\n]+\.\w{1,5})`?', analysis_text, re.IGNORECASE
        ))
        n_files = len(_file_refs)

    # Files: 1 file = 0.8x, 2-3 = 1x, 4-6 = 1.5x, 7+ = 2.5x
    if n_files >= 7:
        file_mult = 2.5
    elif n_files >= 4:
        file_mult = 1.5
    elif n_files >= 2:
        file_mult = 1.0
    else:
        file_mult = 0.8

    # Trace complexity: <10 calls = easy, 10-25 = medium, 25-50 = hard, 50+ = very hard
    if tool_calls >= 50:
        trace_mult = 2.0
    elif tool_calls >= 25:
        trace_mult = 1.5
    elif tool_calls >= 10:
        trace_mult = 1.0
    else:
        trace_mult = 0.7

    # Cross-project
    cross_mult = 1.5 if is_cross else 1.0

    hours = base * file_mult * trace_mult * cross_mult

    # Clamp: minimum 15 min, maximum 16 hours
    return max(0.25, min(16.0, round(hours, 1)))


_ACTION_VERBS = {
    "fix", "add", "update", "remove", "delete", "create", "implement",
    "migrate", "refactor", "rename", "move", "replace", "rewrite",
    "configure", "install", "upgrade", "downgrade", "deploy", "connect",
    "integrate", "enable", "disable", "patch", "resolve", "handle",
    "improve", "optimize", "clean", "merge", "split", "extract",
}

_GENERIC_WORDS = {
    "thinking", "make", "makes", "happen", "happens", "success",
    "great", "better", "improve", "things", "stuff", "task", "work",
    "done", "complete", "finish", "start", "begin",
}


def _is_valid_title(text: str) -> bool:
    """Return True if text is a specific technical title starting with an action verb."""
    if not text or len(text) > 70 or len(text) < 5:
        return False
    first_word = text.split()[0].lower().rstrip("s")  # normalize plural
    if first_word not in _ACTION_VERBS:
        return False
    # Reject if all words are generic
    words = {w.lower() for w in text.split()}
    if words.issubset(_GENERIC_WORDS | {"the", "a", "an", "it", "to", "in", "and"}):
        return False
    return True


def _generate_title(user_msgs: list) -> str:
    """Generate a short technical task title using Haiku. Falls back to heuristic."""
    if not user_msgs:
        return "Task"

    first_text = user_msgs[0].get("text", "").strip()[:600]
    if not first_text:
        return "Task"

    try:
        from claude_runner import model_out_limit
        from v2.api_client import get_anthropic_client
        client, model, _ = get_anthropic_client("metadata")
        if client:
            resp = client.messages.create(
                model=model,
                max_tokens=model_out_limit(model),
                system=(
                    "You are a technical task title generator. "
                    "Output ONLY a 3-6 word title that starts with an action verb and describes the specific change. "
                    "Good examples: 'Fix login redirect bug', 'Add OAuth token endpoint', 'Migrate stats to PostgreSQL', 'Remove unused auth middleware'. "
                    "Never output motivational phrases, vague descriptions, or anything that does not start with a technical action verb."
                ),
                messages=[{
                    "role": "user",
                    "content": f"Task: {first_text}\n\nTechnical title:",
                }],
            )
            title = resp.content[0].text.strip().strip('"').strip("'")
            if _is_valid_title(title):
                return title
    except Exception:
        pass

    # Heuristic fallback — first sentence of the user message
    import re
    text = re.sub(r'\s+', ' ', first_text)
    sentence = re.split(r'[.!?\n]', text)[0].strip()
    if len(sentence) > 60:
        sentence = sentence[:60].rsplit(' ', 1)[0]
    return sentence.capitalize() or "Task"


def calculate_roi(session: dict) -> dict:
    """
    Calculate ROI metrics from a completed session.

    Returns:
        {
            task_title: str,
            created_at: str,
            completed_at: str,
            duration_minutes: float,
            human_interactions: int,
            human_interaction_minutes: float,
            estimated_human_hours: float,
            time_saved_hours: float,
            time_saved_percent: float,
        }
    """
    messages = session.get("messages") or []
    detection = session.get("project_detection") or {}
    created = session.get("created_at")
    completed = session.get("completed_at") or session.get("updated_at")

    # Parse timestamps
    if isinstance(created, str):
        created = datetime.fromisoformat(created)
    if isinstance(completed, str):
        completed = datetime.fromisoformat(completed)

    # Duration
    duration = (completed - created) if (created and completed) else None
    duration_minutes = duration.total_seconds() / 60 if duration else 0

    # Human interactions: count real user messages AND button presses
    # (role="action" tokens like ✅/❌/yes/no). Otherwise ROI drops
    # artificially after the C4 role split that moved approval/rejection/
    # cancel tokens out of role="user".
    user_msgs = [m for m in messages if m.get("role") in ("user", "action")]
    human_interactions = len(user_msgs)

    # Estimate human interaction time:
    # Each message = ~30 seconds to read agent response + type reply
    human_interaction_minutes = human_interactions * 0.5

    # Task title — generated by Haiku, falls back to heuristic
    task_title = _generate_title(user_msgs)

    # Use pre-calculated estimate from analysis time (real signals)
    _token_data = session.get("roi_data") or {}
    estimated_human_hours = _token_data.get("estimated_human_hours", 0)
    if not estimated_human_hours:
        # Fallback: calculate now from whatever we have
        _det = detection
        _files = session.get("files_changed") or []
        if isinstance(_files, str):
            import json as _j
            try:
                _files = _j.loads(_files)
            except (ValueError, TypeError):
                _files = []
        estimated_human_hours = estimate_human_hours(
            intent=_det.get("intent", "unknown"),
            n_files=len(_files),
            tool_calls=_token_data.get("analysis_tool_calls", 0),
            is_cross=_det.get("is_cross_project", False),
            analysis_text=session.get("context_summary", ""),
        )

    # Time saved
    agent_hours = duration_minutes / 60 if duration_minutes else 0
    time_saved_hours = max(0, estimated_human_hours - agent_hours)
    time_saved_percent = (time_saved_hours / estimated_human_hours * 100) if estimated_human_hours > 0 else 0

    # Cost calculation from token usage (if available)
    _input_tokens = _token_data.get("input_tokens", 0)
    _output_tokens = _token_data.get("output_tokens", 0)
    _total_tokens = _input_tokens + _output_tokens
    _cost = _token_data.get("cost_usd", 0)

    return {
        "task_title": task_title,
        "created_at": created.isoformat() if created else "",
        "completed_at": completed.isoformat() if completed else "",
        "duration_minutes": round(duration_minutes, 1),
        "human_interactions": human_interactions,
        "human_interaction_minutes": round(human_interaction_minutes, 1),
        "estimated_human_hours": estimated_human_hours,
        "time_saved_hours": round(time_saved_hours, 1),
        "time_saved_percent": round(time_saved_percent, 1),
        "input_tokens": _input_tokens,
        "output_tokens": _output_tokens,
        "total_tokens": _total_tokens,
        "cost_usd": _cost,
    }


def format_roi_message(roi: dict) -> str:
    """Format ROI data as a WhatsApp-friendly message."""
    _dur = roi["duration_minutes"]
    if _dur >= 60:
        _dur_str = f"{_dur / 60:.1f} hours"
    else:
        _dur_str = f"{_dur:.0f} minutes"

    _saved = roi["time_saved_hours"]
    if _saved >= 1:
        _saved_str = f"{_saved:.1f} hours"
    else:
        _saved_str = f"{_saved * 60:.0f} minutes"

    msg = (
        f"📊 *Task Summary*\n\n"
        f"*Task:* {roi['task_title']}\n"
        f"*Started:* {_format_time(roi['created_at'])}\n"
        f"*Completed:* {_format_time(roi['completed_at'])}\n"
        f"*Duration:* {_dur_str}\n\n"
        f"*Human interactions:* {roi['human_interactions']} messages ({roi['human_interaction_minutes']} min)\n"
        f"*Estimated human time:* {roi['estimated_human_hours']} hours\n"
        f"*Time saved:* {_saved_str} ({roi['time_saved_percent']:.0f}%)\n"
    )

    # Dev mode: show cost breakdown
    import os
    if os.getenv("SQUADCODE_DEV_VERBOSE", "") == "1":
        _tokens = roi.get("total_tokens", 0)
        _cost = roi.get("cost_usd", 0)
        _in = roi.get("input_tokens", 0)
        _out = roi.get("output_tokens", 0)
        if _tokens:
            msg += (
                f"\n💰 *Cost Breakdown*\n"
                f"Input: {_in:,} tokens\n"
                f"Output: {_out:,} tokens\n"
                f"Total: {_tokens:,} tokens\n"
                f"*Cost: ${_cost:.3f}*\n"
            )

    return msg


def _format_time(iso_str: str) -> str:
    """Format ISO timestamp to readable string."""
    if not iso_str:
        return "—"
    try:
        dt = datetime.fromisoformat(iso_str)
        return dt.strftime("%b %d, %H:%M")
    except Exception:
        return iso_str[:16]
