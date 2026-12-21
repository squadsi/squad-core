"""v2/agents/planning/reuse_existing.py — stop the planner rebuilding what
ALREADY exists (duplicate-work root, spec_e7e2c5).

Root (verified on spec_e7e2c5, Example trainee-certificate feature): discovery
CORRECTLY marked "Trainee self-service certificate download backend endpoint"
`complete` and named the existing route (`.../certificate/my-download/`,
`download_my_company_course_certificate`, IsAuthenticated, caller's own id). But
the planner/executor NEVER receive discovery's `complete` status —
`discovery_component_inventory` is consumed by discovery + spec_generator only,
not `unified.py`. So the planner, blind to "this already exists", planned a
parallel endpoint and the executor shipped a functional DUPLICATE
(`download_trainee_company_course_certificate`). The founder: "المتدرب اصلا عنده
كل شيء … رجع بنى شي ما بدناه" (the trainee already had it; it rebuilt what we
didn't ask for). spec_generator's own rule already forbids this ("NEVER duplicate
an existing endpoint — complete it in place") but its `coverage[]` came back empty
and nothing downstream carried the signal.

This is the missing propagation: hand the PLANNER the components discovery found
to ALREADY EXIST (complete / partial / broken) + their evidence files, with a hard
"reuse the existing one, NEVER build a duplicate" directive. Attached at the same
`_planner_extra_parts` seam as `planner_preread` / `empty_plan_corrective`.
`complete` → reuse as-is (don't rebuild); `partial`/`broken` → complete/fix the
EXISTING code in place (never a parallel copy). `missing` is intentionally NOT
listed — that is a genuine build target (see the BLOCKED/ASK_USER build guards).

Pure + truly no-raise: any shape issue → "" (planning unchanged). Unit-tested —
no DB, no LLM.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.planning.reuse_existing")

# Discovery evidence paths carry a `proj_<hex>/` id prefix; displaying it raw
# invited the planner to copy `proj_<id>/…` into files_to_modify (the exact
# shape that silently broke planner_preread, #492). Strip it for display.
_PROJ_PREFIX = re.compile(r"^proj_[0-9a-f]+/")

# Statuses that mean the component ALREADY EXISTS in the code → never duplicate.
# `missing`/`absent` are the genuine build targets and are deliberately excluded.
_EXISTS_STATUSES = frozenset({"complete", "partial", "broken", "incomplete"})
_MAX_COMPONENTS = 12
_MAX_FILES_PER = 4


def _existing_components(inventory: Any, project_id: str) -> list[dict]:
    """Components discovery found to already EXIST (complete/partial/broken),
    scoped to this milestone's project. Falls back to ALL only when none match
    (single-project specs leave project_id unset on the milestone). `complete`
    first (strongest 'do not rebuild' signal). Pure."""
    if not isinstance(inventory, list):
        return []
    comps = [
        c for c in inventory
        if isinstance(c, dict)
        and str(c.get("status") or "").lower() in _EXISTS_STATUSES
    ]
    if project_id:
        matched = [c for c in comps if str(c.get("project_id") or "") == project_id]
        any_scoped = any(str(c.get("project_id") or "") for c in comps)
        # Only fall back to ALL when the inventory is UNSCOPED (single-project spec —
        # rows have no project_id). If rows ARE scoped but none match this project,
        # use `matched` (possibly empty) — NEVER dump a sibling project's components
        # into THIS milestone (fable: that made the planner NO_CHANGES a genuinely-
        # missing frontend milestone because the backend showed complete "elsewhere").
        comps = matched if (matched or any_scoped) else comps
    _rank = {"complete": 0, "partial": 1, "incomplete": 1, "broken": 2}
    return sorted(comps, key=lambda c: _rank.get(str(c.get("status") or "").lower(), 3))


def _evidence_of(comp: dict) -> list[str]:
    ev = comp.get("evidence")
    if not isinstance(ev, list):
        return []
    out: list[str] = []
    for f in ev:
        # evidence rows may be plain path strings or {"file": ...} dicts
        s = (f.get("file") if isinstance(f, dict) else f)
        s = str(s or "").strip()
        if s:
            out.append(_PROJ_PREFIX.sub("", s))  # drop the proj_<id>/ locator prefix
    return out


def build_reuse_existing_block(session_data: Optional[dict], *, project_id: str = "") -> str:
    """A '## ALREADY BUILT — reuse, do NOT rebuild' block listing the components
    discovery confirmed already exist (+ their evidence files), or '' when there
    are none. Truly no-raise: any bad shape → '' (planning unchanged)."""
    try:
        if not isinstance(session_data, dict):
            return ""
        comps = _existing_components(
            session_data.get("discovery_component_inventory"), project_id)
        if not comps:
            return ""
        lines = [
            "## ALREADY BUILT — reuse, do NOT rebuild",
            "Discovery confirmed these pieces of the request ALREADY EXIST in the "
            "codebase. Do NOT create a new endpoint / route / page / service / DTO / "
            "table / component for any of them — call, import, or route to the "
            "EXISTING one. Shipping a parallel duplicate (a second endpoint that does "
            "the same thing) is a DEFECT, even if the copy is internally correct.",
            "",
        ]
        shown = 0
        for comp in comps:
            name = str(comp.get("component") or "").strip()
            if not name:
                continue
            status = str(comp.get("status") or "").lower()
            files = _evidence_of(comp)
            tail = f" — exists in: {', '.join(files[:_MAX_FILES_PER])}" if files else ""
            if status == "complete":
                verb = "REUSE as-is (already works — do not rebuild or edit unless the task needs a change)"
            else:  # partial / broken / incomplete
                verb = "COMPLETE/FIX the EXISTING code in place (never a parallel copy)"
            lines.append(f"- `{name}` [{status or '?'}] → {verb}{tail}")
            shown += 1
            if shown >= _MAX_COMPONENTS:
                break
        if shown == 0:
            return ""
        lines.extend([
            "",
            "REUSE means: call/import/route to these — this does NOT mean THIS todo "
            "has nothing to do. Only if EVERY part of THIS todo's task is already "
            "satisfied by the above, emit `NO_CHANGES_NEEDED: <which existing piece "
            "satisfies it>`. Build (create-new) whatever discovery marked `missing`.",
        ])
        return "\n".join(lines)
    except Exception as e:  # noqa: BLE001 — never crash planning
        _log.debug("reuse_existing skipped: %s", type(e).__name__)
        return ""


__all__ = ["build_reuse_existing_block"]
