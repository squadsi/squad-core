"""Z1 — binding acceptance-coverage honesty at finalize (2026-07-21).

The measurement substrate (2026-07-16) persists the PLAN-time gap list on
`analysis.acceptance_coverage_gaps`, and the structured criterion→todo map
now lands on `analysis.acceptance_coverage` (same PR as this module). But
finalize never read any of it — a spec could promise numbered acceptance
criteria and ship a PR silently missing some (verified miss: the dropped
"attendance" criterion on spec_cd3272bbcd0c465b).

This module closes the loop at FINALIZE:
  1. `build_report(spec_id)` — per-criterion delivery verdict from what
     actually EXECUTED (todo states), not what was planned.
  2. `persist_report(...)` — report saved on `analysis.acceptance_coverage_report`
     so every verdict is queryable after the fact.
  3. `render_customer_lines(...)` / `render_pr_section(...)` — honest
     ✅/⚠️-with-reason lines for the customer summary and the PR body.

Flag-gated `coverage_honesty`, default OFF — the flag is the rollout gate:
flip after the report quality is reviewed on real specs (false-positive
check: an "uncovered" criterion may be satisfied by pre-existing code).
Read-side only: never blocks the pipeline, never raises out of any entry
point, adds zero LLM calls.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.coverage_honesty")

# Verdicts, in customer-facing severity order.
DELIVERED = "delivered"        # every covering todo completed
PARTIAL = "partial"            # some covering todos completed, some didn't
DROPPED = "dropped"            # covering todos exist but none completed
NOT_PLANNED = "not_planned"    # plan-time gap: no todo ever covered it
UNVERIFIED = "unverified"      # no criterion→todo map available (old spec)

_TODO_DONE = "completed"
_MAX_CRITERION_CHARS = 160


def enabled(tenant_id: str = "") -> bool:
    """Live flag; default OFF (rollout gate + kill switch). Never raises."""
    try:
        from flags import is_on
        return is_on("coverage_honesty", tenant_id=tenant_id or None, default=True)
    except Exception as e:
        _log.warning("coverage_honesty_flag_read_failed", error=str(e))
        return False


def classify(
    criteria: list,
    structured: list,
    gaps: list,
    todo_states: dict,
    steps: Optional[list] = None,
) -> list[dict]:
    """Pure per-criterion verdicts — no I/O, fully unit-testable.

    `criteria`: plain criterion strings (the legacy contract).
    `structured`: [{criterion, covered_by_todo_titles[]}] from spec-gen
      traceability (may be empty for pre-Z1 specs).
    `gaps`: plan-time uncovered criteria (`acceptance_coverage_gaps`).
    `todo_states`: {todo title lowercased: state} from the executed DAG.
    `steps`: [(todo title, todo text)] — coverage-map-repair matches a criterion
      with no mapped todo by wording (v2/orchestration/criteria_match.py).
    """
    from v2.orchestration import criteria_match as _cm  # noqa: PLC0415
    _repair = bool(steps) and _cm.enabled()
    _any_mapped = any(isinstance(e, dict) and e.get("covered_by_todo_titles") for e in (structured or []))
    by_criterion: dict[str, list[str]] = {}
    for entry in structured or []:
        if isinstance(entry, dict) and (entry.get("criterion") or "").strip():
            by_criterion[entry["criterion"].strip()] = [
                c.strip() for c in (entry.get("covered_by_todo_titles") or [])
                if isinstance(c, str) and c.strip()
            ]
    gap_set = {g.strip() for g in (gaps or []) if isinstance(g, str)}

    report: list[dict] = []
    for idx, crit in enumerate(criteria or [], start=1):
        if not isinstance(crit, str) or not crit.strip():
            continue
        crit = crit.strip()
        covers = by_criterion.get(crit)
        via = ""
        if not covers and _repair and (_m := _cm.match(crit, steps)):
            covers, via = _m, "wording"
        # Precedence: a criterion that HAS covering todos is classified by their
        # OUTCOME, never `not_planned` — the plan-time `gap_set` is a stale
        # SNAPSHOT that can list a criterion the plan later mapped a todo to (the
        # todo may even have completed). Consult `covers` FIRST; only fall back
        # to `gap_set` when there is no real todo mapping (`None`/`[]`). Without
        # this, a delivered criterion read `not_planned` and the honest-completion
        # gate wrongly failed a delivered spec (the disqualifying false positive).
        if covers:  # non-empty list of mapped todos → classify by their state.
            states = [todo_states.get(t.lower(), "") for t in covers]
            done = sum(1 for s in states if s == _TODO_DONE)
            if done == len(states):
                verdict, detail = DELIVERED, (_cm.by_steps(covers, steps) if via else "")
            elif done == 0:
                _bad = ", ".join(s for s in states if s and s != _TODO_DONE) or "not completed"
                verdict, detail = DROPPED, f"its work item(s) ended {_bad}"
            else:
                verdict, detail = PARTIAL, f"only {done} of {len(states)} work items completed"
        elif _repair and not _any_mapped:
            # The spec gave NO criterion→todo mapping at all (schema/model drift), and no
            # executed step matches by wording: unknown, never a blanket "not planned".
            verdict, detail = UNVERIFIED, "couldn't be matched to a step automatically"
        elif crit in gap_set or covers == []:
            # No covering todo (plan-time gap, or an explicitly-empty mapping).
            verdict, detail = NOT_PLANNED, "no work item was planned for this"
        else:
            # covers is None → pre-Z1 spec (no structured map persisted) — never
            # claim ✅ on data we don't have.
            verdict, detail = UNVERIFIED, "couldn't be verified automatically"
        report.append({
            "idx": idx,
            "criterion": _visible(crit)[:_MAX_CRITERION_CHARS],
            "verdict": verdict,
            "detail": detail,
            "todos": covers or [],
            **({"via": via} if via else {}),
        })
    return report


def _visible(crit: str) -> str:
    """The criterion as the reader sees it: never Squad's internal prompt directives (pytest #14853 run 3)."""
    try:
        from v2.owner_words import strip_internal  # noqa: PLC0415
        return strip_internal(crit) or crit
    except Exception as e:  # noqa: BLE001
        _log.debug("coverage_honesty.visible_failed", error=type(e).__name__)
        return crit


_TODO_TERMINAL = {"completed", "failed", "cancelled", "skipped"}


def _effective_todo_state(todo: dict) -> str:
    """The todo's state as finalize should judge it. The v2 planner leaves todo
    rows `pending`/`executing` and todo_state_reconcile only persists their
    milestone-derived terminal state at the END of finalize — after the
    acceptance score and honest_completion read this report. Reading the raw
    rows there marked every criterion `dropped` on fully shipped specs (prod
    2026-10-19/20: 5 of 6 scored specs sent "0/N criteria met" and were
    downgraded to partial_success). Non-terminal rows are therefore judged by
    the same read-only milestone rollup the reconciler later persists."""
    state = (todo.get("state") or "").strip().lower()
    if state in _TODO_TERMINAL or not todo.get("id"):
        return state
    try:
        from v2.agents.todo_state_reconcile import derived_terminal_state
        return derived_terminal_state(todo) or state
    except Exception as e:  # noqa: BLE001 — fall back to the raw row
        _log.warning("coverage_honesty_todo_rollup_failed", error=str(e)[:200])
        return state


def build_report(spec_id: str) -> list[dict]:
    """Load spec + executed todos and classify every acceptance criterion.
    Returns [] when there is nothing to report. Never raises."""
    try:
        from v2 import spec as _spec
        sp = _spec.get_spec(spec_id)
        if not sp:
            return []
        criteria = sp.get("acceptance_criteria") or []
        analysis = sp.get("analysis") or {}
        todo_states, steps = {}, []
        from v2.orchestration.criteria_match import todo_text  # noqa: PLC0415
        for t in _spec.list_todos_for_spec(spec_id) or []:
            title = ((t.get("data") or {}).get("title") or "").strip().lower()
            if title:
                todo_states[title] = _effective_todo_state(t)
                steps.append((((t.get("data") or {}).get("title") or "").strip(), todo_text(t)))
        return classify(
            criteria,
            analysis.get("acceptance_coverage") or [],
            analysis.get("acceptance_coverage_gaps") or [],
            todo_states,
            steps,
        )
    except Exception as e:  # read-side helper — never break finalize
        _log.warning("coverage_honesty_build_failed", spec_id=spec_id[:12], error=str(e))
        return []


def persist_report(spec_id: str, report: list[dict]) -> None:
    """Merge the verdicts onto `analysis.acceptance_coverage_report` so the
    honesty output is queryable (admin views, FP measurement). Never raises."""
    try:
        from v2 import spec as _spec
        _spec.update_spec(spec_id, analysis={
            "acceptance_coverage_report": {
                "items": report,
                "at": datetime.now(timezone.utc).isoformat(),
            },
        })
    except Exception as e:
        _log.warning("coverage_honesty_persist_failed", spec_id=spec_id[:12], error=str(e))


def append_customer_block(msg: str, session: dict, spec: dict) -> str:
    """Flag-gated finalize hook: append the promise-check block to the
    customer done-message and persist the report. Never raises; returns
    `msg` unchanged when the flag is off / no criteria / any failure."""
    try:
        if not enabled(((session or {}).get("tenant_id") or "").strip()):
            return msg
        spec_id = ((spec or {}).get("id") or "").strip()
        report = build_report(spec_id) if spec_id else []
        if not report:
            return msg
        persist_report(spec_id, report)
        lines = render_customer_lines(report)
        return f"{msg}\n\n{lines}" if lines else msg
    except Exception as e:
        _log.warning("coverage_honesty_summary_skipped", error=str(e))
        return msg


def append_pr_section(change_summary: str, session: dict) -> str:
    """Flag-gated finalize hook: append the checkbox section to the PR
    body's change summary. The spec resolves via the session (same idiom
    as PR provenance). Never raises; input unchanged on any failure."""
    try:
        if not enabled(((session or {}).get("tenant_id") or "").strip()):
            return change_summary
        from v2.spec import list_specs_for_session
        sid = ((session or {}).get("id") or "").strip()
        for sp in (list_specs_for_session(sid) if sid else []) or []:
            report = build_report(sp.get("id") or "")
            if report:
                section = render_pr_section(report)
                if section:
                    return (
                        f"{change_summary}\n\n{section}"
                        if change_summary else section
                    )
            break
        return change_summary
    except Exception as e:
        _log.warning("coverage_honesty_pr_section_skipped", error=str(e))
        return change_summary


def render_customer_lines(report: list[dict]) -> str:
    """Chat-facing per-criterion honesty block. Empty string when there is
    nothing worth saying (no criteria). Plain language, no internal jargon,
    sized for a phone screen."""
    if not report:
        return ""
    lines = ["*Promise check — what you asked for vs what shipped:*"]
    for item in report:
        n, crit, verdict = item["idx"], item["criterion"], item["verdict"]
        if verdict == DELIVERED:
            lines.append(f"{n}. ✅ {crit}")
        elif verdict == UNVERIFIED:
            lines.append(f"{n}. ⚠️ {crit} — {item['detail']}")
        else:
            reason = item["detail"] or "not delivered"
            lines.append(f"{n}. ⚠️ {crit} — {reason}")
    if any(i["verdict"] != DELIVERED for i in report):
        lines.append("_Anything marked ⚠️: reply and it gets picked up._")
    return "\n".join(lines)


def render_pr_section(report: list[dict]) -> str:
    """Developer-facing PR-body section: checkbox per criterion with the
    honest reason on every unchecked one. Empty string when no criteria."""
    if not report:
        return ""
    lines = ["## Acceptance criteria — delivery status", ""]
    for item in report:
        crit, verdict = item["criterion"], item["verdict"]
        if verdict == DELIVERED:
            lines.append(f"- [x] {crit} — _{item['detail']}_" if item.get("detail") else f"- [x] {crit}")
        else:
            reason = item["detail"] or verdict
            lines.append(f"- [ ] {crit} — _{reason}_")
    return "\n".join(lines)
