"""v2/agents/tool_choice_policy.py — the force-emit round never sends tool_choice="none".

Live 2026-11-08 09:02 (forensic-ask-2026-11-09): /ask runs that spent their tool budget died
with litellm.UnsupportedParamsError "Bedrock doesn't support tool_choice=none" (qa/agent.py
sent "none" on the forced final round), classified PERMANENT → "Couldn't answer that just now".
deep_analysis (/analyze) had the identical line; discovery already kept "auto" on Bedrock but
still sent "none" to any other provider of its fallback chain.

qa-no-toolchoice-none (default on; rollback = off, env or feature_flags row, no restart):
the forced round keeps tool_choice="auto" with the tools list (dropping tools ALSO fails on
Bedrock once the history carries toolUse blocks — verified live 2026-07-13) and relies on the
"Output the answer JSON now" instruction; a model that still calls a tool is re-forced on the
next round, bounded by the loop's max rounds.
"""
from __future__ import annotations

from observability.logging import get_logger

_log = get_logger("squadcode.tool_choice_policy")

_OFF = ("0", "off", "false", "no", "disabled")


def enabled() -> bool:
    return True


def force_emit_tool_choice(model: str, legacy: str = "none") -> str:
    """tool_choice for a force-emit round: "auto" (flag on), else the caller's legacy value."""
    return "auto" if enabled() else legacy


def round_tool_choice(model: str, forced: bool) -> str:
    """tool_choice for one qa / deep-analysis round: "auto", or the force-emit choice."""
    return force_emit_tool_choice(model, "none") if forced else "auto"


def reforce(messages: list, agent: str, round_idx: int, tool_call_count: int) -> bool:
    """A forced round (tool_choice "auto") still called a tool: append the emit instruction
    again and return True (the caller forces the next round). False when the flag is off."""
    if not enabled():
        return False
    _log.warning(f"{agent}.force_emit_ignored", round=round_idx, tool_call_count=tool_call_count)
    messages.append({"role": "user", "content": (
        "Stop calling tools. Output the JSON now from the evidence you have. "
        "Start with `{` and end with `}`.")})
    return True
