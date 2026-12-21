"""v2/orchestration/deploy_scope_notice.py — honest out-of-scope notice when a
milestone's ENTIRE planned change set is CI/CD / GitHub Actions / deploy / infra
artifacts that Squad intentionally strips at commit time.

ROOT CAUSE (prod Example-Academy/superagent, spec_3f7eeff5ec8f4ede, user request
"there is no github action for CI CD in super agent"): the planner produced three
todos whose ONLY planned files were `.github/workflows/ci.yml`, a `.ebextensions/`
config, and `.github/workflows/deploy.yml`. Squad deliberately STRIPS such
sensitive-deploy/CI/infra artifacts at commit time
(`security/squadcode_artifacts.is_sensitive_deploy_path` /
`sensitive_deploy_in`, applied in `claude_runner.py`) — a safety boundary from the
2026-09-08 EB-hijack incident ($1 / free-course prod break). With every planned
file stripped, the build branch ended 0 commits ahead of `main` (commit_sha ==
main's tip) → PR-open "returned no URL" → the customer got the generic
"❌ this one didn't land — please send the task again…" THREE times. Resending is
futile: the work is PERMANENTLY out of scope, not a transient failure.

The stripping is CORRECT and unchanged, AND it is NARROW: the strip only removes
NEWLY-ADDED sensitive-deploy files (`claude_runner.py` keeps any path already in
HEAD — `if p not in _head_files`). EDITING or DELETING a pre-existing
`.github/workflows/ci.yml` is fully in-scope work that ships a real diff. So the
out-of-scope predicate matches that exactly: a plan is out of scope ONLY when it
would ADD ≥1 sensitive-deploy file and ALL of its creates are sensitive-deploy AND
it modifies/deletes NOTHING.

The bug was purely communication. This module supplies the pure helpers to (a)
decide a milestone's whole plan is out-of-scope deploy/CI artifacts, (b) gate that
classification on a PROVABLY-empty branch (0 commits ahead of base — never on plan
intent alone, so a transient PR-open failure on real work can never be retired as
"out of scope"), (c) persist+dedupe the one-time customer send, and (d) render the
honest bilingual notice. All logic lives here so the finalize god-module
(`spec_pipeline_v2.py`) grows by only one decision branch + rollup checks.

Gated deploy-scope-notice (on | off; default on). Pure helpers never raise on
well-formed input; `persist_deploy_scope_marker` + `should_mark_deploy_scope` take
injected db/ahead/log callables so the orchestrator stays thin and this module has
no import cycle on it.
"""
from __future__ import annotations

import json
import os
from typing import Any, Awaitable, Callable, Optional

from observability.logging import get_logger
from security.squadcode_artifacts import is_sensitive_deploy_path

_log = get_logger("squadcode.deploy_scope_notice")

# Stamped on milestone rows + in-memory result dicts so the finalize rollup renders
# an honest out-of-scope line (NOT the misleading "didn't land", NOT a clean "✅").
MARKER = "finalize_pr_blocked_deploy_scope"
# One-time customer-send dedupe bit on milestones.data (WHERE-guarded claim).
NOTICE_SENT_KEY = "deploy_scope_notice_sent"
# Sentinel stamped into milestones.data.finalize_pr_retired so the hourly PR-open
# zombie sweep (v2.recovery_agent._reconcile_pr_open_zombies) treats this row as a
# PERMANENTLY-settled terminal (out of scope by design) and never re-attempts the
# doomed PR. UNLIKE no_base, this is never recoverable — the stripping is a boundary,
# not a customer-fixable repo state.
RETIRED_REASON = "deploy_scope_out_of_scope"
# Default attempt cap (SQ_PR_OPEN_ZOMBIE_MAX_ATTEMPTS) — stamping pr_open_attempts to
# the cap drops the row out of the sweep's `attempts < cap` window immediately, a
# belt-and-braces on the sweep's own 0-commits-ahead no_changes settle.
_ZOMBIE_CAP_DEFAULT = 8


def deploy_scope_notice_on() -> bool:
    """on (default) | off. off → the finalize decision
    site skips the deploy-scope case entirely and behaves exactly as before
    (the pending/zombie path for an empty branch). Pure."""
    return True


def _bucket_paths(machine_plan: dict, bucket: str) -> list[str]:
    """Pull the string paths out of ONE plan bucket (create/modify/delete).
    Tolerates strings OR dicts inside the list (prompts return either) and a
    missing/non-list bucket. Returns raw (non-lowercased) paths so
    `is_sensitive_deploy_path` keeps its own normalization. Never raises."""
    items = machine_plan.get(bucket)
    if not isinstance(items, list):
        return []
    out: list[str] = []
    for item in items:
        if isinstance(item, str):
            p = item.strip()
        elif isinstance(item, dict):
            p = (item.get("path") or item.get("file") or "").strip()
        else:
            continue
        if p:
            out.append(p)
    return out


def plan_file_buckets(ms_or_plan: Any) -> dict[str, list[str]]:
    """Extract the milestone's planned file buckets, KEEPING create / modify /
    delete DISTINCT — the strip semantics depend on which bucket a path is in
    (only newly-ADDED sensitive files are stripped; a modify/delete of a
    pre-existing one ships a real diff and is in-scope).

    Accepts:
      - a milestone / result dict carrying a `plan` TEXT value (the JSON the
        planner emits — `{"machine_plan": {"files_to_modify": [...], ...}}`),
      - a milestone / result dict already carrying a parsed `machine_plan` dict,
      - a raw plan-JSON string,
      - a plan dict ({"machine_plan": {...}} OR a bare {"files_to_modify": [...]}).

    Returns {"create": [...], "modify": [...], "delete": [...]}; buckets missing
    from the plan come back empty. Never raises.
    """
    machine_plan = _resolve_machine_plan(ms_or_plan)
    if not isinstance(machine_plan, dict):
        return {"create": [], "modify": [], "delete": []}
    return {
        "create": _bucket_paths(machine_plan, "files_to_create"),
        "modify": _bucket_paths(machine_plan, "files_to_modify"),
        "delete": _bucket_paths(machine_plan, "files_to_delete"),
    }


def planned_files(ms_or_plan: Any) -> list[str]:
    """All planned paths across create + modify + delete (order: create, modify,
    delete), flattened. Kept for callers/telemetry that want the full set; the
    out-of-scope DECISION uses `work_is_all_out_of_scope` on the BUCKETS so it can
    tell an added file (stripped → out of scope) from an edit/delete of a
    pre-existing one (ships → in scope). Never raises.
    """
    b = plan_file_buckets(ms_or_plan)
    return [*b["create"], *b["modify"], *b["delete"]]


def _resolve_machine_plan(ms_or_plan: Any) -> Optional[dict]:
    """Find the planner machine_plan dict from the several shapes callers pass."""
    if isinstance(ms_or_plan, str):
        return _parse_machine_plan(ms_or_plan)
    if not isinstance(ms_or_plan, dict):
        return None
    # Already a plan dict?
    mp = ms_or_plan.get("machine_plan")
    if isinstance(mp, dict):
        return mp
    if ("files_to_modify" in ms_or_plan or "files_to_create" in ms_or_plan
            or "files_to_delete" in ms_or_plan):
        return ms_or_plan
    # A milestone / result dict carrying plan TEXT (milestones.plan column).
    plan_text = ms_or_plan.get("plan")
    if isinstance(plan_text, str) and plan_text.strip():
        return _parse_machine_plan(plan_text)
    return None


def _parse_machine_plan(plan_text: str) -> Optional[dict]:
    """Parse plan TEXT → the machine_plan sub-dict. Mirrors
    spec_pipeline._parse_plan_json's fence-stripping; returns the inner
    machine_plan (or the top object if it already looks like a bucket map)."""
    s = (plan_text or "").strip()
    if not s:
        return None
    if s.startswith("```"):
        nl = s.find("\n")
        if nl != -1:
            s = s[nl + 1:]
        if s.rstrip().endswith("```"):
            s = s.rstrip()[:-3]
        s = s.strip()
    if not s.startswith("{"):
        return None
    try:
        obj = json.loads(s)
    except Exception as err:  # noqa: BLE001 — malformed plan → no files, never raise
        _log.debug("deploy_scope.plan_parse_failed", err=str(err)[:120])
        return None
    if not isinstance(obj, dict):
        return None
    mp = obj.get("machine_plan")
    if isinstance(mp, dict):
        return mp
    if ("files_to_modify" in obj or "files_to_create" in obj
            or "files_to_delete" in obj):
        return obj
    return None


def work_is_all_out_of_scope(buckets: Any) -> bool:
    """True iff the milestone's ENTIRE plan is work Squad's commit-time strip
    makes disappear — i.e. it only ADDS sensitive-deploy artifacts and touches
    nothing else.

    Aligns EXACTLY with the strip's real semantics (`claude_runner.py`: only
    NEWLY-ADDED sensitive-deploy paths are removed, `if p not in _head_files`).
    So out-of-scope requires ALL of:
      - ≥1 `files_to_create` entry, AND
      - EVERY `files_to_create` entry is `is_sensitive_deploy_path`, AND
      - NO `files_to_modify` entries, AND
      - NO `files_to_delete` entries.

    Any modify or delete entry = in-scope work that ships a real diff (editing or
    deleting a pre-existing deploy file is NOT stripped) → return False. A real
    code file mixed into the creates (e.g. `src/app.py` alongside a workflow) also
    → False (that code shipped or truly failed). An empty / unrecorded plan → False
    (never mislabel absent evidence as "out of scope").

    Accepts the bucket dict from `plan_file_buckets`; also tolerates a bare list
    (legacy callers / tests) — a list is treated as creates-only. CONSERVATIVE by
    design: this is what suppresses the "didn't land" copy. Pure.
    """
    if isinstance(buckets, list):
        buckets = {"create": buckets, "modify": [], "delete": []}
    if not isinstance(buckets, dict):
        return False
    creates = [f for f in (buckets.get("create") or []) if isinstance(f, str) and f.strip()]
    modifies = [f for f in (buckets.get("modify") or []) if isinstance(f, str) and f.strip()]
    deletes = [f for f in (buckets.get("delete") or []) if isinstance(f, str) and f.strip()]
    if not creates:
        return False
    if modifies or deletes:
        return False
    return all(is_sensitive_deploy_path(p) for p in creates)


def requester_superadmin_bypass(ms: Any, get_milestone: Optional[Callable[[str], Optional[dict]]] = None) -> bool:
    """True iff the milestone's session was opened by a platform super-admin
    (security.superadmin_deploy intake stamp) and the bypass flag is on — then
    the commit-time strip KEPT the sensitive-deploy files, so the plan is NOT
    out of scope. Never raises (any failure → False = old behaviour)."""
    try:
        from security.superadmin_deploy import requester_for_milestone  # noqa: PLC0415
        return requester_for_milestone(ms, get_milestone) is not None
    except Exception as err:  # noqa: BLE001
        _log.warning("deploy_scope.superadmin_check_failed", err=str(err)[:200])
        return False


async def should_mark_deploy_scope(
    *,
    last_ms: dict,
    project: dict,
    branch: str,
    get_milestone: Callable[[str], Optional[dict]],
    branch_has_commits_ahead: Callable[[dict, str], Awaitable[Optional[bool]]],
) -> bool:
    """THE finalize decision: should the pr_open-exhausted site take the
    out-of-scope deploy-notice branch for this milestone? Keeps the god-module
    thin — the whole classification block lives here.

    Fires True ONLY when BOTH hold:
      1. the milestone's ENTIRE plan is all-out-of-scope (create-only sensitive
         deploy artifacts, no modify/delete) — resolved from the in-memory result
         dict first, then the `milestones.plan` row as a fallback; AND
      2. the branch is PROVABLY 0 commits ahead of base — `branch_has_commits_ahead`
         returns EXACTLY False. On True (real commits → the work shipped, a
         transient PR-open failure, NOT out of scope) or None (ambiguous: no
         slug/token/base, base==branch, non-200, missing ahead_by) we return False
         so the caller FALLS THROUGH to the existing legacy chain
         (no_base → pending/zombie → annotate), preserving every recoverable path.

    `branch_has_commits_ahead` is injected (the live `finalize_recovery.
    _branch_has_commits_vs_base`) to avoid an import cycle. Best-effort: any
    exception → False (fall through). Never raises."""
    if not branch:
        return False
    try:
        buckets = plan_file_buckets(last_ms)
        if not any(buckets.values()) and (last_ms.get("milestone_id") or ""):
            # Plan absent on the result dict — read it from the row.
            row = get_milestone(last_ms.get("milestone_id") or "")
            if row:
                buckets = plan_file_buckets(row)
        if not work_is_all_out_of_scope(buckets):
            return False
        # Super-admin requester: the
        # sensitive files were KEPT at commit time, so this plan is in scope —
        # never retire it / send the out-of-scope notice. The stamp is read,
        # never re-resolved from whoever is acting now.
        if requester_superadmin_bypass(last_ms, get_milestone):
            _log.info("finalize_deploy_scope_superadmin_bypass",
                      mid=(last_ms.get("milestone_id") or "")[:14])
            return False
        # All-out-of-scope plan — but only RETIRE as out-of-scope when the branch
        # provably shipped nothing. On ahead/ambiguous, fall through so a real
        # in-scope diff (e.g. a MODIFIED existing workflow that was wrongly routed
        # here, or a transient failure) keeps its recoverable path.
        return (await branch_has_commits_ahead(project, branch)) is False
    except Exception as err:  # noqa: BLE001 — classify failure → fall through
        _log.error(
            "finalize_deploy_scope_classify_failed",
            mid=(last_ms.get("milestone_id") or "")[:14], err=str(err)[:200],
        )
        return False


def customer_deploy_scope_notice(repo_full: Any) -> str:
    """Bilingual (Arabic + English) honest out-of-scope notice.

    The task was about ADDING new CI/CD, GitHub Actions, or deploy/infra config.
    Squad intentionally does NOT ADD new deploy pipelines / GitHub Actions
    workflows / infra files to the customer's repo (a safety boundary) — note it
    DOES edit pre-existing ones; it only refuses to add brand-new deploy/infra
    files. Here every planned file was a new deploy/CI/infra add, so there was
    nothing left to open a PR for. Tells the customer to add those files
    themselves; confirms everything else in scope was handled. Deliberately does
    NOT say "send the task again" (resending is futile) and exposes NO internal
    symbols/paths-of-ours. Naming `.github/workflows/…` / `.ebextensions/…` is
    fine — those are the customer's own conventions, not our internals. Pure.
    """
    repo = str(repo_full or "your repo")
    return (
        "ℹ️ Heads up — this task is about adding new CI/CD, GitHub Actions, or "
        "deploy/infra configuration.\n"
        "For safety, I don't add new CI/CD, GitHub Actions, or deploy/infra files "
        "to your repo — these control how your app builds and ships, so adding "
        "them is intentionally out of scope and I leave it to you. That means "
        "there was nothing new for me to put in a pull request here.\n"
        f"To set this up, please add those files yourself in `{repo}` (for "
        "example under `.github/workflows/…` for GitHub Actions, or "
        "`.ebextensions/…` for Elastic Beanstalk). Anything else in your request "
        "that was in scope has been handled.\n"
        "\n"
        "ℹ️ تنويه — هذا الطلب يخص إضافة ملفات CI/CD أو GitHub Actions أو إعدادات "
        "النشر/البنية التحتية جديدة.\n"
        "لأسباب أمان، أنا ما أضيف ملفات CI/CD أو GitHub Actions أو ملفات نشر/بنية "
        "تحتية جديدة إلى الريبو تبعك — هذي تتحكّم في طريقة بناء ونشر تطبيقك، "
        "فإضافتها خارج نطاق عملي عن قصد وأتركها لك. وعشان كذا ما كان في شي جديد "
        "أفتح له Pull Request هنا.\n"
        f"عشان تضبط هذا الإعداد، أضِف الملفات بنفسك داخل `{repo}` (مثلاً تحت "
        "`.github/workflows/…` لـ GitHub Actions، أو `.ebextensions/…` لـ Elastic "
        "Beanstalk). وأي شي ثاني في طلبك كان ضمن نطاقي تم إنجازه."
    )


def persist_deploy_scope_marker(
    *,
    milestone_id: str,
    human_err: str,
    get_cursor: Callable,
    log: Optional[Callable] = None,
) -> bool:
    """Persist the out-of-scope MARKER on milestones.data (guarded jsonb merge;
    status is LEFT untouched — this is a work boundary, not a crash) and CLAIM
    the one-time customer send.

    Dedupe is a WHERE-guarded claim, NOT a `RETURNING` read: `UPDATE … RETURNING`
    yields the NEW (post-update) row, so reading the just-set flag back is always
    true and would suppress EVERY send. We win the send iff the claim UPDATE
    actually flips the bit (rowcount == 1). Default to SENDING when we can't
    dedupe (empty milestone_id / DB error) — a rare double-notice beats silence;
    finalize runs once under the finalize lock. Returns whether the caller should
    send the notice. Never raises (best-effort; logs on DB failure).
    """
    if not milestone_id:
        return True
    _raw_cap = os.getenv("SQ_PR_OPEN_ZOMBIE_MAX_ATTEMPTS") or str(_ZOMBIE_CAP_DEFAULT)
    cap = int(_raw_cap) if _raw_cap.lstrip("-").isdigit() else _ZOMBIE_CAP_DEFAULT
    try:
        with get_cursor() as cur:
            # Stamp the honesty marker + retire the row from the PR-open zombie sweep
            # (finalize_pr_retired sentinel + pr_open_attempts==cap). Status is LEFT
            # `complete` — the work did NOT fail; there was simply nothing in scope to
            # open a PR for. Guarded jsonb merge never clobbers sibling flags.
            # NOTE: stamping pr_open_attempts to the CURRENT cap drops the row out of
            # the sweep's `attempts < cap` window. If an operator later RAISES
            # SQ_PR_OPEN_ZOMBIE_MAX_ATTEMPTS, this row could be re-admitted to the
            # sweep — but that is a harmless no-op: open_pr_for_zombie_milestone's
            # 0-commits-ahead precheck settles it no_changes and the _settle_no_changes
            # / _retire_zombie guards (`finalize_pr_retired = ''`) skip the already-set
            # sentinel, so no duplicate notice, no PR attempt, no state change.
            cur.execute(
                """
                UPDATE milestones
                   SET data = COALESCE(data, '{}'::jsonb)
                           || jsonb_build_object(
                               %s, true,
                               'last_error', %s,
                               'finalize_pr_retired', %s,
                               'pr_open_attempts', %s)
                       , updated_at = NOW()
                 WHERE id = %s
                """,
                (MARKER, human_err[:500], RETIRED_REASON, cap, milestone_id),
            )
            cur.execute(
                """
                UPDATE milestones
                   SET data = COALESCE(data, '{}'::jsonb)
                           || jsonb_build_object(%s, true)
                 WHERE id = %s
                   AND COALESCE(data->>%s, '') <> 'true'
                """,
                (NOTICE_SENT_KEY, milestone_id, NOTICE_SENT_KEY),
            )
            return cur.rowcount == 1
    except Exception as err:  # noqa: BLE001 — DB failure must not strand finalize
        # Log via the injected orchestrator logger when given, else the module's
        # own logger (always safe) — never a silent swallow.
        _emit = log() if callable(log) else _log
        _emit.error(
            "finalize_pr_blocked_deploy_scope_persist_failed",
            mid=milestone_id[:14], err=str(err)[:200],
        )
        return True  # fail-open to NOTIFY


__all__ = [
    "MARKER",
    "NOTICE_SENT_KEY",
    "RETIRED_REASON",
    "deploy_scope_notice_on",
    "plan_file_buckets",
    "planned_files",
    "work_is_all_out_of_scope",
    "should_mark_deploy_scope",
    "requester_superadmin_bypass",
    "customer_deploy_scope_notice",
    "persist_deploy_scope_marker",
]
