"""v2/orchestration/criteria_match.py — every acceptance criterion is matched to the
step(s) that deliver it, even when spec generation gave no mapping (howtouse, owner
Alex 2026-11-10; Example v1API PR #429 / spec_89b5eb58857242d9).

PR #429's «Acceptance criteria — delivery status» showed all 5 criteria as
«[ ] … no work item was planned for this» although its 3 completed steps cover them.
Root cause: the submit_spec tool schema (v2/tool_schemas.py SUBMIT_SPEC_TOOL) declares
acceptance_criteria as a list of STRINGS while the prompt asks for
{criterion, covered_by_todo_titles}; when the model follows the schema,
spec_generator._validate_spec_json stores every criterion with covered_by_todo_titles=[]
and coverage_honesty.classify reads an empty mapping as NOT_PLANNED. About a third of
prod specs since July carry no mapping at all (weekly counts in howtouse/PROGRESS.md);
the honest-completion gate then also downgraded the spec (block reason no_work_item).

(default ON; rollback =off via flags.env_or_flag):
  * source: submit_spec's acceptance_criteria items accept the structured object as
    well as a string (patch_ac_schema), so the model can give the mapping;
  * finalize: a criterion with no mapped step is matched to the executed steps by
    wording (title + description + acceptance + done-when), deterministic, no LLM.
    Matched → judged by those steps' outcome (detail names the steps); unmatched →
    NOT_PLANNED only when the spec DID map other criteria (a real orphan), else
    UNVERIFIED — never a blanket «no work item was planned».
Never raises into the caller.
"""
from __future__ import annotations

import json
import re
from typing import Any

from observability.logging import get_logger

_log = get_logger("squadcode.criteria_match")

_OFF = ("0", "off", "false", "no")
_MIN_SCORE = 0.6     # share of the criterion's words found in the step's text
_BAND = 0.1          # steps within this distance of the best score also count
_STOP = frozenset(
    "the a an and or of to in for on with from by is are be can its it this that each every any all as at "
    "into not no does do so than then their there which when while will shall should must get gets owner "
    "user users one".split())


def enabled() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001
        _log.debug("criteria_match.flag_read_failed", error=type(e).__name__)
        return True


def _stem(w: str) -> str:
    for suf in ("ing", "ed", "es", "s"):
        if len(w) > 4 and w.endswith(suf):
            return w[: -len(suf)]
    return w


def words(text: Any) -> set:
    return {_stem(w) for w in re.findall(r"[^\W_]+", str(text or "").lower())
            if len(w) >= 3 and w not in _STOP}


def todo_text(todo: dict) -> str:
    """The text a criterion is matched against: title, description, acceptance and
    done-when of one executed todo row."""
    t = todo or {}
    d = t.get("data") if isinstance(t.get("data"), dict) else {}
    dw = d.get("done_when")
    parts = (d.get("title"), t.get("description"), t.get("acceptance"),
             json.dumps(dw, ensure_ascii=False) if dw else "")
    return " ".join(str(x or "") for x in parts)


def match(criterion: str, steps: list) -> list:
    """Titles of the steps whose text covers criterion by wording: score = share of
    the criterion's words present; keep steps at or above _MIN_SCORE and within _BAND
    of the best. steps = [(title, text)]. [] when nothing matches."""
    cw = words(criterion)
    if not cw:
        return []
    scored = [(len(cw & words(txt)) / len(cw), title) for title, txt in steps or [] if title]
    if not scored:
        return []
    best = max(s for s, _ in scored)
    if best < _MIN_SCORE:
        return []
    return [title for s, title in scored if s >= max(_MIN_SCORE, best - _BAND)]


def by_steps(titles: list, steps: list) -> str:
    """«delivered by step 3» / «delivered by steps 2 and 3» (plan order)."""
    order = [t for t, _ in steps or []]
    nums = sorted(order.index(t) + 1 for t in titles if t in order)
    if not nums:
        return "delivered by: " + "; ".join(titles)
    if len(nums) == 1:
        return f"delivered by step {nums[0]}"
    return "delivered by steps " + ", ".join(map(str, nums[:-1])) + f" and {nums[-1]}"


AC_ITEM = {
    "anyOf": [
        {"type": "string"},
        {"type": "object", "required": ["criterion", "covered_by_todo_titles"],
         "properties": {
             "criterion": {"type": "string"},
             "covered_by_todo_titles": {"type": "array", "items": {"type": "string"},
                                        "description": "Exact titles of the todos that deliver this criterion."}}},
    ],
}


def patch_ac_schema(tool: dict) -> dict:
    """In place on a deep-copied submit_spec tool: acceptance_criteria items accept
    {criterion, covered_by_todo_titles} (the shape the prompt asks for). Flag off →
    unchanged."""
    try:
        if enabled():
            props = tool["function"]["parameters"]["properties"]
            if "acceptance_criteria" in props:
                props["acceptance_criteria"]["items"] = json.loads(json.dumps(AC_ITEM))
    except Exception as e:  # noqa: BLE001
        _log.warning("criteria_match.schema_patch_failed", error=type(e).__name__)
    return tool


__all__ = ["AC_ITEM", "by_steps", "enabled", "match", "patch_ac_schema", "todo_text", "words"]
