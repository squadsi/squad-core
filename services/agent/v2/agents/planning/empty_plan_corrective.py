"""v2/agents/planning/empty_plan_corrective.py — break the empty-plan re-plan loop.

Root cause (dossier spec_e2824ed654ae4293, `planner_emitted_empty_plan`): on a
FEATURE spec the planner never receives discovery's concrete integration point.
The existing "anchor here" grounding block only reads `discovery_root_cause`,
which is written ONLY on the bug-diagnosis path (scope=="bug"). So a feature
planner re-investigates read-only, finds nothing actionable, and emits an EMPTY
`machine_plan` — a hard error that re-plans with the SAME grounding, producing the
SAME empty plan every time (no forcing function).

This supplies ONE net-zero-in-frozen-files helper, attached at the existing
`_planner_extra_parts` seam (mirrors `planner_preread`): when the PRIOR plan error
was an empty plan, inject discovery's concrete evidence files — SCOPED to this
milestone's project (fable fix: a sibling-repo path would be reclassified to a
CREATE and duplicate a foreign file) — as anchor targets, with a hard directive to
plan a real edit there OR declare NO_CHANGES_NEEDED. Its incremental value over the
already-merged corrective-feedback block is precisely the evidence-file anchors.

DEPENDS ON PR #389: with `retry_reuse_plan` ON (default), a failed empty plan is
REUSED on retry (its 2KB placeholder passes is_valid_stored_plan), so `_plan_milestone`
never re-runs and this corrective never fires. #389's plan_reuse_guard rejects that
reuse → the re-plan runs → this block grounds it. Ship the two together (#389 first).

Pure + truly no-raise; any shape issue → "" (planning unchanged). Unit-tested — no
DB, no LLM.
"""
from __future__ import annotations

from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.planning.empty_plan_corrective")

_MAX_EVIDENCE_FILES = 12
# status precedence for anchoring: work-needed components first
_STATUS_RANK = {"missing": 0, "absent": 0, "partial": 1, "incomplete": 1}


def is_empty_plan_error(plan_error: str) -> bool:
    """True if a prior plan error is the empty-plan class (the loop trigger).
    Deliberately narrow — must not hijack other failure classes."""
    e = (plan_error or "").lower()
    if not e:
        return False
    return ("planner_emitted_empty_plan" in e
            or "empty machine_plan" in e
            or "machine_plan has no files" in e)


def _work_needed(comps: list[dict]) -> list[dict]:
    """Components that still need work (missing/partial) — rank <= 1."""
    return [c for c in comps
            if _STATUS_RANK.get(str(c.get("status") or "").lower(), 2) <= 1]


def _components_for_project(inventory: Any, project_id: str) -> list[dict]:
    """Components to anchor the re-plan on. Scoped to this milestone's project
    (fable fix: never anchor on a sibling repo's files) ONLY when that project
    actually owns work-needed components. Work-needed (missing/partial) sort first.

    Cross-project fallback (2026-09-27, spec_ff0173a0be8a4afe): a milestone can be
    scoped to project A while the ONLY actionable piece is a `partial` component in
    project B — e.g. the "alert academy owner on payment/renewal failure" milestone
    was scoped to the SSO project, but the notification code lives in the backend
    project. Scoping to A then hides the sole anchor, the planner finds nothing to
    edit, and emits an empty plan every retry. So when the milestone's own project
    has NO work-needed component but the wider inventory does, keep the full
    inventory so the real (sibling) integration point surfaces. The corrective
    prompt still says "plan the edit in the RIGHT one, confirm via read_file, never
    fabricate paths" — a read-only cross-project anchor cannot create a foreign file."""
    if not isinstance(inventory, list):
        return []
    comps = [c for c in inventory if isinstance(c, dict)]
    if project_id:
        matched = [c for c in comps if str(c.get("project_id") or "") == project_id]
        if _work_needed(matched):
            comps = matched                 # this project owns the work → scope tight
        elif _work_needed(comps):
            pass                            # work is cross-project → keep full so it surfaces
        else:
            comps = matched or comps        # nothing actionable anywhere → prior behavior
    return sorted(comps, key=lambda c: _STATUS_RANK.get(
        str(c.get("status") or "").lower(), 2))


def _evidence_of(comp: dict) -> list[str]:
    ev = comp.get("evidence")
    if not isinstance(ev, list):  # guard: a stale inventory may hold a non-list
        return []
    return [str(f).strip() for f in ev if str(f).strip()]


def _evidence_files(comps: list[dict]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for comp in comps:
        for fs in _evidence_of(comp):
            if fs not in seen:
                seen.add(fs)
                out.append(fs)
                if len(out) >= _MAX_EVIDENCE_FILES:
                    return out
    return out


def _component_lines(comps: list[dict], limit: int = 8) -> list[str]:
    lines: list[str] = []
    for comp in comps:
        name = str(comp.get("component") or "").strip()
        if not name:
            continue
        status = str(comp.get("status") or "").strip()
        ev = _evidence_of(comp)
        tail = f" — files: {', '.join(ev[:4])}" if ev else ""
        lines.append(f"- `{name}`{f' ({status})' if status else ''}{tail}")
        if len(lines) >= limit:
            break
    return lines


def build_corrective_block(session_data: Optional[dict], existing_plan_error: str,
                           *, project_id: str = "") -> str:
    """The corrective grounding block, or '' when it shouldn't fire.

    Fires ONLY when the prior plan error was an empty plan AND discovery left
    concrete evidence files for THIS milestone's project — so the re-plan gets the
    exact integration points (not a generic 'read the files' nudge) and is told to
    plan a real edit OR declare NO_CHANGES_NEEDED, never emit empty again. Truly
    no-raise: any bad shape → ''."""
    try:
        if not is_empty_plan_error(existing_plan_error):
            return ""
        if not isinstance(session_data, dict):
            return ""
        comps = _components_for_project(
            session_data.get("discovery_component_inventory"), project_id)
        files = _evidence_files(comps)
        # The block's value IS the evidence-file anchors — the generic "you emitted
        # empty → concrete or NO_CHANGES_NEEDED" directive already exists upstream.
        # No concrete files → don't fire (also makes bad/empty shapes a no-op).
        if not files:
            return ""
        comp_lines = _component_lines(comps)
        lines = [
            "## Empty-plan corrective (GROUNDED — anchor here)",
            "Your PREVIOUS plan for this todo was EMPTY (no files_to_modify and no "
            "NO_CHANGES_NEEDED marker). That is a hard error that wasted the planning "
            "budget. Do NOT repeat it.",
            "",
            "Discovery ALREADY localized the integration points — you do NOT need to "
            "re-investigate from scratch. Components + the exact files discovery read "
            "to confirm them (this project only):",
        ]
        lines.extend(comp_lines)
        if files:
            lines.append("")
            lines.append("Anchor files (read_file to confirm current contents, then "
                         "plan the edit in the RIGHT one — never fabricate paths):")
            lines.extend(f"- `{f}`" for f in files)
        lines.extend([
            "",
            "You MUST now do ONE of:",
            "1. Call `submit_plan` with a CONCRETE `files_to_modify[]` anchored on the "
            "real file(s) above (confirm via read_file), or",
            "2. Call `submit_plan` with `NO_CHANGES_NEEDED: <specific reason>` as the "
            "first line of customer_summary IF no code edit is genuinely required.",
            "An empty files_to_modify without the marker is NOT acceptable again.",
        ])
        return "\n".join(lines)
    except Exception as e:  # noqa: BLE001 — a loop-breaker must NEVER crash planning
        _log.debug("empty_plan_corrective skipped: %s", type(e).__name__)
        return ""


__all__ = ["is_empty_plan_error", "build_corrective_block"]
