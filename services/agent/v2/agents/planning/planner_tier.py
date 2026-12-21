"""Planner tiering + plan-capture fix (2026-11-03, Alex 13:49: «اي ١-٢ طالما في
خط دفاع لو فشل haiku يرفع لsonnet»).

Two independent, flag-gated pieces used by ``spec_pipeline._plan_milestone``:

1. plan-capture-fix (default ON) — every planning / repair pass
   (reanalysis, read-first recovery, PLAN_REPAIR, PLAN_CONTRACT_STRICT, GATE2
   contract re-plan, self-heal) gets the SAME submit_plan tool + structured
   capture as the primary pass, through ONE shared helper; a reanalysis that
   fails to produce a usable plan KEEPS the already-captured valid plan instead
   of failing the milestone; the engine ends the loop on a successful
   submit_plan (no extra «reply OK» turn).

2. plan-haiku-first (default ON, strict eligibility) — the first planning
   try of an ELIGIBLE low-risk todo runs on Haiku 5.5; ANY failure escalates
   (per todo, sticky) to the current Sonnet 5.5 planner chain. Off → exact
   legacy behaviour (no Haiku call, no extra cost metadata).

Everything here is PURE or best-effort (never raises into the pipeline).
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import time
import types
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from observability.logging import get_logger
from v2.agents.planning import deepseek_retry as _ds
from v2.agents.planning import deps_direct as _r1

_log = get_logger("squadcode.planner_tier")

_OFF = {"0", "false", "no", "off"}

DEFAULT_HAIKU_MODEL = ("bedrock/global.anthropic.claude-haiku-5-5", "bedrock_anthropic_classic")

TIER_HAIKU = "haiku"
TIER_SONNET_FALLBACK = "sonnet_fallback"
TIER_SONNET_DIRECT = "sonnet_direct"

MAX_HAIKU_FILES = 3          # legacy judge cap + the ">3 files hinted" eligibility rule
DEFAULT_WIDEN_MAX_FILES = 6  # plan-haiku-widen judge cap (SQ_PLAN_HAIKU_MAX_FILES)
WIDEN_CLASSES_DEFAULT = "multi_repo,migration_schema,high_risk"
TIER_DEEPSEEK_RETRY = _ds.TIER_DEEPSEEK_RETRY
TIER_SONNET_AFTER_DEEPSEEK = _ds.TIER_SONNET_AFTER_DEEPSEEK
CHEAP_TIERS = frozenset({TIER_HAIKU, TIER_DEEPSEEK_RETRY})  # abandoned on ANY follow-up need


class HaikuEscalation(BaseException):  # noqa: N818
    """Raised by _plan_milestone when a Haiku-tier plan needs ANY repair /
    recovery pass: the Haiku plan is abandoned and the whole planning re-runs
    on Sonnet (_plan_milestone_tiered). BaseException ON PURPOSE — every
    repair site in _plan_milestone wraps its call in `except Exception`
    ("never crash the planner"), which would otherwise swallow the escalation
    and silently keep the Haiku plan."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# ── flags ──────────────────────────────────────────────────────────────────
def _flag(name: str, default: str, tenant_id: str = "") -> str:
    """Live flag store (per tenant) first, env second, default last — the same
    resolution as pr-auto-reopen, so ops can flip it without a deploy."""
    raw = ""
    try:
        from flags import service as _flags  # noqa: PLC0415
        raw = str(_flags.get(name, tenant_id=tenant_id or None, default="") or "")
    except Exception as e:  # noqa: BLE001 — flag store down → env
        _log.debug("planner_tier_flag_read_failed", flag=name, error=str(e)[:120])
    return (raw or os.getenv(name, default) or default).strip().strip('"').lower()


def haiku_first_enabled(tenant_id: str = "") -> bool:
    """default ON (strict eligibility). off → legacy.
    squad-core: only when a Haiku model is actually configured (SQ_PLAN_HAIKU_MODEL or a
    haiku-5-5 row on the 'metadata' stage) — never a hidden hard-coded model."""
    return bool(haiku_model()[0])


def haiku_pct(tenant_id: str = "") -> int:
    """SQ_PLAN_HAIKU_FIRST_PCT — share (0-100) of ELIGIBLE todos that try Haiku
    first, assigned by a stable todo-id hash. Default 100."""
    try:
        return max(0, min(100, int(float(_flag("SQ_PLAN_HAIKU_FIRST_PCT", "100", tenant_id)))))
    except ValueError as e:
        _log.warning("planner_tier_bad_pct", error=str(e)[:80])
        return 100


def haiku_tenants() -> set[str]:
    """SQ_PLAN_HAIKU_FIRST_TENANTS — comma list; empty or '*' = all tenants."""
    raw = _flag("SQ_PLAN_HAIKU_FIRST_TENANTS", "", "")
    if not raw or raw == "*":
        return set()
    return {t.strip() for t in raw.split(",") if t.strip()}


def haiku_widen_pct(tenant_id: str = "") -> int:
    """SQ_PLAN_HAIKU_WIDEN_PCT — share (0-100) of the NEWLY eligible first-pass
    todos (widened classes) that try Haiku, same stable todo-id hash. Default 50."""
    try:
        return max(0, min(100, int(float(_flag("SQ_PLAN_HAIKU_WIDEN_PCT", "50", tenant_id)))))
    except ValueError as e:
        _log.warning("planner_tier_bad_widen_pct", error=str(e)[:80])
        return 0


def haiku_widen_classes(tenant_id: str = "") -> set[str]:
    raw = _flag("SQ_PLAN_HAIKU_WIDEN_CLASSES", WIDEN_CLASSES_DEFAULT, tenant_id)
    return {c.strip() for c in raw.split(",") if c.strip()}


def haiku_max_files(tenant_id: str = "") -> int:
    """Judge file cap: SQ_PLAN_HAIKU_MAX_FILES (default 6) while plan-haiku-widen
    is on, else the legacy 3."""
    try:
        return max(1, int(float(_flag("SQ_PLAN_HAIKU_MAX_FILES", str(DEFAULT_WIDEN_MAX_FILES), tenant_id))))
    except ValueError as e:
        _log.warning("planner_tier_bad_max_files", error=str(e)[:80])
        return MAX_HAIKU_FILES


def haiku_timeout_s() -> float:
    try:
        return float(os.getenv("SQ_PLAN_HAIKU_TIMEOUT_S", "900") or "900")
    except ValueError as e:
        _log.warning("planner_tier_bad_timeout", error=str(e)[:80])
        return 900.0


def haiku_model() -> tuple[str, str]:
    """(litellm_model, provider) for the Haiku planner try. Env override
    SQ_PLAN_HAIKU_MODEL ("model|provider"), else the haiku-5-5 row the
    'metadata' stage already runs on (same provider id), else the default."""
    raw = (os.getenv("SQ_PLAN_HAIKU_MODEL", "") or "").strip()
    if raw:
        m, _, p = raw.partition("|")
        return m.strip(), (p.strip() or DEFAULT_HAIKU_MODEL[1])
    try:
        from v2.stage_models import get_stage_models  # noqa: PLC0415
        for m, p in get_stage_models("metadata") or []:
            if "haiku-5-5" in str(m):
                return str(m), str(p)
    except Exception as e:  # noqa: BLE001
        _log.debug("planner_tier_stage_models_failed", error=str(e)[:120])
    return ("", "")   # squad-core: no hidden default model — the Haiku-first try is skipped


SUBMIT_PLAN_OK_PREFIX = "✓ Plan submitted"
# The text the dropped «OK» round used to return. The engine sets final_text to it
# when it ends the loop on submit_plan: run_unified_analysis treats an EMPTY
# final_text as "Analysis produced no output" (ok=False) — live 2026-11-03 15:14,
# baf02f2d failed two milestones that way before plan-capture-fix was flipped off.
SUBMIT_ACK_TEXT = "OK"


def should_end_on_submit(task_type: str, tool_results: Any) -> bool:
    """PURE. end the planning engine loop right after a
    SUCCESSFUL submit_plan this round (the captured args ARE the answer) instead
    of paying one more full-context round for the model's «OK». A failed
    submit_plan (schema error → "Error: …") keeps the loop going so the model can
    fix it. Planning stage only; flag off → False (legacy extra turn)."""
    if task_type != "planning":
        return False
    hit = any(getattr(tr, "name", "") == "submit_plan"
              and str(getattr(tr, "result", "") or "").startswith(SUBMIT_PLAN_OK_PREFIX)
              for tr in tool_results or ())
    return hit


# ── eligibility ────────────────────────────────────────────────────────────
_MIGRATION_RE = re.compile(
    r"\b(migrations?|alembic|schema|ddl|alter\s+table|create\s+table|drop\s+table|"
    r"add\s+column|prisma\s+migrate|ef\s+migrations|dbcontext|knex|flyway|liquibase)\b"
    r"|\.sql\b|ترحيل|مايغريشن|سكيما|جدول\s+جديد|عمود",
    re.IGNORECASE,
)
_HIGH_RISK_RE = re.compile(
    r"\b(payments?|billing|stripe|checkout|refunds?|auth|authentication|authorization|oauth|"
    r"login|password|secrets?|credentials?|encrypt\w*|permissions?|rbac|security|"
    r"webhook\s+signature|delete\s+all|data\s+loss)\b|دفع|فوترة|صلاحيات|كلمة\s+المرور|تشفير",
    re.IGNORECASE,
)


_HIGH_RISK_LEVELS = frozenset({"high", "critical"})


def _list_len(v: Any) -> int:
    return len(v) if isinstance(v, (list, tuple, set)) else 0


def _bucket(todo_id: str) -> int:
    return int(hashlib.sha1(str(todo_id or "").encode()).hexdigest()[:8], 16) % 100


def _int(v: Any) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        _log.debug("planner_tier_bad_counter", value=str(v)[:40])
        return 1  # unparseable counter → treat as "has a prior attempt"


def eligibility(
    *,
    todo: dict,
    milestone: dict,
    session: Optional[dict] = None,
    sibling_branches: Optional[dict] = None,
    tenant_id: str = "",
) -> tuple[bool, str]:
    """PURE. (eligible_for_haiku_first, reason). Strict: anything not clearly a
    small, single-repo, first-attempt, low-risk code todo goes straight to
    Sonnet (reason names why)."""
    todo = todo or {}
    milestone = milestone or {}
    td = todo.get("data") if isinstance(todo.get("data"), dict) else {}
    md = milestone.get("data") if isinstance(milestone.get("data"), dict) else {}
    sd = (session or {}).get("data") if isinstance((session or {}).get("data"), dict) else {}
    mid = str(milestone.get("id") or "")

    # 1. sticky escalation / retries / resumes → Sonnet
    if md.get("planner_tier") == TIER_SONNET_FALLBACK:
        return False, "sticky_escalated"
    _st = sd.get("_planner_tier_sticky")
    if mid and isinstance(_st, dict) and mid in _st:
        return False, "sticky_escalated"
    _pl = sd.get("_planner_planned")
    if mid and isinstance(_pl, list) and mid in _pl:
        return False, "retry"   # already planned once in this session (in-memory dict may be stale)
    if _int(md.get("planning_rounds_total")) > 0:
        return False, "retry"
    if md.get("plan_error") or md.get("blocked_reason") or md.get("last_error") or milestone.get("plan"):
        return False, "retry"
    for k in ("attempt", "attempts", "retry_count", "retries", "resume_count"):
        if _int(milestone.get(k)) > 0 or _int(md.get(k)) > 0 or _int(td.get(k)) > 0:
            return False, "retry"
    if md.get("resumed") or td.get("resumed") or td.get("prior_attempts"):
        return False, "retry"

    text = " ".join(str(x or "") for x in (
        todo.get("title"), todo.get("description"), todo.get("acceptance"),
        milestone.get("title"), milestone.get("original_text")))

    # 2. owner-request removal steps → Sonnet
    try:
        from v2 import test_policy as _tp  # noqa: PLC0415
        if _tp.removal_only(text):
            return False, "owner_removal"
    except Exception as e:  # noqa: BLE001
        _log.debug("planner_tier_test_policy_failed", error=str(e)[:120])

    # 3-5. migrations / schema, high risk, multi-repo → Sonnet (legacy order of
    # reasons). a FIRST-PASS todo whose only reasons are
    # widened classes tries Haiku for a stable SQ_PLAN_HAIKU_WIDEN_PCT share.
    classes = _risk_classes(text, todo, td, md, sibling_branches)
    if classes and not _widen_ok(classes, str(todo.get("id") or mid), tenant_id):
        return False, classes[0]

    # 5b. plan-haiku-deps-direct on only (R1 «depends on another todo» → Sonnet,
    # stable pct share). Default shadow → never True here (log-only in run_tiered).

    # 6. >3 files hinted → Sonnet
    for k in ("files", "expected_files", "target_files", "files_to_modify", "touches_files_glob"):
        if _list_len(td.get(k)) > MAX_HAIKU_FILES or _list_len(todo.get(k)) > MAX_HAIKU_FILES:
            return False, "files_gt_3"

    # 7. rollout scope
    tenants = haiku_tenants()
    if tenants and str(tenant_id or "") not in tenants:
        return False, "tenant_not_in_scope"
    if _bucket(str(todo.get("id") or mid)) >= haiku_pct(tenant_id):
        return False, "rollout_excluded"
    return (True, "widened:" + "+".join(classes)) if classes else (True, "eligible")


def _risk_classes(text: str, todo: dict, td: dict, md: dict, sibling_branches: Any) -> list[str]:
    """The Sonnet-direct risk classes of a todo, in the legacy order (pure but
    for one info log when the stored data.risk alone makes a todo high_risk)."""
    out: list[str] = []
    if _MIGRATION_RE.search(text):
        out.append("migration_schema")
    # 2026-11-08 risk fix (Alex «option A + risk fix»): todos store risk in data.risk
    # (spec_generator: low|medium|high|critical); the legacy check only read risk_level.
    rl = str(td.get("risk_level") or todo.get("risk_level") or md.get("risk_level") or "").lower()
    risk = str(td.get("risk") or todo.get("risk") or "").strip().lower()
    rx = bool(_HIGH_RISK_RE.search(text))
    if risk in _HIGH_RISK_LEVELS or rl in _HIGH_RISK_LEVELS or rx:
        out.append("high_risk")
        if not rx and rl not in _HIGH_RISK_LEVELS:
            _log.info("planner_tier_risk_field_fix", todo_id=str(todo.get("id") or "")[:40], risk=risk[:12])
    multi = bool(sibling_branches) or bool(td.get("cross_repo") or todo.get("cross_repo")) or any(
        _list_len(td.get(k)) > 1 or _list_len(todo.get(k)) > 1
        for k in ("repos", "projects", "project_ids", "all_project_ids", "target_repos"))
    if multi:
        out.append("multi_repo")
    return out


def _widen_ok(classes: list[str], todo_id: str, tenant_id: str) -> bool:
    """plan-haiku-widen staging: every class widened + todo in the pct share."""
    if not set(classes) <= haiku_widen_classes(tenant_id):
        return False
    return _bucket(todo_id) < haiku_widen_pct(tenant_id)


# ── judging the Haiku attempt ──────────────────────────────────────────────
_BAD_PATH_RE = re.compile(r"[*?<>{}]|\.\.(/|$)|^\s*$|path/to/|TODO|PLACEHOLDER", re.IGNORECASE)


def _plan_files(machine_plan: dict) -> tuple[list[str], list[str]]:
    """(paths that must already exist [modify+delete], paths to create)."""
    exist: list[str] = []
    create: list[str] = []
    for bk, dst in (("files_to_modify", exist), ("files_to_delete", exist), ("files_to_create", create)):
        for it in machine_plan.get(bk) or []:
            p = it.get("path") if isinstance(it, dict) else it
            if p is not None:
                dst.append(str(p))
    return exist, create


def _first_marker(summary: str) -> str:
    for ln in str(summary or "").splitlines():
        s = ln.strip().upper()
        if not s:
            continue
        for m in ("NO_CHANGES_NEEDED:", "ASK_USER:", "BLOCKED:"):
            if s.startswith(m):
                return m[:-1].lower()
        return ""
    return ""


def judge_haiku_attempt(
    attempt: Any,
    capture: dict,
    *,
    max_rounds: Optional[int] = None,
    file_exists: Optional[Callable[[str], Optional[bool]]] = None,
    max_files: Optional[int] = None,
) -> Optional[str]:
    """PURE (file_exists is injected). None → accept the Haiku plan; otherwise
    the escalation reason. Haiku is accepted ONLY for a structured submit_plan
    with 1..3 real files and no escape-hatch marker — every other outcome
    (incl. NO_CHANGES / ASK_USER, which are customer-visible) goes to Sonnet."""
    exc = getattr(attempt, "exception", None)
    if exc is not None:
        nm = type(exc).__name__.lower()
        msg = str(exc).lower()
        if ("timeout" in nm or "stall" in nm or "cancel" in nm
                or "timed out" in msg or "timeout" in msg):
            return "timeout"
        return "provider_error"
    payload = getattr(attempt, "payload", None)
    if payload is None:
        return "no_result"
    if not capture:
        rounds = int(getattr(payload, "rounds", 0) or 0)
        if max_rounds and rounds >= int(max_rounds):
            return "turn_cap"
        if not getattr(payload, "ok", True):
            return "gate_reject"
        return "no_submit_plan"
    mp = capture.get("machine_plan")
    if not isinstance(mp, dict):
        return "invalid_plan"
    marker = _first_marker(capture.get("customer_summary") or "")
    if marker:
        return f"marker_{marker}"
    exist, create = _plan_files(mp)
    if not exist and not create:
        return "empty_plan"
    cap = MAX_HAIKU_FILES if max_files is None else int(max_files)  # 0 → no cap (DeepSeek)
    if cap and len(exist) + len(create) > cap:
        return f"plan_over_{cap}_files"
    if any(_BAD_PATH_RE.search(p) for p in exist + create):
        return "invalid_path"
    if not str(capture.get("executor_brief") or "").strip():
        return "invalid_plan"
    if file_exists is not None:
        for p in exist:
            try:
                ok = file_exists(p)
            except Exception as e:  # noqa: BLE001
                _log.debug("planner_tier_file_exists_failed", error=str(e)[:120])
                ok = None
            if ok is False:
                return "missing_files"
    return None


def plan_obj_has_files(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    mp = obj.get("machine_plan") or {}
    if not isinstance(mp, dict):
        return False
    return any(isinstance(mp.get(b), list) and mp.get(b)
               for b in ("files_to_modify", "files_to_create", "files_to_delete"))


def keep_captured_plan(prev_text: str, new_result: Any,
                       parse: Callable[[str], Any], detect: Callable[[str], dict]) -> bool:
    """PURE. True → discard the reanalysis output and KEEP
    the previously captured plan. Only when the previous plan is a VALID
    structured plan with files AND the new output is not a usable replacement
    (no structured plan, empty plan, BLOCKED, gate-rejected). An explicit
    NO_CHANGES_NEEDED / ASK_USER outcome or a new plan with files is adopted."""
    if not plan_obj_has_files(parse(prev_text or "")):
        return False
    new_text = str(getattr(new_result, "analysis", "") or "")
    mk = detect(new_text) or {}
    if mk.get("no_diff") or mk.get("ask_user"):
        return False
    obj = parse(new_text)
    if isinstance(obj, dict):
        m = _first_marker(obj.get("customer_summary") or "")
        if m in ("no_changes_needed", "ask_user"):
            return False
        if m != "blocked" and plan_obj_has_files(obj) and getattr(new_result, "ok", True):
            return False
    return True


def make_file_exists(project_id: str) -> Callable[[str], Optional[bool]]:
    """file_exists(path) → True / False / None (workspace not on disk → can't
    verify → None, never escalates on its own). Looks under the project
    workspace root and each cloned repo alias."""
    try:
        from workspace.local_repo import WORKSPACES_ROOT  # noqa: PLC0415
        root: Optional[Path] = Path(WORKSPACES_ROOT) / str(project_id or "")
    except Exception as e:  # noqa: BLE001
        _log.debug("planner_tier_workspace_root_failed", error=str(e)[:120])
        root = None

    def _exists(path: str) -> Optional[bool]:
        if root is None or not project_id or not root.is_dir():
            return None
        rel = str(path or "").lstrip("/")
        if not rel:
            return False
        if (root / rel).exists():
            return True
        try:
            for d in root.iterdir():
                if d.is_dir() and (d / rel).exists():
                    return True
        except OSError as e:
            _log.debug("planner_tier_iterdir_failed", error=str(e)[:120])
            return None
        try:  # F2: reads serve an open PR's branch → the base clone can't verify → unknown
            from workspace.read_ref import current_read_refs  # noqa: PLC0415
            if str(project_id) in current_read_refs():
                return None
        except Exception as e:  # noqa: BLE001
            _log.debug("planner_tier_read_refs_failed", error=str(e)[:120])
        return False

    return _exists


# ── metadata / persistence ─────────────────────────────────────────────────
def tags(tier: str, reason: str = "") -> tuple:
    """Billing-context tags merged into costs.metadata for every call."""
    out = [("planner_tier", tier)]
    if tier == TIER_SONNET_FALLBACK:
        out.append(("escalation_reason", reason or "unknown"))
    elif tier == TIER_SONNET_DIRECT and reason:
        out.append(("direct_reason", reason))
    return tuple(out)


def persist_tier(milestone_id: str, tier: str, reason: str = "") -> None:
    """Best-effort: milestone.data.planner_tier / planner_escalation_reason —
    makes the Sonnet escalation sticky for every retry of this todo and gives
    the KPI query a per-todo row. Never raises."""
    if not milestone_id:
        return
    try:
        import json  # noqa: PLC0415

        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute(
                "UPDATE milestones SET data = COALESCE(data, '{}'::jsonb) || %s::jsonb WHERE id = %s",
                (json.dumps({"planner_tier": tier, "planner_escalation_reason": reason or ""}),
                 milestone_id),
            )
    except Exception as e:  # noqa: BLE001
        _log.warning("planner_tier_persist_failed", error=str(e)[:160])


def mark_sticky(session: Optional[dict], milestone_id: str) -> None:
    try:
        if isinstance(session, dict) and milestone_id:
            sd = session.setdefault("data", {})
            if isinstance(sd, dict):
                st = sd.setdefault("_planner_tier_sticky", {})
                if isinstance(st, dict):
                    st[milestone_id] = TIER_SONNET_FALLBACK
    except Exception as e:  # noqa: BLE001
        _log.debug("planner_tier_mark_sticky_failed", error=str(e)[:120])


def mark_planned(session: Optional[dict], milestone_id: str) -> None:
    """Remember (on the session) that this todo was planned once — a later
    re-plan in the same run (corrective / answerability / retry) is a RETRY
    even when the caller still holds the pre-planning milestone dict."""
    try:
        if isinstance(session, dict) and milestone_id:
            sd = session.setdefault("data", {})
            if isinstance(sd, dict):
                pl = sd.setdefault("_planner_planned", [])
                if isinstance(pl, list) and milestone_id not in pl:
                    pl.append(milestone_id)
                    del pl[:-200]
    except Exception as e:  # noqa: BLE001
        _log.debug("planner_tier_mark_planned_failed", error=str(e)[:120])


def fresh_milestone_data(milestone_id: str) -> dict:
    """Best-effort fresh milestone.data from the DB (planning_rounds_total /
    plan_error / planner_tier written by an earlier attempt). {} on any error."""
    if not milestone_id:
        return {}
    try:
        import db  # noqa: PLC0415
        row = db.fetch_one("SELECT data FROM milestones WHERE id = %s", (milestone_id,)) or {}
        d = row.get("data") if isinstance(row, dict) else None
        return d if isinstance(d, dict) else {}
    except Exception as e:  # noqa: BLE001
        _log.debug("planner_tier_fresh_data_failed", error=str(e)[:120])
        return {}


def retry_priority_active() -> bool:
    """True when a cross-model / de-escalation retry rung is set for this call."""
    for mod, var in (("claude_runner", "_retry_priority_var"),
                     ("v2.orchestration.planning_deescalation", "_plan_priority_var")):
        try:
            import importlib  # noqa: PLC0415
            v = getattr(importlib.import_module(mod), var, None)
            if v is not None and int(v.get() or 0) > 0:
                return True
        except Exception as e:  # noqa: BLE001
            _log.debug("planner_tier_retry_var_failed", mod=mod, error=str(e)[:80])
    return False


def new_ctx(eligible: bool, reason: str) -> dict:
    """The mutable per-todo tier state threaded through _plan_milestone."""
    if eligible:
        ctx = {"tier": TIER_HAIKU, "escalation_reason": "", "direct_reason": ""}
        if str(reason or "").startswith("widened:"):
            ctx["widened"] = str(reason).split(":", 1)[1]
        return ctx
    return {"tier": TIER_SONNET_DIRECT, "escalation_reason": "", "direct_reason": reason}


def _maybe_deepseek(tier: dict, why: str, todo: dict, ms: dict, tenant: str) -> dict:
    """SQ_PLAN_RETRY_DEEPSEEK_PCT: a retry / re-plan todo in the pct share plans
    on DeepSeek first (else the unchanged Sonnet-direct ctx)."""
    try:
        ok, how = _ds.choose(reason=why, todo=todo, milestone=ms, tenant_id=tenant)
    except Exception as e:  # noqa: BLE001
        _log.warning("deepseek_retry_choose_failed", error=str(e)[:120])
        return tier
    if not ok:
        if why in _ds.RETRY_REASONS and how not in {"pct_0", "rollout_excluded"}:
            _log.info("deepseek_retry_skipped", milestone=str(ms.get("id") or "")[:14], reason=how)
        return tier
    return {"tier": TIER_DEEPSEEK_RETRY, "escalation_reason": "", "direct_reason": why,
            "try_id": uuid.uuid4().hex[:16]}


def ctx_tags(ctx: Optional[dict]) -> Optional[tuple]:
    if not ctx:
        return None
    t = ctx.get("tier") or TIER_SONNET_DIRECT
    if t == TIER_SONNET_FALLBACK:
        out = tags(t, ctx.get("escalation_reason") or "")
    elif t == TIER_SONNET_DIRECT:
        out = tags(t, ctx.get("direct_reason") or "")
    elif t == TIER_DEEPSEEK_RETRY:
        out = ((("planner_tier", t), ("direct_reason", ctx.get("direct_reason") or ""),
                ("tier_try", ctx.get("try_id") or "")))
    elif t == TIER_SONNET_AFTER_DEEPSEEK:
        out = ((("planner_tier", t), ("escalation_reason", ctx.get("escalation_reason") or "unknown"),
                ("direct_reason", ctx.get("direct_reason") or "")))
    else:
        out = tags(t)
    if ctx.get("widened"):
        out = tuple(out) + (("haiku_widened", ctx["widened"]),)
    return out


def escalate(ctx: Optional[dict], reason: str, *, session: Optional[dict] = None,
             milestone_id: str = "") -> bool:
    """Haiku → Sonnet (sticky) / DeepSeek retry → Sonnet. True when this call escalated."""
    if ctx and ctx.get("tier") == TIER_DEEPSEEK_RETRY:
        ctx["tier"] = TIER_SONNET_AFTER_DEEPSEEK
        ctx["escalation_reason"] = reason or "unknown"
        if ctx.get("tried"):
            _ds.record_outcome(milestone_id, ctx.get("try_id") or "", ctx["escalation_reason"],
                               latency_s=float(ctx.get("latency_s") or 0))
        _log.info("planner_tier_escalated", tier_from=TIER_DEEPSEEK_RETRY, tier_to=TIER_SONNET_AFTER_DEEPSEEK,
                  milestone=str(milestone_id)[:14], reason=ctx["escalation_reason"])
        return True
    if not ctx or ctx.get("tier") != TIER_HAIKU:
        return False
    ctx["tier"] = TIER_SONNET_FALLBACK
    ctx["escalation_reason"] = reason or "unknown"
    mark_sticky(session, milestone_id)
    persist_tier(milestone_id, TIER_SONNET_FALLBACK, ctx["escalation_reason"])
    _log.info("planner_tier_escalated", tier_from=TIER_HAIKU, tier_to=TIER_SONNET_FALLBACK,
              milestone=str(milestone_id)[:14], reason=ctx["escalation_reason"])
    return True


# ── orchestration helpers (keep spec_pipeline's god-function from growing) ──
def tier_scope(ctx: Optional[dict]):
    """Billing scope tagging every LLM call inside with the CURRENT tier."""
    if ctx is None:
        return contextlib.nullcontext()
    from cost import context as _cc  # noqa: PLC0415
    return _cc.scope(tags=ctx_tags(ctx))


async def followup_pass(rua: Callable, *, base_kw: dict, context: str, kind: str,
                        with_cancel: bool, cancel_check: Any, tier_ctx: Optional[dict],
                        tool_offered: bool, milestone_id: str, tenant_id: str = "") -> Any:
    """ONE shared path for every follow-up planning pass of _plan_milestone.
    Flag on → its own fresh capture + the same submit_plan tool as the primary
    pass, and a captured call becomes result.analysis. A Haiku-tier plan that
    needs ANY follow-up pass is abandoned (HaikuEscalation → Sonnet re-plan).
    Flag off → the legacy call, kwargs-identical (cancel_check only where the
    legacy site passed it, no tool)."""
    if tier_ctx is not None and tier_ctx.get("tier") in CHEAP_TIERS:
        raise HaikuEscalation(f"followup_{kind}")
    kw = dict(base_kw, context=context)
    kw["cancel_check"] = cancel_check
    cap: dict = {}
    if tool_offered:
        from v2.tool_schemas import build_submit_plan_tool  # noqa: PLC0415
        tool = build_submit_plan_tool(cap)
        if tool is not None:
            kw["extra_tools"] = [tool]
    with tier_scope(tier_ctx):
        res = await rua(**kw)
    if cap:
        from v2.tool_schemas import reconstruct_plan_json  # noqa: PLC0415
        res.analysis = reconstruct_plan_json(cap)
        _log.info("planner_followup_captured", kind=kind, milestone=str(milestone_id)[:14],
                  files=len((cap.get("machine_plan") or {}).get("files_to_modify") or []))
    return res


async def cheap_first_try(call_fn: Callable, **kw) -> Any:
    """ONE try on the todo's cheap tier (Haiku first pass / DeepSeek retry);
    None for a Sonnet tier or after an escalation (the caller then runs the
    unchanged Sonnet walk with a cleared capture)."""
    t = (kw.get("tier_ctx") or {}).get("tier")
    if t == TIER_DEEPSEEK_RETRY:
        return await _one_try(call_fn, mt=_ds.model(), timeout=_ds.timeout_s(), judge=_ds.judge, **kw)
    return await haiku_first_try(call_fn, **kw)


async def haiku_first_try(call_fn: Callable, *, capture: dict, tier_ctx: Optional[dict],
                          session: Optional[dict], milestone: dict, attempt_cls: Any,
                          tool_offered: bool) -> Any:
    """Eligible todo → ONE Haiku try. Returns a walk-shaped namespace (ok /
    last_attempt / tried / error) when the Haiku plan is ACCEPTED, else None
    after escalating (sticky) — the caller then runs the unchanged Sonnet walk
    with a cleared capture."""
    if tier_ctx is None or tier_ctx.get("tier") != TIER_HAIKU:
        return None
    cap = haiku_max_files(str(milestone.get("tenant_id") or ""))

    def _judge(att, capd, **jk):
        return judge_haiku_attempt(att, capd, max_files=cap, **jk)
    return await _one_try(call_fn, mt=haiku_model(), timeout=haiku_timeout_s(), judge=_judge,
                          capture=capture, tier_ctx=tier_ctx, session=session, milestone=milestone,
                          attempt_cls=attempt_cls, tool_offered=tool_offered)


async def _one_try(call_fn: Callable, *, mt: tuple, timeout: float, judge: Callable, capture: dict,
                   tier_ctx: dict, session: Optional[dict], milestone: dict, attempt_cls: Any,
                   tool_offered: bool) -> Any:
    tier = str(tier_ctx.get("tier") or "")
    lbl = "haiku" if tier == TIER_HAIKU else tier
    mid = str(milestone.get("id") or "")
    if not tool_offered:
        escalate(tier_ctx, "no_submit_tool", session=session, milestone_id=mid)
        return None
    hm, hp = mt
    _log.info(f"planner_tier_{lbl}_try", milestone=mid[:14], model=hm)
    tier_ctx["tried"] = True
    t0 = time.monotonic()
    with tier_scope(tier_ctx):
        try:
            att = await asyncio.wait_for(call_fn(hm, hp), timeout=timeout)
        except (asyncio.TimeoutError, TimeoutError) as e:
            _log.info(f"planner_tier_{lbl}_timeout", milestone=mid[:14])
            att = attempt_cls(model=hm, provider=hp, exception=e)
    tier_ctx["latency_s"] = round(time.monotonic() - t0, 1)
    try:
        from v2 import stage_rounds as _sr  # noqa: PLC0415
        cap_rounds = _sr.get("planning", milestone.get("tenant_id") or None)
    except Exception as e:  # noqa: BLE001
        _log.debug("planner_tier_rounds_cap_failed", error=str(e)[:80])
        cap_rounds = None
    reason = judge(att, dict(capture), max_rounds=cap_rounds,
                   file_exists=make_file_exists(milestone.get("project_id", "") or ""))
    if reason is None:
        _log.info(f"planner_tier_{lbl}_accepted", milestone=mid[:14], latency_s=tier_ctx["latency_s"])
        return types.SimpleNamespace(ok=True, last_attempt=att, tried=[hm], error="")
    capture.clear()
    escalate(tier_ctx, reason, session=session, milestone_id=mid)
    return None


def reanalysis_result(prev_text: str, prev_result: Any, new_result: Any,
                      parse: Callable, detect: Callable, milestone_id: str = "",
                      tenant_id: str = "") -> Any:
    """the result _plan_milestone continues with after a
    reanalysis pass — the NEW one, unless keep_captured_plan says the captured
    valid plan must be kept (then the previous result, its analysis restored)."""
    try:
        if keep_captured_plan(prev_text, new_result, parse, detect):
            _log.info("planner_reanalysis_kept_captured_plan", milestone=str(milestone_id)[:14])
            prev_result.analysis = prev_text
            return prev_result
    except Exception as e:  # noqa: BLE001 — legacy: adopt the new output
        _log.warning("planner_reanalysis_keep_check_failed", error=str(e)[:120])
    return new_result


async def run_tiered(plan_fn: Callable, *, session: dict, milestone: dict, todo: dict,
                     project: dict, sibling_branches: Optional[dict] = None, **kw) -> dict:
    """plan-haiku-first (Alex «طالما في خط دفاع لو فشل haiku يرفع لsonnet»):
    decide the tier for THIS todo, run the planner, guarantee the Sonnet line of
    defense — Haiku is never the reason a milestone fails:
      * ineligible (retry/resume, migration/schema, high-risk, multi-repo,
        >3 files, owner removal, rollout scope) → Sonnet directly;
      * eligible → Haiku first try inside plan_fn; ANY failure of that try
        escalates in place to the Sonnet chain (sticky per todo);
      * a Haiku plan that later needs ANY repair/recovery pass (HaikuEscalation)
        or ends not-ok → the whole planning re-runs on Sonnet."""
    tenant = (session.get("tenant_id") if isinstance(session, dict) else "")         or milestone.get("tenant_id") or (project or {}).get("tenant_id") or ""
    mid = str(milestone.get("id") or "")
    ms = dict(milestone)
    try:
        # The caller's milestone dict can predate an earlier attempt → merge the
        # fresh DB data (planning_rounds_total / plan_error / planner_tier).
        ms["data"] = {**(milestone.get("data") if isinstance(milestone.get("data"), dict) else {}),
                      **fresh_milestone_data(mid)}
        if retry_priority_active():
            elig, why = False, "retry"
        else:
            elig, why = eligibility(todo=todo, milestone=ms, session=session,
                                    sibling_branches=sibling_branches, tenant_id=tenant)
    except Exception as e:  # noqa: BLE001
        _log.warning("planner_tier_eligibility_failed", error=str(e)[:120])
        elig, why = False, f"eligibility_error:{type(e).__name__}"
    mark_planned(session, mid)
    tier = new_ctx(elig, why) if elig else _maybe_deepseek(new_ctx(elig, why), why, todo, ms, tenant)
    _log.info("planner_tier_decided", milestone=mid[:14], tier=tier["tier"], reason=why)
    _r1.shadow(todo=todo, milestone=ms, tenant_id=tenant, tier=tier, reason=why)  # R1 shadow log, never raises
    call = dict(kw, session=session, milestone=milestone, todo=todo, project=project,
                sibling_branches=sibling_branches)
    res: Optional[dict] = None
    try:
        res = await plan_fn(**call, _planner_tier=tier)
    except HaikuEscalation as he:
        _log.info("planner_tier_haiku_followup", milestone=mid[:14], reason=he.reason)
        escalate(tier, he.reason, session=session, milestone_id=mid)
    cheap_failed = (res is not None and tier.get("tier") in CHEAP_TIERS and not res.get("ok")
                    and not res.get("resumed") and (tier.get("tier") == TIER_HAIKU or tier.get("tried")))
    if res is None or cheap_failed:
        if res is not None and _session_cancelled(session):
            return res
        if tier.get("tier") in CHEAP_TIERS:
            _log.info("planner_tier_haiku_late_reject", milestone=mid[:14],
                      error=str((res or {}).get("error") or "")[:160])
            escalate(tier, "late_reject", session=session, milestone_id=mid)
        res = await plan_fn(**call, _planner_tier=tier)
    elif tier.get("tier") == TIER_HAIKU:
        persist_tier(mid, TIER_HAIKU, "")
    elif tier.get("tier") == TIER_DEEPSEEK_RETRY and tier.get("tried"):
        _ds.record_outcome(mid, tier.get("try_id") or "", "accepted", latency_s=float(tier.get("latency_s") or 0))
    return res


def _session_cancelled(session: Optional[dict]) -> bool:
    try:
        from v2.cancellation import get_session_state  # noqa: PLC0415
        return get_session_state((session or {}).get("id", "") or "").lower() in {
            "cancelled", "failed", "expired"}
    except Exception as e:  # noqa: BLE001
        _log.debug("planner_tier_cancel_check_failed", error=str(e)[:80])
        return False


__all__ = [
    "followup_pass", "cheap_first_try", "haiku_first_try", "haiku_max_files",
    "haiku_widen_pct", "CHEAP_TIERS", "TIER_DEEPSEEK_RETRY", "TIER_SONNET_AFTER_DEEPSEEK", "reanalysis_result", "run_tiered", "tier_scope",
    "DEFAULT_HAIKU_MODEL", "HaikuEscalation", "MAX_HAIKU_FILES", "TIER_HAIKU", "TIER_SONNET_DIRECT",
    "SUBMIT_ACK_TEXT", "TIER_SONNET_FALLBACK", "ctx_tags", "eligibility",
    "escalate", "haiku_first_enabled", "haiku_model", "haiku_pct", "haiku_tenants",
    "haiku_timeout_s", "judge_haiku_attempt", "keep_captured_plan", "make_file_exists", "mark_sticky",
    "fresh_milestone_data", "mark_planned", "new_ctx", "persist_tier", "retry_priority_active", "plan_obj_has_files", "should_end_on_submit", "tags",
]
