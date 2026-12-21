"""finalize_recovery — shared "open the missing PR" primitive.

## Why this module exists (2026-07-10, spec_1caca65b47b04367)

The #1 Squad reliability failure is the **finalize PR-open ZOMBIE**:
a milestone does all its work (branch + commit pushed to GitHub) but the
finalize step's PR-open call fails, leaving the milestone
`status='complete'` with `pr_url=''`. The spec never finalizes → it sits
dead as a zombie until a human runs `/heal`.

`/heal`'s `open_pr_zombie` primitive (api/admin_specs_lifecycle.py) has
ALWAYS known how to fix this — detect "complete + branch + commit + no
PR" and open the missing PR — but nothing ran it AUTOMATICALLY. This
module lifts that exact logic out of the HTTP request handler into a
**request-free** function so BOTH callers share it:

  1. `/heal` (admin_specs_lifecycle.open_pr_for_zombie_milestone) — the
     manual, on-demand path an operator triggers.
  2. `recovery_agent._reconcile_finalize_zombies` — the periodic sweep,
     so the zombie's PR gets opened on the timer, no human needed.

## Safety contract (matches the standing recovery rules)

  - **Idempotent by construction.** `_open_pr_after_final_approval`
    routes through `pr_lifecycle.open_or_update_draft_pr`, which calls
    `_find_open_pr` FIRST — so re-running against a milestone that
    already has an open PR returns the existing PR, never a duplicate.
    We ALSO short-circuit up front when the row already carries a
    `pr_url`.
  - **Never raises.** Every failure mode returns a structured result
    dict; the sweep can call this in a loop without a single milestone's
    failure aborting the pass.
  - **Never FAILS a spec — with ONE honest exception (2026-07-10).**
    This COMPLETES the zombie by opening its missing PR; it never fails
    work that can still be delivered. But the 2026-07-10 retry storm
    (6 milestones whose branches were DELETED on GitHub, retried every
    ~37s forever → 2,040+ failures in 3.5h + a v2_sessions deadlock +
    sweep-window starvation) proved an unbounded retry is the DIShonest
    option: nothing deliverable remains when the branch is gone. So a
    milestone whose branch no longer exists on the remote, or that
    exhausted `SQ_PR_OPEN_ZOMBIE_MAX_ATTEMPTS` failed attempts, is
    RETIRED — `data.finalize_pr_retired` + status `failed` with a plain
    error — the honest terminal.
  - **Tenant-scoped.** The project row it loads (repos/tenant_id) drives
    the GitHub App token resolution, so PRs open under the right repo's
    installation.
"""
from __future__ import annotations

import os
import re
from typing import Any

from observability.logging import get_logger

log = get_logger("finalize_recovery")


def _serialize(row: dict) -> dict:
    """Convert datetime/UUID values to JSON-safe scalars in place.

    Mirrors api.admin_specs_lifecycle._serialize — the shapes handed to
    `_open_pr_after_final_approval` must be plain-JSON so session/project
    dicts behave like the live pipeline's."""
    out = dict(row)
    for k, v in list(out.items()):
        if v is None:
            continue
        if hasattr(v, "isoformat"):
            out[k] = v.isoformat()
        elif hasattr(v, "hex") and not isinstance(v, (str, bytes)):
            try:
                out[k] = str(v)
            except Exception:  # noqa: BLE001
                log.warning("serialize_uuid_failed", key=k)
    return out


# ── Retry accounting + permanent-failure retirement (2026-07-10) ─────
#
# The retry storm: the sweep re-attempted 6 milestones whose branches
# had been DELETED on GitHub every ~37s forever — no attempt cap, no
# backoff, no terminal. GitHub answered 422 `{"field":"head","code":
# "invalid"}` each time, surfaced here only as "GitHub PR creation
# returned no URL". Three layers below fix it:
#   1. every FAILED attempt stamps pr_open_attempts / last_attempt_at /
#      last_error into milestones.data → the sweep's WHERE backs off
#      recently-failed rows and excludes rows at the cap;
#   2. cap-reached (SQ_PR_OPEN_ZOMBIE_MAX_ATTEMPTS, default 8) RETIRES
#      the zombie — the honest terminal (work was pushed once, but the
#      branch is gone; nothing deliverable remains);
#   3. a cheap branch-existence precheck retires branch-gone zombies
#      immediately, without burning a GitHub PR-create call per tick.


def _max_attempts() -> int:
    """SQ_PR_OPEN_ZOMBIE_MAX_ATTEMPTS — retire after this many failed
    PR-open attempts. Default 8 (~2h at the 15-min sweep backoff)."""
    raw = os.getenv("SQ_PR_OPEN_ZOMBIE_MAX_ATTEMPTS", "8") or "8"
    try:
        return int(raw)
    except ValueError:
        log.warning("pr_open_max_attempts_invalid", raw=raw[:40])
        return 8


def _stamp_failed_attempt(ms_id: str, error: str) -> int:
    """Layer 1 — record ONE failed PR-open attempt on the milestone's
    `data` JSONB: attempt counter + timestamp + truncated last error.

    Single UPDATE in its OWN short cursor (never nested in another
    cursor — the 2026-07-10 storm produced a Postgres deadlock under
    the retry load). Bumping `updated_at` also rotates the row to the
    back of the sweep's `ORDER BY updated_at ASC` window, un-pinning
    the LIMIT 20 (the starvation half of the storm).

    Returns the NEW attempt count (0 when the stamp itself failed, so a
    broken stamp can never trigger a retirement). Never raises."""
    import db as _db  # noqa: PLC0415
    try:
        with _db.get_cursor() as cur:
            cur.execute(
                """
                UPDATE milestones
                   SET data = COALESCE(data, '{}'::jsonb) || jsonb_build_object(
                           'pr_open_attempts',
                               COALESCE((data->>'pr_open_attempts')::int, 0) + 1,
                           'pr_open_last_attempt_at', NOW()::text,
                           'pr_open_last_error', %s::text
                       ),
                       updated_at = NOW()
                 WHERE id = %s
                 RETURNING (data->>'pr_open_attempts')::int AS attempts
                """,
                ((error or "")[:300], ms_id),
            )
            row = cur.fetchone() or {}
        return int(row.get("attempts") or 0)
    except Exception as e:  # noqa: BLE001
        log.error(
            "pr_open_attempt_stamp_failed",
            ms_id=ms_id[:14],
            err=str(e)[:200],
        )
        return 0


def _retire_zombie(
    ms_id: str, *, reason: str, attempts: int, last_error: str,
) -> None:
    """Layer 2 — retire a PR-open zombie that can NEVER deliver a PR.

    Stamps `data.finalize_pr_retired` + `data.retired_at` (guarded — the
    stamp fires exactly once, making retirement idempotent) and flips
    the milestone complete→failed via the existing
    `v2.spec.update_milestone_status` helper. status='failed' removes
    the row from the sweep's `status='complete'` scan naturally.

    Never raises — a retire failure is logged and the sweep's backoff
    still keeps the row quiet until the next pass."""
    import db as _db  # noqa: PLC0415
    try:
        with _db.get_cursor() as cur:
            cur.execute(
                """
                UPDATE milestones
                   SET data = COALESCE(data, '{}'::jsonb) || jsonb_build_object(
                           'finalize_pr_retired', %s::text,
                           'retired_at', NOW()::text
                       ),
                       updated_at = NOW()
                 WHERE id = %s
                   AND COALESCE(data->>'finalize_pr_retired', '') = ''
                 RETURNING ref_code
                """,
                (reason, ms_id),
            )
            row = cur.fetchone()
        if not row:
            # Already retired (guard matched nothing) or row gone —
            # idempotent no-op, by design.
            return
        _human = {
            "branch_missing_on_remote": "branch no longer exists on remote",
            "epic_step_superseded": "the project step was redone by a newer attempt",
        }.get(reason, "PR-open failed repeatedly, attempt cap reached")
        from v2.spec import update_milestone_status  # noqa: PLC0415
        update_milestone_status(
            ms_id,
            "failed",
            error=f"PR-open retired: {_human} ({attempts} attempts)",
        )
        log.error(
            "pr_open_zombie_retired",
            milestone_id=ms_id,
            ref_code=(row.get("ref_code") or ms_id[:12]),
            attempts=attempts,
            reason=reason,
            last_error=(last_error or "")[:300],
        )
    except Exception as e:  # noqa: BLE001
        log.error(
            "pr_open_zombie_retire_failed",
            ms_id=ms_id[:14],
            err=str(e)[:200],
        )


def _stamp_held(ms_id: str) -> None:
    """A held PR-open (open project decision / step bounds) burns no attempt,
    but MUST still stamp `pr_open_last_attempt_at` so the sweep's backoff
    (SQ_PR_OPEN_RETRY_BACKOFF_S, 15 min) applies. Without it a held row was
    re-tried on every recovery tick (~30 s) forever (es84 V1 branch,
    2026-10-31). Never raises."""
    import db as _db  # noqa: PLC0415
    try:
        with _db.get_cursor() as cur:
            cur.execute(
                """
                UPDATE milestones
                   SET data = COALESCE(data, '{}'::jsonb) || jsonb_build_object(
                           'pr_open_last_attempt_at', NOW()::text,
                           'pr_open_held_at', NOW()::text
                       ),
                       updated_at = NOW()
                 WHERE id = %s
                """,
                (ms_id,),
            )
    except Exception as e:  # noqa: BLE001
        log.warning("pr_open_held_stamp_failed", ms_id=ms_id[:14], err=str(e)[:200])


_EPIC_PHONE_RE = re.compile(r"^epic:(\d+):(\d+)$")
_SUPERSEDABLE_SPEC_STATES = frozenset({"failed", "cancelled"})


def epic_step_superseded(spec_id: str, *, fetch_one: Any = None) -> bool:
    """True when this spec belonged to a project (epic) step that has since
    moved on to another attempt: the spec ended failed/cancelled AND the epic
    step's current spec_id is no longer this spec (retry → new spec, or
    re-dispatch pending → None). Its completed milestones must never open a
    PR later — the step was redone (es84: cancelled 2nd attempt's V1 branch
    kept being re-opened and held by step bounds). Fail-closed: any doubt →
    False (normal zombie path)."""
    if not spec_id:
        return False
    try:
        if fetch_one is None:
            from db import fetch_one  # noqa: PLC0415
        srow = fetch_one("SELECT state, phone FROM specs WHERE id = %s", (spec_id,)) or {}
        if (srow.get("state") or "") not in _SUPERSEDABLE_SPEC_STATES:
            return False
        m = _EPIC_PHONE_RE.match(str(srow.get("phone") or ""))
        if not m:
            return False
        es = fetch_one("SELECT spec_id, status FROM epic_specs WHERE id = %s",
                       (int(m.group(2)),))
        if not es:
            return False
        return (es.get("spec_id") or "") != spec_id
    except Exception as e:  # noqa: BLE001
        log.warning("zombie_superseded_check_failed", spec_id=str(spec_id)[:24], err=str(e)[:200])
        return False


def _settle_no_changes(ms_id: str, *, reason: str) -> None:
    """Benign terminal for a milestone whose branch carries NO commits ahead
    of base — the executor correctly produced no code delta (a verify/ops
    todo on already-existing config, e.g. the CoachAI Bedrock-verify incident
    2026-07-14). This is NOT a zombie: GitHub 422s "No commits between base
    and head" forever, so the PR-open path would burn retries to the cap and
    retire it as a SCARY failure. Instead settle it honestly — stamp
    `data.no_changes_needed` + `data.finalize_pr_retired='no_changes_needed'`
    (so the sweep's `finalize_pr_retired=''` guard skips it) while LEAVING the
    milestone status as-is (already 'complete' — nothing-to-change is the
    correct, successful outcome, not a failure). Idempotent, never raises."""
    import db as _db  # noqa: PLC0415
    try:
        with _db.get_cursor() as cur:
            cur.execute(
                """
                UPDATE milestones
                   SET data = COALESCE(data, '{}'::jsonb) || jsonb_build_object(
                           'no_changes_needed', true,
                           'finalize_pr_retired', 'no_changes_needed',
                           'no_changes_settled_at', NOW()::text
                       ),
                       updated_at = NOW()
                 WHERE id = %s
                   AND COALESCE(data->>'finalize_pr_retired', '') = ''
                 RETURNING ref_code
                """,
                (ms_id,),
            )
            row = cur.fetchone()
        if not row:
            # Already settled/retired — idempotent no-op.
            return
        log.info(
            "pr_open_no_changes_settled",
            milestone_id=ms_id,
            ref_code=(row.get("ref_code") or ms_id[:12]),
            reason=reason,
        )
    except Exception as e:  # noqa: BLE001
        log.error(
            "pr_open_no_changes_settle_failed",
            ms_id=ms_id[:14],
            err=str(e)[:200],
        )


def _no_base_max_age_s() -> int:
    """SQ_PR_NO_BASE_MAX_AGE_S — stop parking a no-base zombie after this long
    (default 7d). The customer never added a base branch; settle quietly (status
    stays complete — the work shipped) and drop it out of the scan."""
    raw = os.getenv("SQ_PR_NO_BASE_MAX_AGE_S", "604800") or "604800"
    try:
        return int(raw)
    except ValueError:
        return 604800


def _park_no_base(ms_id: str) -> dict:
    """PARK a PR-open zombie blocked on the empty-repo "no base branch" condition.

    NOT retryable by us (the customer must add a base branch in THEIR repo), but
    recoverable the moment they do — so instead of burning the attempt cap and
    flipping shipped work to `failed`, we:
      - stamp `pr_open_last_attempt_at` (reuses the 15-min sweep backoff throttle) +
        `finalize_pr_blocked_no_base` + a first-seen timestamp, WITHOUT incrementing
        `pr_open_attempts` (so this never counts toward retirement);
      - leave status `complete` (work shipped — never auto-fail);
      - once the age cap (`SQ_PR_NO_BASE_MAX_AGE_S`) is exceeded, stamp
        `pr_open_attempts` to the cap so the sweep's `attempts < cap` WHERE drops it.

    The row stays in the structural scan, so when the customer adds a base branch the
    next sweep re-resolves the now-distinct default and opens the PR automatically.
    Idempotent; guarded jsonb merge so it never clobbers sibling flags. Never raises.
    Returns {"parked": True} or {"aged_out": True}."""
    import db as _db  # noqa: PLC0415
    cap = _max_attempts()
    max_age = _no_base_max_age_s()
    try:
        with _db.get_cursor() as cur:
            cur.execute(
                """
                UPDATE milestones
                   SET data = COALESCE(data, '{}'::jsonb)
                           || jsonb_build_object(
                               'finalize_pr_blocked_no_base', true,
                               'pr_open_last_attempt_at', NOW()::text,
                               'no_base_first_seen',
                                   COALESCE(data->>'no_base_first_seen', NOW()::text))
                           || CASE
                                WHEN COALESCE(data->>'no_base_first_seen',
                                              NOW()::text)::timestamptz
                                     < NOW() - (INTERVAL '1 second' * %s)
                                THEN jsonb_build_object(
                                       'pr_open_attempts', %s,
                                       'finalize_pr_retired', 'no_base_branch_aged',
                                       'no_base_aged_at', NOW()::text)
                                ELSE '{}'::jsonb
                              END,
                       updated_at = NOW()
                 WHERE id = %s
                 RETURNING COALESCE(data->>'finalize_pr_retired', '') AS retired
                """,
                (max_age, cap, ms_id),
            )
            row = cur.fetchone() or {}
        if (row.get("retired") or "") == "no_base_branch_aged":
            log.warning("pr_open_no_base_aged_out", ms_id=ms_id[:14])
            return {"aged_out": True}
        log.info("pr_open_no_base_parked", ms_id=ms_id[:14])
        return {"parked": True}
    except Exception as e:  # noqa: BLE001
        log.error("pr_open_no_base_park_failed", ms_id=ms_id[:14], err=str(e)[:200])
        return {"parked": True}


async def _branch_has_commits_vs_base(project: dict, branch: str) -> bool | None:
    """Layer 3.5 — does `branch` carry any commits ahead of the repo's default
    base? Sibling of `_branch_exists_on_remote`, same GitHub App-token stack.

    Returns:
      True  — ≥1 commit ahead → a real delta, open the PR normally.
      False — 0 commits ahead → the executor produced NO code change; GitHub
              would 422 "No commits between base and head" on every PR-create.
              The caller settles it as no_changes_needed (never a zombie).
      None  — ambiguous (no slug/token/base, base==branch, non-200, or the
              response lacks ahead_by) → fall through to a normal attempt. We
              only settle on PROOF. Never raises."""
    try:
        from pr_lifecycle.pr import (  # noqa: PLC0415
            _GH_API,
            _gh_get_with_status,
            _gh_token,
            resolve_default_branch,
        )
        from v2.orchestration.spec_pipeline import (  # noqa: PLC0415
            _project_repo_slug,
        )
        repo_full = _project_repo_slug(project)
        if not repo_full:
            return None
        token = _gh_token(repo_full)
        if not token:
            return None
        base = await resolve_default_branch(repo_full, token)
        if not base or base == branch:
            return None
        status, data = await _gh_get_with_status(
            f"{_GH_API}/repos/{repo_full}/compare/{base}...{branch}", token,
        )
        if status != 200 or not isinstance(data, dict):
            return None
        ahead = data.get("ahead_by")
        if ahead is None:
            return None
        return int(ahead) > 0
    except Exception as e:  # noqa: BLE001
        log.warning(
            "pr_open_commits_precheck_failed",
            branch=branch,
            err=str(e)[:200],
        )
        return None


async def _branch_exists_on_remote(project: dict, branch: str) -> bool | None:
    """Layer 3 — cheap branch-existence probe before a PR-create.

    GET /repos/{repo}/git/ref/heads/{branch} through the SAME GitHub
    stack `open_or_update_draft_pr` uses (`pr_lifecycle.pr._gh_token`
    App-token chain + `_gh_get_with_status`).

    Returns True/False only on a DEFINITIVE GitHub answer (200 / 404);
    None on any ambiguity (no repo slug, no token, transport error, 403
    rate-limit, 5xx) so the caller falls through to a normal attempt —
    we only retire on proof. Never raises."""
    try:
        from pr_lifecycle.pr import (  # noqa: PLC0415
            _GH_API,
            _gh_get_with_status,
            _gh_token,
        )
        from v2.orchestration.spec_pipeline import (  # noqa: PLC0415
            _project_repo_slug,
        )
        repo_full = _project_repo_slug(project)
        if not repo_full:
            return None
        token = _gh_token(repo_full)
        if not token:
            return None
        status, _data = await _gh_get_with_status(
            f"{_GH_API}/repos/{repo_full}/git/ref/heads/{branch}", token,
        )
        if status == 200:
            return True
        if status == 404:
            return False
        return None
    except Exception as e:  # noqa: BLE001
        log.warning(
            "pr_open_branch_precheck_failed",
            branch=branch,
            err=str(e)[:200],
        )
        return None


async def open_pr_for_zombie_milestone(ms_id: str) -> dict[str, Any]:
    """Open the missing PR for a "complete + branch + commit + no PR"
    zombie milestone. Request-free, idempotent, never raises.

    The branch + commit are already durable on the remote (the executor
    pushed them), so this is purely the missing GitHub PR-open API call —
    the same one finalize should have made. Reuses
    `_open_pr_after_final_approval` so the PR title/body/labels match
    exactly what the normal pipeline would have produced.

    Returns one of:
      {"ok": True,  "noop": True,  "pr_url": <existing>}     already had a PR
      {"ok": True,  "pr_url": <url>, "branch": <branch>}     opened / found
      {"ok": False, "error": <reason>}                       could not open (will retry)
      {"ok": False, "error": <reason>, "retired": True}      permanent — retired
      {"ok": True,  "skipped": <reason>}                     not a zombie / no evidence
    """
    import db as _db  # noqa: PLC0415

    # ── 1. Load the milestone + its project/session/spec context ────
    try:
        with _db.get_cursor() as cur:
            cur.execute(
                """
                SELECT m.id, m.status, m.pr_url, m.pr_branch, m.commit_sha,
                       m.project_id, m.title,
                       t.spec_id, t.order_idx,
                       s.session_id
                FROM milestones m
                JOIN todos t ON t.id = m.todo_id
                JOIN specs s ON s.id = t.spec_id
                WHERE m.id = %s
                """,
                (ms_id,),
            )
            ms_row = cur.fetchone()
            if not ms_row:
                return {"ok": False, "error": f"milestone {ms_id} not found"}
            if ms_row.get("pr_url"):
                # Already finalized — nothing to do. Idempotent short-circuit.
                return {"ok": True, "noop": True, "pr_url": ms_row["pr_url"]}
            branch = (ms_row.get("pr_branch") or "").strip()
            commit_sha = (ms_row.get("commit_sha") or "").strip()
            if not branch or not commit_sha:
                # No pushed evidence → NOT the PR-open-failed zombie. Leave
                # it for the manifest/stranded reconcilers. Never our job.
                return {
                    "ok": True,
                    "skipped": "no pushed branch/commit — not a PR-open zombie",
                }
            project_id = ms_row.get("project_id") or ""
            session_id = ms_row.get("session_id") or ""
            spec_id = ms_row.get("spec_id") or ""

            # Load project + session in the shapes the live pipeline
            # passes. `repos` is the JSONB alias→repo-meta map; tenant_id
            # drives the GitHub App token so the PR opens tenant-scoped.
            cur.execute(
                "SELECT id, name, repos, settings, workspace_id, tenant_id FROM projects WHERE id = %s",
                (project_id,),
            )
            project_row = cur.fetchone() or {}
            cur.execute("SELECT * FROM v2_sessions WHERE id = %s", (session_id,))
            session_row = cur.fetchone() or {}

            # Spec title precedence — same as the live pipeline: analysis
            # intent first, then user_message.
            spec_title = ""
            try:
                cur.execute(
                    "SELECT analysis, user_message FROM specs WHERE id = %s",
                    (spec_id,),
                )
                _spec = cur.fetchone() or {}
                _an = _spec.get("analysis") or {}
                if isinstance(_an, str):
                    import json as _json  # noqa: PLC0415
                    _an = _json.loads(_an)
                spec_title = (
                    ((_an or {}).get("intent") or "").strip()
                    or (_spec.get("user_message") or "").strip()[:120]
                )
            except Exception as _title_err:  # noqa: BLE001
                log.warning(
                    "zombie_pr_title_resolve_failed",
                    ms_id=ms_id[:14],
                    err=str(_title_err)[:200],
                )
    except Exception as e:  # noqa: BLE001
        log.error(
            "zombie_pr_context_load_failed",
            ms_id=ms_id[:14],
            err=str(e)[:300],
        )
        return {"ok": False, "error": f"context load failed: {str(e)[:300]}"}

    # ── 1.4 Superseded project-step attempt (2026-10-31 es84) ─────────
    #        The step was retried → a newer spec owns it; this failed /
    #        cancelled attempt's branch must never become a PR. Retire once.
    if epic_step_superseded(spec_id):
        _retire_zombie(ms_id, reason="epic_step_superseded", attempts=0,
                       last_error="epic step moved on to a newer attempt")
        return {"ok": False, "retired": True, "error": "epic_step_superseded"}

    # ── 1.5 Branch-existence precheck (Layer 3, 2026-07-10 storm) ────
    #        A branch deleted on the remote makes PR-create answer 422
    #        `{"field":"head","code":"invalid"}` FOREVER — the exact
    #        storm shape. When GitHub definitively says the branch is
    #        gone, retire NOW instead of burning a PR-create call per
    #        sweep tick. Inconclusive (None) → normal attempt below.
    if await _branch_exists_on_remote(project_row, branch) is False:
        _precheck_err = f"branch {branch} missing on remote (precheck 404)"
        attempts = _stamp_failed_attempt(ms_id, _precheck_err)
        _retire_zombie(
            ms_id,
            reason="branch_missing_on_remote",
            attempts=attempts,
            last_error=_precheck_err,
        )
        return {"ok": False, "retired": True, "error": _precheck_err}

    # ── 1.6 No-delta precheck — a branch with 0 commits ahead of base is
    #        NOT a zombie: the executor correctly produced no code change
    #        (a verify/ops todo on already-existing config — the CoachAI
    #        "finalize Bedrock config" milestone, 2026-07-14, whose design
    #        itself said "config/ops verification rather than feature
    #        creation"). GitHub 422s "No commits between base and head" on
    #        every PR-create, so the old path burned 8 retries and retired
    #        it as a scary failure. Settle it honestly as no_changes_needed.
    #        Only on PROOF (False); None (ambiguous) → normal attempt below.
    if await _branch_has_commits_vs_base(project_row, branch) is False:
        _settle_no_changes(ms_id, reason="branch_no_commits_ahead_of_base")
        return {
            "ok": True,
            "no_changes": True,
            "note": "branch has no commits ahead of base — nothing to deliver",
        }

    # ── 2. Open (or find) the PR. Idempotent inside — _find_open_pr
    #        runs first, so this never double-opens. ──────────────────
    try:
        from initiatives.gate_guard import open_pr_gated  # noqa: PLC0415
        from v2.orchestration.spec_pipeline import (  # noqa: PLC0415
            _open_pr_after_final_approval,
        )
        # 2026-10-29 gate invariant: held while a project decision is open
        pr_url, err = await open_pr_gated(
            _open_pr_after_final_approval,
            session=_serialize(dict(session_row)),
            project_id=project_id,
            project=_serialize(dict(project_row)),
            mid=ms_id,
            branch=branch,
            final_result={"preview_url": "", "diff_stat": "", "files_changed": []},
            spec_title=spec_title,
            milestone_ids=[ms_id],
        )
    except Exception as e:  # noqa: BLE001
        log.error(
            "zombie_pr_open_crashed",
            ms_id=ms_id[:14],
            branch=branch,
            err=str(e)[:300],
        )
        _crash_err = f"open_pr_crashed: {str(e)[:300]}"
        attempts = _stamp_failed_attempt(ms_id, _crash_err)
        if attempts >= _max_attempts():
            _retire_zombie(
                ms_id,
                reason="attempt_cap_reached",
                attempts=attempts,
                last_error=_crash_err,
            )
            return {"ok": False, "retired": True, "error": _crash_err}
        return {"ok": False, "error": _crash_err}

    if not pr_url:
        # ── 2026-10-29 gate invariant: held for an open project decision ──
        # Not a failure: no attempt is burned, never retired — the next sweep
        # after the owner's answer opens it (initiatives/gate_guard.py).
        from initiatives.gate_guard import is_held as _is_held  # noqa: PLC0415
        if _is_held(err):
            log.info("zombie_pr_open_held_for_decision", ms_id=ms_id[:14], branch=branch)
            _stamp_held(ms_id)
            return {"ok": False, "held": True, "error": err}
        # ── Empty-repo "no base branch" ──────────
        # `_open_pr_after_final_approval`'s guard now returns a STRUCTURED
        # no-base code (base==head on a fresh read → no PR can ever open
        # until the customer adds a base branch). Do NOT burn an attempt or
        # retire shipped work as failed — PARK it so this same sweep opens
        # the PR automatically once the customer fixes their repo.
        from v2.orchestration.pr_base_guard import (  # noqa: PLC0415
            err_is_no_base as _err_is_no_base,
        )
        if _err_is_no_base(err):
            _park = _park_no_base(ms_id)
            log.warning(
                "zombie_pr_open_no_base_parked",
                ms_id=ms_id[:14],
                branch=branch,
                aged_out=bool(_park.get("aged_out")),
            )
            return {
                "ok": False,
                "parked": True,
                "no_base": True,
                "error": err,
            }
        # NOTE (2026-07-10): permanent-failure classification from the
        # error TEXT is impossible here. Both PR-open paths swallow the
        # GitHub 422 detail (`{"field":"head","code":"invalid"}`):
        # pr_lifecycle.open_or_update_draft_pr prints the status and
        # returns None, and claude_runner._create_pr prints
        # "[claude_runner] PR failed: 422 {...}" and returns None — so
        # all that reaches us is the generic "GitHub PR creation
        # returned no URL for owner/repo#branch". Retirement therefore
        # triggers on the attempt CAP (here) or on the branch-existence
        # PRECHECK above — never on error-text matching.
        err_text = err or "PR open returned no URL"
        attempts = _stamp_failed_attempt(ms_id, err_text)
        if attempts >= _max_attempts():
            _retire_zombie(
                ms_id,
                reason="attempt_cap_reached",
                attempts=attempts,
                last_error=err_text,
            )
            return {"ok": False, "retired": True, "error": err_text}
        log.warning(
            "zombie_pr_open_no_url",
            ms_id=ms_id[:14],
            branch=branch,
            attempts=attempts,
            err=err_text[:300],
        )
        return {"ok": False, "error": err_text}

    # ── 3. Persist the URL back onto the milestone row. Guarded on
    #        empty pr_url so a concurrent open (heal + sweep) can't
    #        clobber the winner. ──────────────────────────────────────
    try:
        with _db.get_cursor() as cur:
            cur.execute(
                """
                UPDATE milestones SET
                    pr_url = %s,
                    updated_at = NOW()
                WHERE id = %s AND (pr_url IS NULL OR pr_url = '')
                """,
                (pr_url, ms_id),
            )
    except Exception as _wb_err:  # noqa: BLE001
        # The PR IS open on GitHub — the DB write is a cache. Log loud;
        # the next /detail read reconciles from GitHub anyway.
        log.error(
            "zombie_pr_url_persist_failed",
            ms_id=ms_id[:14],
            pr_url=pr_url,
            err=str(_wb_err)[:200],
        )

    # ── 4. Never leave a zombie-opened PR status-less. Finalize's
    #        pending-first post never ran for this PR (finalize is what
    #        died), so with `squadcode/contract-compliance` required the
    #        PR shows "Expected — waiting for status" with NO owner, and
    #        the 90-min backfill later paints a generic failure. Post an
    #        honest `pending` on the head sha now (2026-09-06 audit).
    await post_pending_contract_status_for_zombie(
        project_row, commit_sha, pr_url, ms_id)

    log.info(
        "zombie_pr_opened",
        ms_id=ms_id[:14],
        branch=branch,
        pr_url=pr_url,
    )
    return {"ok": True, "pr_url": pr_url, "branch": branch}


ZOMBIE_PENDING_DESC = "verdict not yet reported by finalize"


async def post_pending_contract_status_for_zombie(
    project_row: dict, commit_sha: str, pr_url: str, ms_id: str,
) -> bool:
    """Post a `pending` squadcode/contract-compliance status on the head sha
    of a zombie-opened PR (description `verdict not yet reported by finalize`)
    so the PR is never status-less. Reuses `contract_status.post_commit_status`
    and the same repo-slug + App-token chain the PR-open path used. Honours
    the status kill-switch. Best-effort; never raises. Returns True on 2xx."""
    try:
        from v2.contracts.contract_status import (  # noqa: PLC0415
            post_commit_status,
        )
        if not (commit_sha or "").strip():
            return False
        from pr_lifecycle.pr import _gh_token  # noqa: PLC0415
        from v2.orchestration.spec_pipeline import _project_repo_slug  # noqa: PLC0415
        repo_full = _project_repo_slug(dict(project_row or {}))
        token = _gh_token(repo_full) if repo_full else ""
        if not (repo_full and token):
            log.warning(
                "zombie_pr_pending_status_skipped",
                ms_id=(ms_id or "")[:14],
                reason=("no repo slug" if not repo_full else "no token"),
            )
            return False
        ok = await post_commit_status(
            repo_full=repo_full, sha=commit_sha, ok=False,
            description=ZOMBIE_PENDING_DESC, github_token=token,
            target_url=pr_url or "", state="pending",
        )
        log.info(
            "zombie_pr_pending_status_posted" if ok else "zombie_pr_pending_status_rejected",
            ms_id=(ms_id or "")[:14],
            sha=(commit_sha or "")[:10],
            repo=repo_full,
        )
        return bool(ok)
    except Exception as e:  # noqa: BLE001 — a status write must never undo a PR open
        log.warning(
            "zombie_pr_pending_status_failed",
            ms_id=(ms_id or "")[:14],
            err=str(e)[:200],
        )
        return False
