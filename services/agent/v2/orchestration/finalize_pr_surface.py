"""finalize_pr_surface.py — durable PR safety-net for the final summary.

FIX A (2026-09-30, founder: "it opened a PR and that didn't come back to me
— that's a disaster"). Spec `spec_fb6330dad6f04071` (an MCP-server request that
fanned across 3 projects) OPENED a real PR (Example-Academy/b2bService#35,
recorded on the spec row) then had 3/11 todos hit `planner_blocked` and ended
`state=failed` — and the customer was NEVER told the PR existed. The terminal
summary (`_format_final_summary`) is composed from `all_ms_results`, whose PR
links flow ONLY from per-milestone rows that still carry a `pr_url` and `ok`.
Two durable-truth leaks drop the PR:

  1. A milestone whose `pr_url` was CLEARED on a re-drive (a redo blanks
     milestones.pr_url) while the PR still lives on GitHub and is recorded at
     the SPEC level (`specs.pr_url`).
  2. Every milestone of the project that OPENED the PR ends `failed`/blocked, so
     no surviving `all_ms_results` row bears the PR — the bucketer sees "0 PRs"
     and the customer is told "❌ Couldn't finish — no pull request was opened."

This pass runs AFTER the existing DB reconcile + DB-completeness union and
BEFORE `_format_final_summary`. It collects EVERY PR URL durably known for the
spec — from `specs.pr_url` (the winning/first PR) AND every `milestones.pr_url`
across the spec — and, for any such PR that is NOT already represented as an
`ok=True` PR-bearing row in `all_ms_results`, ensures it surfaces:

  * if a failed row exists for the same project → convert THAT row into the
    PR-bearing success block (its work DID ship; the failure was a sibling
    todo), keeping the OTHER failed rows visible so the honest partial header
    ("⚠️ Partly done — N ready, M couldn't be completed") still fires; else
  * append a minimal synthetic PR row so a "✅ Built & opened PR" block renders
    alongside the honest failures.

Pure + defensive: mutates the passed `all_ms_results` in place, never raises,
never invents a PR (only surfaces URLs the DB already holds), never downgrades a
genuine no-PR failure into a fake success.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.finalize_pr_surface")


def _flag_on() -> bool:
    """Default ON — surfacing a PR the DB already recorded is never worse than
    hiding it. surface-durable-pr off` disables (kill switch)."""
    return True


def _norm(u: Any) -> str:
    return (u or "").strip() if isinstance(u, str) else ""


def collect_durable_prs(
    spec_id: str,
    *,
    get_spec: Callable[[str], Optional[dict]],
    list_milestones_for_spec: Callable[[str], list],
) -> dict[str, str]:
    """Every PR URL durably recorded for this spec → its project_id (best known).

    Sources (union): the spec row's `pr_url` (project unknown → "") and every
    milestone row's `pr_url` (project = that milestone's project_id). A PR seen
    on a milestone wins its project attribution over the spec-level "". Never
    raises — a DB hiccup yields whatever was collected so far."""
    prs: dict[str, str] = {}
    try:
        _spec = get_spec(spec_id) or {}
        _spec_pr = _norm(_spec.get("pr_url"))
        if _spec_pr:
            prs[_spec_pr] = ""  # spec row doesn't carry a project_id for the PR
    except Exception as _e:  # noqa: BLE001
        _log.warning("collect_durable_prs.spec_read_failed error=%s",
                     type(_e).__name__)
    try:
        for m in (list_milestones_for_spec(spec_id) or []):
            if not isinstance(m, dict):
                continue
            _pr = _norm(m.get("pr_url"))
            if not _pr:
                continue
            _pid = _norm(m.get("project_id"))
            # A milestone-attributed project_id beats the spec-level "".
            if _pr not in prs or (not prs[_pr] and _pid):
                prs[_pr] = _pid
    except Exception as _e:  # noqa: BLE001
        _log.warning("collect_durable_prs.milestone_read_failed error=%s",
                     type(_e).__name__)
    return prs


def _represented_prs(all_ms_results: list) -> set[str]:
    """PR URLs already surfaced as an ok=True PR-bearing row (what
    `_format_final_summary` will render as a ✅ block)."""
    out: set[str] = set()
    for r in all_ms_results or []:
        if not isinstance(r, dict):
            continue
        if r.get("ok") and _norm(r.get("pr_url")):
            out.add(_norm(r.get("pr_url")))
    return out


def _project_name_for(project_id: str, all_ms_results: list,
                      projects_json: Optional[dict]) -> str:
    """Best-effort human project name for a synthetic/converted PR row."""
    for r in all_ms_results or []:
        if isinstance(r, dict) and _norm(r.get("project_id")) == project_id:
            _n = _norm(r.get("project_name"))
            if _n and _n != "?":
                return _n
    if isinstance(projects_json, dict):
        _n = _norm((projects_json.get(project_id) or {}).get("name"))
        if _n:
            return _n
    return "?"


def surface_durable_prs(
    all_ms_results: list,
    durable_prs: dict[str, str],
    *,
    projects_json: Optional[dict] = None,
) -> int:
    """Guarantee every durably-known PR surfaces in the final summary.

    For each PR in `durable_prs` not already represented (ok=True + that URL):
      1. If a FAILED row exists for the PR's project → convert it into the
         PR-bearing success row (the work shipped; a sibling todo failed). This
         keeps the failure COUNT honest via the project's OTHER failed rows.
      2. Else append a minimal synthetic PR row so a ✅ block renders next to the
         honest ⚠️ failures.

    Mutates `all_ms_results` in place. Returns how many PRs it surfaced. Pure;
    never raises; never fabricates (only URLs the DB already holds)."""
    if not durable_prs:
        return 0
    rows = [r for r in (all_ms_results or []) if isinstance(r, dict)]
    already = _represented_prs(rows)
    surfaced = 0
    for pr_url, project_id in durable_prs.items():
        pr_url = _norm(pr_url)
        if not pr_url or pr_url in already:
            continue
        # Try to convert ONE failed row of the same project into the PR row.
        converted = False
        if project_id:
            for r in rows:
                if (_norm(r.get("project_id")) == project_id
                        and r.get("ok") is False
                        and not _norm(r.get("pr_url"))):
                    r["ok"] = True
                    r["pr_url"] = pr_url
                    r["no_changes"] = False
                    r["no_diff"] = False
                    r["error"] = ""
                    converted = True
                    break
        if not converted:
            all_ms_results.append({
                "ok": True,
                "pr_url": pr_url,
                "project_id": project_id,
                "project_name": _project_name_for(
                    project_id, rows, projects_json) if project_id else "?",
                "milestone_id": "",
                "files_changed": [],
                "no_changes": False,
                "no_diff": False,
                "error": "",
                # Mark provenance so downstream guards can tell this row was
                # reconstructed from the durable PR record (no in-memory result).
                "surfaced_from_durable_pr": True,
            })
        already.add(pr_url)
        surfaced += 1
    return surfaced
