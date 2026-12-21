"""v2/tool_refusal.py — when the executor's write tool REFUSES a write, the step
records why, the run stops repeating it, and the customer is told the real
our-side reason.

Live case 2026-11-09 (S-9GPC11 step 2, todo_11353e68d5604b71): the write tool
refused the planned new file docs/STRIPE.md 19 times over 3 attempts (17 times
in a row in attempt 2, 16 identical 2,736-token writes). Nothing recorded the
refusal: the zero-change evidence said "no tool timeout recorded; the run ended
without writing any file", the auto-retry told the model to "write the change NOW
with the file tools" — straight back into the same refusal — and the card said
"the run ended without writing any change" with no reason.

Now (flag on):
  * every refused write_file (a "⛔ BLOCKED" result) is classified (kind + path),
    kept on the run (bctx["tool_refusals"]) and written to the workspace's tool
    evidence (exec_build_budget.note_evidence, kind="tool_refused") that
    v2/orchestration/zero_change_replan reads after a zero-change attempt;
  * the 2nd IDENTICAL refusal (same kind + path) in a run ends the run (the model
    is told why), instead of 17 repeats;
  * the auto-retry directive and the re-plan header name the refusal and forbid
    repeating it; a todo whose last two attempts ended on the same refusals stops
    retrying;
  * the exhausted step's card states the refusal in plain English (no internal
    tool names), rendered by the language layer in the request's language.

Flag off -> nothing recorded, no early stop, legacy copy. Never raises.
"""
from __future__ import annotations

import re
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.tool_refusal")

_OFF = ("0", "off", "false", "no")
EVIDENCE_KIND = "tool_refused"
STOP_AFTER = 2          # identical refusals in one run before the run stops
_WRITE_TOOLS = frozenset({"write_file"})

# Refusal kinds (stable keys: ops line, evidence, card copy).
KINDS = ("docs_new_md", "readme_overwrite", "test_file", "infra_file", "path_outside", "other")

# Plain-English cause per kind for the CUSTOMER (no tool names, no internals).
CAUSE_EN: dict[str, str] = {
    "docs_new_md": "a safety rule on our side blocks creating new documentation files that are not in the plan",
    "readme_overwrite": "a safety rule on our side blocks replacing a README that is not in the plan",
    "test_file": "a rule on our side blocks writing test files unless you ask for tests",
    "infra_file": ("a safety rule on our side blocks changing infrastructure files (Docker, CI/CD, deploy "
                   "configuration) unless you name them in your request"),
    "path_outside": "the file path pointed outside the repository, so our side refused it",
    "other": "a safety rule on our side refused the change",
}

# One line for the MODEL / planner (what was refused and why, never retry it).
_WHY_MODEL: dict[str, str] = {
    "docs_new_md": "new documentation (.md) file not allowed for this step",
    "readme_overwrite": "whole-file README overwrite not in the plan",
    "test_file": "test files are not allowed (the user did not ask for tests)",
    "infra_file": "infrastructure file not authorized by the user",
    "path_outside": "path outside the repository",
    "other": "write refused by a safety rule",
}


def enabled() -> bool:
    return True


def classify(result: str) -> str:
    """The refusal kind of a write-tool result, or "" when it is not a refusal. Pure."""
    t = str(result or "").lstrip()
    if not t.startswith("⛔"):
        return ""
    low = t.lower()
    if "path traversal" in low:
        return "path_outside"
    if "infrastructure file" in low:
        return "infra_file"
    if "ask for tests" in low or "removes tests" in low or "test file" in low:
        return "test_file"
    if "readme" in low and "replacing the whole" in low:
        return "readme_overwrite"
    if ("documentation file" in low or "summary/notes file" in low or "a readme is only written" in low
            or "(.md)" in low):
        return "docs_new_md"
    return "other"


def _path_of(args: Optional[dict]) -> str:
    a = args or {}
    return str(a.get("path") or a.get("file_path") or "").strip()[:200]


def after_tool(name: str, args: Optional[dict], result: str, cwd: str, bctx: Optional[dict]) -> tuple[str, bool]:
    """Executor loop hook after one tool call: record a refused write and decide
    whether the run must stop. Returns (result_for_the_model, stop). Never raises."""
    try:
        from v2.orchestration.repair_brief import note_tool_result  # noqa: PLC0415 — tool-error count (repairbrief)
        note_tool_result(name, result, bctx)
        if name not in _WRITE_TOOLS or not enabled():
            return result, False
        kind = classify(result)
        if not kind:
            return result, False
        path = _path_of(args)
        rec = {"kind": kind, "path": path}
        refs = bctx.setdefault("tool_refusals", []) if isinstance(bctx, dict) else []
        n = 1 + sum(1 for r in refs if r.get("kind") == kind and r.get("path") == path)
        if n == 1:
            refs.append({**rec, "count": 1})
        else:
            for r in refs:
                if r.get("kind") == kind and r.get("path") == path:
                    r["count"] = n
        meta = (bctx or {}).get("rails_meta") if isinstance(bctx, dict) else None
        _log.info("tool_refusal.recorded", kind=kind, path=path[:120], count=n,
                  todo_id=str((meta or {}).get("todo_id") or "")[:24])
        if n == 1:   # one evidence record per distinct refusal (kept small)
            import exec_build_budget as _ebb  # noqa: PLC0415
            _ebb.note_evidence(cwd, {"kind": EVIDENCE_KIND, "refusal": kind, "path": path})
        if n >= STOP_AFTER:
            if isinstance(bctx, dict):
                bctx["tool_refusal_stop"] = rec
            _log.warning("tool_refusal.stop", kind=kind, path=path[:120], count=n)
            return (str(result) + "\n\n⛔ This exact write was refused " + str(n) + " times. The run stops here "
                    "— do not try it again."), True
        return (str(result) + "\n\nThis refusal is final for this file: do not repeat the same write. "
                "Continue with the other planned files, or finish."), False
    except Exception as e:  # noqa: BLE001
        _log.warning("tool_refusal.after_tool_failed", error=str(e)[:160])
        return result, False


def close_round(messages: list, tool_calls: list, tc) -> bool:
    """The run stops mid-round: every LATER tool_call of this round still gets a tool
    reply (a dangling tool_call breaks a resumed conversation). Returns True (stop)."""
    calls = list(tool_calls or [])
    rest = calls[calls.index(tc) + 1:] if tc in calls else []
    for t in rest:
        messages.append({"role": "tool", "tool_call_id": t.id,
                         "content": "(not run — the run stopped after a repeated refusal)"})
    return True


# ── evidence -> facts (zero_change_replan) ─────────────────────────────────

def refusals_in(evidence) -> list[dict]:
    """Distinct (kind, path) refusal records of one attempt's evidence."""
    out: list[dict] = []
    for e in evidence or []:
        if isinstance(e, dict) and e.get("kind") == EVIDENCE_KIND:
            r = {"kind": str(e.get("refusal") or "other"), "path": str(e.get("path") or "")[:200]}
            if r not in out:
                out.append(r)
    return out


def model_fact(r: dict) -> str:
    return (f"the write of `{r.get('path') or '?'}` was REFUSED "
            f"({_WHY_MODEL.get(r.get('kind') or 'other', _WHY_MODEL['other'])})")


def retry_rule(refs: list[dict]) -> str:
    """The binding line of the auto-retry / re-plan for refused writes."""
    if not refs:
        return ""
    paths = ", ".join(f"`{r.get('path') or '?'}`" for r in refs[:4])
    return (f"Those writes were REFUSED by a safety rule ({paths}) — repeating the same write will be refused "
            "again. Do NOT attempt it again: change only files the rules allow, or, if the step cannot be "
            "done without it, stop and say so in your final answer.")


def token(refs: list[dict]) -> str:
    """Compact, parseable form for the exhausted milestone error."""
    return ",".join(f"{r.get('kind') or 'other'}:{(r.get('path') or '?').replace(',', '_').replace(' ', '_')}"
                    for r in refs[:4])


_TOKEN_RE = re.compile(r"\brefused=([^\s|]+)")


def parse_token(err: str) -> list[dict]:
    m = _TOKEN_RE.search(str(err or ""))
    if not m:
        return []
    out = []
    for part in m.group(1).split(","):
        k, _, p = part.partition(":")
        if k:
            out.append({"kind": k if k in CAUSE_EN else "other", "path": p})
    return out


def customer_reason_en(refs: list[dict], attempts: int) -> str:
    """Plain English, one clause, no trailing period, no tool names."""
    r = refs[0]
    path = r.get("path") or ""
    what = f"write `{path}`" if path and path != "?" else "write the change"
    cause = CAUSE_EN.get(r.get("kind") or "other", CAUSE_EN["other"])
    return (f"the {attempts} automatic tries wrote no file because our system refused to {what}: {cause} "
            "— this is on our side, not your request")


def repeat_stop(history: list) -> bool:
    """True when the last two zero-change attempts ended on the SAME refusals:
    a third attempt would hit them again."""
    if not enabled() or len(history or []) < 2:
        return False
    a, b = (refusals_in((history[-1] or {}).get("evidence")), refusals_in((history[-2] or {}).get("evidence")))
    return bool(a) and sorted(map(str, a)) == sorted(map(str, b))


__all__ = ["CAUSE_EN", "EVIDENCE_KIND", "KINDS", "STOP_AFTER", "after_tool", "classify", "close_round",
           "customer_reason_en", "enabled", "model_fact", "parse_token", "refusals_in", "repeat_stop",
           "retry_rule", "token"]
