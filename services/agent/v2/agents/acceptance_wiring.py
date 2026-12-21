"""Wiring helper: resolve a todo's DESIGN acceptance criteria for the shadow
acceptance gate + the red→green probe.

The grader `feature_acceptance.criteria_for_todo` needs the STRUCTURED criteria
(dicts `{criterion, covered_by_todo_titles}`) matched against the todo's TITLE.
Two prod facts made the naive call a NO-OP (0/N todos ever carried a
`data.acceptance_verdict`):

  * the structured dicts live on `spec.analysis.acceptance_coverage` — the
    orchestrator splits them off `acceptance_criteria_structured`
    (spec_orchestrator: analysis_blob["acceptance_coverage"]). What survives on
    `spec.acceptance_criteria` is the FLATTENED plain-string list, so feeding it
    to `criteria_for_todo` (which skips every non-dict) always returns [] → the
    verdict was never computed or persisted.
  * the `todos` table has NO `title` column (v2.spec.create_todo). The real
    title is `todo.data.title` (spec_generator writes it; the coverage validator
    matches `covered_by_todo_titles` against `data.title`). `todo.get("title")`
    is therefore always None and the old fallback landed on `description`, which
    does not match a title.

This helper sources the structured criteria + the correct title so the shadow
verdict is actually computed. Pure; never raises on normal dict inputs.
"""
from __future__ import annotations


def _unwrap(decoded, row: dict):
    """A coverage row whose criterion text is itself an encoded {criterion, covered…} object."""
    if isinstance(decoded, dict):
        return {**row, "criterion": decoded.get("criterion"),
                "covered_by_todo_titles": row.get("covered_by_todo_titles")
                or decoded.get("covered_by_todo_titles") or []}
    return row


def acceptance_criteria_for_todo(spec, todo) -> list[str]:
    """Structured DESIGN criteria bound to `todo`, matched by its `data.title`.

    Returns [] when the spec carries no structured criteria or the todo has no
    bound title — both are legitimate short-circuits, not errors. Matching keys
    ONLY on `data.title` (never the description): a criterion is bound to a todo
    by that exact title in `covered_by_todo_titles`, and containment-matching a
    long description against another todo's short title would bleed criteria
    across todos and poison the (flip-decision) shadow dataset.
    """
    from v2.feature_acceptance import criteria_for_todo  # noqa: PLC0415

    spec = spec if isinstance(spec, dict) else {}
    todo = todo if isinstance(todo, dict) else {}

    analysis = spec.get("analysis") or {}
    from v2.agents.ac_decode import decode  # noqa: PLC0415 — stored double-encoded rows
    structured = [_unwrap(decode(c.get("criterion")), c) if isinstance(c, dict) else decode(c)
                  for c in (analysis.get("acceptance_coverage") or [])]
    if not structured:
        # Defensive: a code path may still carry the structured dicts directly
        # on `acceptance_criteria`. Plain strings filter out to [] (a no-op).
        structured = [c for c in (spec.get("acceptance_criteria") or [])
                      if isinstance(c, dict)]

    data = todo.get("data") or {}
    title = (data.get("title") or todo.get("title") or "").strip()
    if not title:
        return []
    return criteria_for_todo(structured, title)
