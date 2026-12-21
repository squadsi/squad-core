"""v2/agents/planning/migration_authoring.py — database-migration steps write
their migration files directly, and a code-change plan must name concrete files.

Live case 2026-11-04 (owner, request clar_a1e4d2a8325e764d, todo 2/12 —
scope db_schema, a "deactivate legacy templates" migration in a .NET repo):
the plan named ONE file, `<Project>/Migrations/<timestamp>_<Name>.cs` — a
placeholder, dropped by the plan-path extractor → files_expected=0 — and told the
executor to produce it with `dotnet ef migrations add`. On the loaded host
that tool ran 757 s and wrote nothing; the next attempts timed out on
`dotnet build` (300 s) and polled a background ef run with `sleep 200; tail`.
Three attempts, zero files.

Two parts, each behind its own flag:

  * migration-authoring (default OFF since 2026-11-09, owner-approved flag
    review: hand-written migrations skipped migration_autogen and shipped
    without a Designer, Example PR #417) — when ON, a migration/schema todo gets a planner rule and an
    executor rule: WRITE the migration file(s) by hand, following the newest
    existing migration's conventions in the repo (folder, concrete timestamped
    name, class/namespace, Up/Down), plus the model snapshot / designer update
    the repo keeps; never depend on a scaffolding tool; if a tool run is truly
    required, run it ONCE in the foreground (it gets a dedicated budget —
    exec_build_budget.scaffold_timeout_s) and never poll with sleep loops.
  * the planner's validator rejects a code-change plan
    whose file list is empty or holds placeholder paths (`<timestamp>`, `*`,
    `{name}`, YYYYMMDD…): ONE repair pass naming the defect, then the milestone
    fails with a plan_error so the retry RE-PLANS. An explicit NO_CHANGES_NEEDED /
    ASK_USER / BLOCKED is untouched. A stored plan with that defect is never
    reused (plan_reuse_guard) nor resumed (planner resume short-circuit).

Pure helpers; never raise.
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, NamedTuple, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.migration_authoring")

_OFF = {"0", "false", "no", "off"}


def autogen_rules_on() -> bool:
    """Authoring OFF and migration_autogen ON → migration todos are told that
    Squad generates the migration (no hand-written files, no own tool run).
    Never raises."""
    try:
        return True
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_authoring.autogen_mode_failed", error=str(e)[:120])
        return False


def require_files_enabled() -> bool:
    return True


_MIGRATION_RE = re.compile(
    r"\bmigrations?\b|\bdb[_ ]schema\b|\bdatabase schema\b|\bschema (?:change|migration)\b"
    r"|\balter\s+table\b|\bcreate\s+table\b|\badd\s+(?:a\s+)?column\b|\bmodelsnapshot\b"
    r"|/migrations/|ترحيل|مايجريشن|ميجريشن|قاعدة\s*البيانات|قاعدة\s*بيانات",
    re.IGNORECASE | re.UNICODE,
)


def is_migration_todo(*texts, scope=None) -> bool:
    """True when the todo (title / description / plan / milestone scope)
    changes the database schema. Pure."""
    try:
        sc = scope if isinstance(scope, (list, tuple, set)) else ([scope] if scope else [])
        if any(str(s).lower() == "db_schema" for s in sc):
            return True
        return any(_MIGRATION_RE.search(str(t or "")) for t in texts)
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_authoring.detect_failed", error=str(e)[:120])
        return False


PLANNER_RULE = (
    "## Database migration in this step — plan the files, not a tool run\n"
    "This step changes the database schema. Plan it as files the executor WRITES "
    "directly:\n"
    "  - list the new migration file(s) in machine_plan.files_to_create with a "
    "CONCRETE repo-relative path: same folder and naming pattern as the newest "
    "existing migration, a concrete timestamp later than it (e.g. "
    "20261104120000_<Name>), never a placeholder such as `<timestamp>` or `*`;\n"
    "  - list the companion files the repo's migrations keep (designer / metadata "
    "file, model snapshot, entity/config changes) in files_to_create / "
    "files_to_modify;\n"
    "  - do NOT plan on running a scaffolding tool (dotnet ef migrations add, "
    "rails g migration, alembic revision --autogenerate, prisma migrate dev, "
    "makemigrations, …) or a full build to produce them — on our builders they "
    "can take 10+ minutes and end with nothing written;\n"
    "  - if an earlier step on this branch already added exactly this migration, "
    "say NO_CHANGES_NEEDED with file:line evidence instead of adding it twice."
)

EXECUTOR_RULE = (
    "## Database migration — write it by hand, don't wait on tools\n"
    "1. Open the NEWEST existing migration in the repo (and its designer / "
    "metadata file and the model snapshot if the repo keeps them). Copy its "
    "conventions exactly: folder, file name pattern with a concrete timestamp "
    "later than the newest one, class name, namespace, base class, Up/Down.\n"
    "2. WRITE the new migration file(s) with the file tools and update the "
    "snapshot / designer by hand to match.\n"
    "3. Do NOT run scaffolding tools (dotnet ef migrations add, rails g "
    "migration, alembic revision, prisma migrate, makemigrations, …) to generate "
    "them. If one is truly unavoidable, run it ONCE in the FOREGROUND (it has a "
    "dedicated time budget) — never with `&` / nohup, and never wait with "
    "`sleep N; tail log` loops (they are refused and burn the step).\n"
    "4. Write the files first; a build is optional evidence, not the deliverable."
)


AUTOGEN_PLANNER_RULE = (
    "## Database migration in this step — Squad generates it\n"
    "This step changes the database schema. The migration is generated by the "
    "framework's own tool (dotnet ef migrations add, makemigrations, alembic "
    "--autogenerate, …), which Squad runs automatically right after the step that "
    "changes the entity / model code — migration body, designer / metadata and model "
    "snapshot together:\n"
    "  - plan the entity / model / DbContext / configuration changes as concrete files "
    "in machine_plan.files_to_modify / files_to_create;\n"
    "  - do NOT list migration, designer or model-snapshot files, and do NOT plan a "
    "scaffolding-tool run or a build to produce them;\n"
    "  - if the model change (and its migration) is already on this branch from an "
    "earlier step, say NO_CHANGES_NEEDED with file:line evidence instead of adding it again."
)

AUTOGEN_EXECUTOR_RULE = (
    "## Database migration — don't write it, Squad generates it\n"
    "1. Make the entity / model / DbContext / configuration changes this step needs.\n"
    "2. Do NOT hand-write migration, designer or model-snapshot files, and do NOT run "
    "the scaffolding tool yourself (dotnet ef migrations add, rails g migration, alembic "
    "revision, prisma migrate, makemigrations, …): right after your step Squad runs the "
    "framework's generator with the right project settings and adds the migration to "
    "this commit. For this step this replaces the general migration-CLI rule.\n"
    "3. Never start a build or tool in the background and never wait with "
    "`sleep N; tail log` loops (they are refused)."
)


def planner_block(*texts, scope=None) -> str:
    """The planner rule for a migration todo, else "". Flag-gated. Pure."""
    if not is_migration_todo(*texts, scope=scope):
        return ""
    return AUTOGEN_PLANNER_RULE if autogen_rules_on() else ""


def executor_block(*texts, scope=None) -> list[str]:
    """Executor-prompt lines for a migration todo, else []. Flag-gated. Pure."""
    if not is_migration_todo(*texts, scope=scope):
        return []
    return ["", AUTOGEN_EXECUTOR_RULE, ""] if autogen_rules_on() else []


# ── plan-require-files ───────────────────────────────────────────────────

_PLACEHOLDER_RE = re.compile(
    r"[<>*{}]|(?:YYYY|yyyy)(?:MM|mm)|TIMESTAMP|XXXXXX|\.\.\.|…", re.UNICODE)


def is_placeholder_path(path: str) -> bool:
    p = str(path or "").strip()
    return (not p) or bool(_PLACEHOLDER_RE.search(p))


def _bucket_paths(plan_text: str) -> list[str]:
    """Raw paths in machine_plan's file buckets (placeholders included). Pure."""
    try:
        raw = (plan_text or "").strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[1] if "\n" in raw else ""
            raw = raw.rstrip().removesuffix("```").strip()
        if not raw.startswith("{"):
            return []
        obj = json.loads(raw)
        mp = obj.get("machine_plan") if isinstance(obj, dict) else None
        if not isinstance(mp, dict):
            return []
        out: list[str] = []
        for k in ("files_to_modify", "files_to_create", "files_to_delete"):
            for e in mp.get(k) or []:
                p = e.get("path") if isinstance(e, dict) else e
                if isinstance(p, str):
                    out.append(p.strip())
        return out
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_authoring.bucket_parse_failed", error=str(e)[:120])
        return []


def plan_files_problem(plan_text: str, extract: Callable[[str], list]) -> str:
    """"" when the plan names at least one concrete file and no placeholder
    path; else a short description of the defect. Pure (extract = the
    pipeline's _extract_plan_file_paths)."""
    try:
        placeholders = [p for p in _bucket_paths(plan_text) if is_placeholder_path(p)]
        try:
            paths = list(extract(plan_text) or [])
        except Exception as e:  # noqa: BLE001
            _log.debug("migration_authoring.extract_failed", error=str(e)[:120])
            paths = []
        concrete = [p for p in paths if not is_placeholder_path(p)]
        placeholders += [p for p in paths if is_placeholder_path(p) and p not in placeholders]
        if not concrete:
            return ("the plan names no concrete file to write (files_expected=0)"
                    + (f"; placeholder path(s): {', '.join(placeholders[:4])}" if placeholders else ""))
        if placeholders:
            return f"the plan lists placeholder path(s) instead of real files: {', '.join(placeholders[:4])}"
        return ""
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_authoring.files_check_failed", error=str(e)[:120])
        return ""
_REPAIR_MIG_AUTOGEN = (
    "For a database migration, list only the entity / model / configuration files "
    "you change — the migration, designer and snapshot files are generated "
    "automatically after the step, so don't list them.\n")


def repair_directive(problem: str) -> str:
    mig = _REPAIR_MIG_AUTOGEN
    return (
        "\n\n## CRITICAL — plan-files repair pass\n"
        f"Your submit_plan was rejected: {problem}. A code-change plan must list "
        "EVERY file the executor will write as a concrete repo-relative path in "
        "machine_plan.files_to_create / files_to_modify — no `<timestamp>`, `*`, "
        "`{name}` or \"generated by the tool\" entries. " + mig +
        "If this step truly needs NO change (e.g. an earlier step already did it), "
        "put `NO_CHANGES_NEEDED: <reason> [evidence: path:Lx-y]` as the FIRST LINE "
        "of customer_summary. Use `ASK_USER: …` / `BLOCKED: …` only for a real "
        "question / external blocker. Decide NOW."
    )


EMPTY_PLAN_ERR = ("planner_emitted_empty_plan: machine_plan has no concrete files "
                  "(files_expected=0 / placeholder paths) after one plan-files repair pass")


def stored_plan_unusable(plan_text: str, data: Optional[dict], extract) -> bool:
    """A stored plan that must not be reused / resumed: flag on, not an explicit
    no-diff / ask outcome, and it names no concrete file (or placeholders). Pure."""
    if not (plan_text or "").strip():
        return False
    d = data if isinstance(data, dict) else {}
    if d.get("no_diff") or d.get("ask_user_question") or d.get("planner_blocked") in (True, "true", "True"):
        return False
    up = (plan_text or "").upper()
    if any(m in up for m in ("NO_CHANGES_NEEDED", "ASK_USER:", "BLOCKED:")):
        return False
    return bool(plan_files_problem(plan_text, extract))


# ── pipeline seams (one line each in spec_pipeline.py) ─────────────────────

def planner_rule_for(todo: Optional[dict], milestone: Optional[dict]) -> str:
    """"\n\n" + the planner rule for a migration todo, else "". Never raises."""
    try:
        t, m = todo or {}, milestone or {}
        md = m.get("data") if isinstance(m.get("data"), dict) else {}
        rule = planner_block(t.get("title", ""), t.get("description", ""), m.get("original_text", ""),
                             m.get("title", ""), scope=md.get("scope"))
        return ("\n\n" + rule) if rule else ""
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_authoring.planner_rule_failed", error=str(e)[:120])
        return ""


def executor_rule_for(title: str, expected_files, plan_text: str) -> list[str]:
    """Executor lines for a migration todo (title + planned paths), else []. Never raises."""
    try:
        return executor_block(title, " ".join(expected_files or []), " ".join(_bucket_paths(plan_text)))
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_authoring.executor_rule_failed", error=str(e)[:120])
        return []


RESUME_REPLAN_ERR = ("zero-change attempt: the stored plan names no concrete file to write "
                     "(files_expected=0 / placeholder path)")


def resume_block_reason(plan_text: str, data: Optional[dict], extract) -> str:
    """A plan_error-shaped reason when the planner must NOT resume the stored
    plan (it names no concrete file), else "". Never raises."""
    try:
        if stored_plan_unusable(plan_text, data, extract):
            _log.info("migration_authoring.resume_refused", chars=len(plan_text or ""))
            return RESUME_REPLAN_ERR
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_authoring.resume_check_failed", error=str(e)[:120])
    return ""


class PlanState(NamedTuple):
    plan_text: str
    result: Any
    changes_text: str
    no_diff: bool
    no_diff_authoritative: bool
    no_diff_reason: str
    ask_user: bool
    ask_user_question: str
    blocked: bool
    blocked_reason: str
    empty_plan: bool
    err: str


async def plan_files_gate(st: PlanState, *, strict_exhausted: bool, followup, context: str,
                          extract, marker, changes, mid: str = "") -> PlanState:
    """plan-require-files in the planner: a code-change plan that names no
    concrete file gets ONE repair pass (followup = the planner's own follow-up
    pass); still none → empty_plan + err (hard-fail → plan_error → the retry
    re-plans). Explicit markers / already-empty / strict-exhausted plans are
    returned unchanged. Never raises (a crash returns the input state)."""
    try:
        if not getattr(st.result, "ok", False) or not (st.plan_text or "").strip() \
                or st.no_diff or st.ask_user or st.blocked or st.empty_plan or strict_exhausted:
            return st
        problem = plan_files_problem(st.plan_text, extract)
        if not problem:
            return st
        _log.info("migration_authoring.plan_files_repair", mid=str(mid)[:14], problem=problem[:200])
        res = await followup(context + repair_directive(problem), "plan_files_repair")
        text = (getattr(res, "analysis", "") or "").strip()
        mk = marker(text)
        if text and getattr(res, "ok", False) and not plan_files_problem(text, extract) \
                and not (mk["no_diff"] or mk["ask_user"] or mk["blocked"]):
            res.analysis = text
            _log.info("migration_authoring.plan_files_repaired", mid=str(mid)[:14])
            return st._replace(plan_text=text, result=res, changes_text=changes(text) or text)
        if mk["no_diff"] or mk["ask_user"] or mk["blocked"]:
            res.analysis = text
            base = st._replace(plan_text=text, result=res, changes_text="")
            if mk["no_diff"]:
                return base._replace(no_diff=True, no_diff_authoritative=True, no_diff_reason=(
                    (mk["no_diff_reason"] or "").strip() or "No changes were required.")[:500])
            if mk["ask_user"]:
                return base._replace(ask_user=True, ask_user_question=mk["ask_user_question"] or "")
            return base._replace(blocked=True, blocked_reason=mk["blocked_reason"] or "")
        _log.warning("migration_authoring.plan_files_still_empty", mid=str(mid)[:14])
        return st._replace(empty_plan=True, err=EMPTY_PLAN_ERR)
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_authoring.plan_files_gate_crashed", mid=str(mid)[:14], error=str(e)[:160])
        return st


__all__ = [
    "PlanState", "RESUME_REPLAN_ERR", "executor_rule_for", "plan_files_gate", "planner_rule_for",
    "resume_block_reason",
    "AUTOGEN_EXECUTOR_RULE", "AUTOGEN_PLANNER_RULE", "autogen_rules_on",
    "EMPTY_PLAN_ERR", "EXECUTOR_RULE", "PLANNER_RULE", "executor_block",
    "is_migration_todo", "is_placeholder_path", "plan_files_problem", "planner_block",
    "repair_directive", "require_files_enabled", "stored_plan_unusable",
]
