"""v2/empty_completion_guard.py — catch false "completed": a project marked done
that shipped NOTHING.

The Odoo/B2B spec (2026-08-11 founder review) exposed the class: the frontend
project was marked `complete` with no PR and no diff, so the customer could never
generate the API key from the portal — yet the spec read "completed." This is the
SCORM false-success class at the project granularity.

Pure review lens over the finalize milestone results. Two signals:
  * `unjustified_empty` — a successful milestone that produced no output AND gave
    NO no-change justification. Indefensibly "done" while shipping nothing.
  * `suspect_no_change` — a milestone that claimed "no changes needed" while
    SIBLING projects in the same spec shipped real code. On a cross-project task
    that usually means an uncovered half, not a genuine no-op.

Never raises. Consumed by the finalize summary (honest surfacing) + emitted as a
`failure_cause` so it feeds the self-improvement ledger (measured, not silent).
"""
from __future__ import annotations


def _has_output(r: dict) -> bool:
    if r.get("files_changed"):
        return True
    dpf = r.get("diff_per_file")
    if (bool(dpf) if isinstance(dpf, dict) else bool(dpf)):
        return True
    # A landed PR / commit IS proof of shipped code — matches the pipeline's own
    # canonical "did it ship" signal (spec_pipeline_v2.py:6288 uses commit_sha).
    # Finalize milestone rows carry pr_url+commit_sha but the DB-reconcile never
    # restores files_changed/diff_per_file, so a PR-bearing milestone was falsely
    # flagged `unjustified_empty` — polluting the self-backlog AND wrongly
    # downgrading real shipped work to partial_success (spec_12542639, rating 1/5).
    return bool(str(r.get("commit_sha") or "").strip()
                or str(r.get("pr_url") or "").strip())


def _project_key(r: dict):
    """Stable project identity for cross-project comparison: project_id (the
    durable key) first, project_name as a fallback for older/DB-reconciled rows.
    Production "unknown" is "" or "?" (finalize builds project_id via
    `.get("project_id","")` and DB-union rows fall back to "?"), NOT a missing
    key — normalize both to None so an unattributable milestone never fabricates
    a cross-project signal (fable review 2026-08-19)."""
    key = (r.get("project_id") or "").strip() or (r.get("project_name") or "").strip()
    return None if key in ("", "?") else key


def scan(results: list) -> list[dict]:
    """Flag successful milestones that shipped nothing. Pure; returns [] when
    every done milestone either produced output or is a lone justified no-op."""
    rows = [r for r in (results or []) if isinstance(r, dict)]
    # `suspect_no_change` is a CROSS-PROJECT signal (see module docstring): a
    # "no changes needed" milestone is only suspect when a DIFFERENT project
    # shipped the other half. The old global `any_output` fired it on a
    # same-project SIBLING TODO too, so a legitimately-completed single-project
    # spec (spec_4735327f, 2026-08-19 — one panel, a todo whose page already
    # displayed the data) was flagged and a paying customer was told
    # "shipped no code — likely incomplete". Gate on project identity. Discard
    # unknown (None) ids: an unattributable ship can't prove a different project.
    shipping_projects = {_project_key(r) for r in rows if _has_output(r)}
    shipping_projects.discard(None)
    out: list[dict] = []
    for r in rows:
        # only judge milestones Squad considered SUCCESSFUL
        if r.get("ok") is not True and (r.get("status") or "").lower() != "complete":
            continue
        if _has_output(r):
            continue
        claimed = bool(r.get("no_diff") or r.get("no_changes"))
        proj = r.get("project_name") or r.get("project_id") or "a project"
        if not claimed:
            out.append({"project": proj, "class": "unjustified_empty"})
            continue
        # suspect only when THIS milestone's project shipped NOTHING anywhere in
        # the spec while a DIFFERENT project did — the real "uncovered half"
        # (Odoo: portal shipped zero, backend shipped). Merely "some other
        # project shipped" would still flag a legit per-todo no-op in a project
        # that shipped via a SIBLING TODO — the multi-project twin of the
        # spec_4735327f false accusation (fable review 2026-08-19).
        r_key = _project_key(r)
        if r_key is not None and r_key not in shipping_projects and shipping_projects:
            finding = {"project": proj, "class": "suspect_no_change",
                       "no_diff_reason":
                       str(r.get("no_diff_reason") or "").strip()[:300]}
            # RECLASSIFY (never erase) when the PIPELINE verified the no-op
            # against disk evidence (claude_runner GATE-3 stamp fed by
            # v2/no_change_evidence — never model self-report; the tripwire
            # test walls that). spec_4092b8c (2026-08-20): the old admin
            # panel correctly needed no edits while v1API+newpanel shipped,
            # yet a paying customer was told "likely incomplete". A verified
            # cross-project no-op stays visible under its own class so the
            # verified share is measurable (Goodhart canary), but no longer
            # renders as an accusation. Weak/absent flag → fire exactly as
            # today (a missed real gap is worse than a false note).
            if r.get("no_change_verified") is True or _read_verified(r):
                finding["class"] = "suspect_no_change_verified"
            out.append(finding)
    return out


def _read_verified(r: dict) -> bool:
    """A planner no-change ACCEPTED on read evidence (verified_step: every cited
    file:line really opened in that run — step-verified-outcome) is a checked
    step, not an unexplained empty one (verifyfix 2026-11-12)."""
    from v2.orchestration import verified_step as _vs  # noqa: PLC0415
    return bool(_vs.verification_of(r))


def summary_block(findings: list) -> str:
    """Customer/ops-facing honesty note. "" when clean.

    A DISK-VERIFIED no-op (suspect_no_change_verified) renders NOTHING — the
    pipeline proved the cited evidence, so an accusatory line would repeat the
    spec_4092b8c false accusation. An UNVERIFIED suspect_no_change renders a
    review note that carries the milestone's own reason instead of the flat
    "likely incomplete" accusation (honest-copy fix, 2026-08-20)."""
    renderable = [f for f in (findings or [])
                  if f.get("class") != "suspect_no_change_verified"]
    if not renderable:
        return ""
    lines = ["⚠️ Marked done but shipped no code — likely incomplete:"]
    for f in renderable[:5]:
        if f.get("class") == "unjustified_empty":
            why = "no changes were made and no reason was given"
        else:
            reason = str(f.get("no_diff_reason") or "").strip()
            why = ("reported no changes needed"
                   + (f" — {reason} —" if reason else "")
                   + " while other parts shipped; flagged for review")
        lines.append(f"• {f['project']}: {why}.")
    return "\n".join(lines)


__all__ = ["scan", "summary_block"]
