"""v2/agents/shipped_milestone_reconcile.py — flip an individually-shipped
milestone to its terminal ``complete`` status even when a SIBLING milestone in
the same todo failed.

The per-todo completion handler (``spec_pipeline_v2._after_todo_pipeline_result_v2``)
flips a milestone row to ``status='complete'`` in two places — the success block
(``if todo_result.ok:`` … ``if not ms.ok: continue``) and the per-todo push
block — and BOTH are gated on the AGGREGATE ``todo_result.ok``. There is already
a terminal-INDEPENDENT carve-out for ``no_diff`` milestones (the 2026-06-26
zombie fix) precisely because "when a SIBLING milestone in the same todo fails,
``todo_result.ok`` is False → the success block is skipped → an ok milestone
strands in 'executing' until the heartbeat sweep kills it."

That carve-out only rescues ``no_diff`` milestones. A milestone the executor
verified OK (``ms.ok=True``) that shipped a REAL commit/PR, but whose sibling in
the same todo failed, is rescued by NEITHER completion block → it strands at
``executing`` and the >24h zombie sweep reaps it ``failed``, erasing the fact
that it shipped (prod spec_fb293485784141dc: v1API milestone opened a real PR +
commit yet its row stayed ``executing``). This also violates the precondition
``todo_state_reconcile`` relies on ("at finalize, all milestones are already
terminal") — so the stranded milestone corrupts the finalize rollup too.

This reconciler flips ONLY milestones that carry the executor's own per-milestone
success signal (``ms.ok=True``) AND a real ``commit_sha``/``pr_url`` — a STRICTER
bar than the success block it mirrors (that block flips ok milestones even with
empty artifacts, L4405 "or empty if the gate hasn't opened the PR yet"). It never
fabricates success: an ``ok`` milestone that shipped nothing is left untouched
(that is empty-completion territory, owned by finalize/human), and a milestone
the executor marked NOT ok is left untouched. ``update_milestone_status`` already
refuses to move a ``cancelled`` row to ``complete``, so cancelled milestones are
safe. Idempotent. Not internally guarded — the caller wraps it in its existing
best-effort ``try`` (spec_pipeline_v2 completion handler).
"""
from __future__ import annotations


def plan_shipped_completions(milestones: list[dict] | None) -> list[dict]:
    """PURE. Given a todo_result's ``milestones``, return the subset that must be
    flipped to ``complete`` — those with ``ms.ok`` True AND a non-empty
    ``commit_sha`` or ``pr_url`` (real shipped artifacts) AND a ``milestone_id``.
    Never marks a not-ok or artifact-less milestone (never fabricates success)."""
    out: list[dict] = []
    for ms in milestones or []:
        if not ms.get("ok"):
            continue
        mid = (ms.get("milestone_id") or "").strip()
        if not mid:
            continue
        has_artifact = bool(
            str(ms.get("commit_sha") or "").strip()
            or str(ms.get("pr_url") or "").strip()
        )
        if not has_artifact:
            continue
        out.append(ms)
    return out


def reconcile_shipped_milestones(milestones: list[dict] | None) -> int:
    """Persist ``complete`` for every individually-shipped (``ms.ok`` + real
    artifact) milestone the aggregate-``ok`` completion blocks would skip.

    Returns the number of milestone rows flipped. Guarded by ``ms.ok`` (the
    executor's per-milestone verdict) + a real commit/PR, so it only records
    work that actually shipped. Meant to run when ``todo_result.ok`` is False —
    the exact case the two ok-gated completion blocks miss. Fully self-guarded
    (never raises) so the caller needs no wrapper: a flip failure is logged and
    finalize + recovery reconcile remain the backstop."""
    from observability.logging import get_logger  # noqa: PLC0415
    log = get_logger("squadcode.shipped_milestone_reconcile")
    flipped = 0
    try:
        from v2.spec import update_milestone_status  # noqa: PLC0415
        for ms in plan_shipped_completions(milestones):
            mid = ms.get("milestone_id") or ""
            try:
                update_milestone_status(
                    mid, status="complete",
                    pr_url=ms.get("pr_url", "") or "",
                    pr_branch=ms.get("branch", "") or "",
                    commit_sha=ms.get("commit_sha", "") or "",
                    error="",
                    no_diff=bool(ms.get("no_diff")),
                    no_diff_reason=ms.get("no_diff_reason", "") or "",
                )
                flipped += 1
                log.info("shipped_milestone_reconcile.flip", milestone_id=mid,
                         commit_sha=(ms.get("commit_sha") or "")[:12])
            except Exception as flip_err:  # noqa: BLE001
                log.warning("shipped_milestone_reconcile.flip_failed",
                            milestone_id=mid, error=str(flip_err))
    except Exception as err:  # noqa: BLE001
        log.warning("shipped_milestone_reconcile.aborted", error=str(err))
    return flipped
