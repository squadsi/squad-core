"""shadow mode: run the single agent beside the staged pipeline, record only.

Never pushes, opens a PR or posts. One shadow at a time per process, a daily
spend cap, and the cost is booked to the platform tenant (never the customer's
spec total or cap).
"""
from __future__ import annotations

import asyncio
import os

from observability.logging import get_logger

from . import cli, core, workspace

_log = get_logger("squadcode.single_agent")
DAILY_CAP_USD = 15.0
_SEM = asyncio.Semaphore(1)
_TASKS: set = set()


def spent_last_24h() -> float:
    try:
        import db  # noqa: PLC0415
        row = db.fetch_one(
            "SELECT COALESCE(SUM((detail->>'cost_usd')::float), 0) AS usd FROM pipeline_events "
            "WHERE kind = 'single_agent' AND stage = 'single_agent_shadow' "
            "AND ts > now() - interval '24 hours'") or {}
        return float(row.get("usd") or 0.0)
    except Exception as e:  # noqa: BLE001 — unknown spend → treat as capped
        _log.warning("single_agent.spend_read_failed", error=str(e)[:160])
        return DAILY_CAP_USD


def record(spec: dict, tenant_id: str, stage: str, out: "core.Outcome | None", **extra) -> None:
    detail = dict(extra)
    if out is not None:
        detail.update({
            "cost_usd": round(out.cost_usd, 4), "turns": out.turns, "secs": round(out.secs, 1),
            "repaired": out.repaired, "failures_first": out.failures_first[:20],
            "failures_final": out.failures_final[:20], "hard_rule_actions": out.hard_rule_actions[:20],
            "files": {d: ns[:4000] for d, (ns, _) in out.diffs.items()},
            "diff": "\n".join(df for _, df in out.diffs.values())[:60000],
            "report": (out.report or "")[:4000], "error": out.error[:300],
            "todo_status": [{k: v.get(k) for k in ("id", "status", "evidence", "why")} for v in out.todo_status][:30],
            **({"tests": out.tests} if getattr(out, "tests", None) else {}),
        })
    try:
        from observability import pipeline_events  # noqa: PLC0415
        pipeline_events.record("single_agent", ok=bool(out and out.ok), tenant_id=tenant_id or None,
                               spec_id=(spec or {}).get("id") or None, stage=stage,
                               model=cli.MODEL, detail=detail)
    except Exception as e:  # noqa: BLE001
        _log.warning("single_agent.record_failed", error=str(e)[:160])
    if out is not None and out.cost_usd > 0:
        try:
            from cost import context as _cc  # noqa: PLC0415
            from cost.meter import charge  # noqa: PLC0415
            cents = max(1, int(round(out.cost_usd * 100)))
            if stage == "single_agent_shadow":   # internal experiment: never the customer's spend
                charge(tenant_id=_cc.platform_tenant_id(), kind="misc", model=cli.MODEL, stage=stage,
                       amount_cents=cents, metadata={"spec_id": (spec or {}).get("id", ""), "tenant_id": tenant_id})
            else:                                # on / report: the request's own execution cost
                charge(spec_id=(spec or {}).get("id") or None, tenant_id=tenant_id or None, kind="misc",
                       model=cli.MODEL, stage="execution", amount_cents=cents,
                       metadata={"single_agent": stage})
        except Exception as e:  # noqa: BLE001
            _log.warning("single_agent.charge_failed", error=str(e)[:160])


async def _run(spec: dict, todos: list, tenant_id: str, sp2) -> None:
    if _SEM.locked():
        record(spec, tenant_id, "single_agent_shadow", None, skipped="busy")
        return
    async with _SEM:
        if spent_last_24h() >= DAILY_CAP_USD:
            record(spec, tenant_id, "single_agent_shadow", None, skipped="daily_cap")
            return
        root = os.path.join(workspace.ROOT, "shadow", str(spec.get("id") or "x"))
        out = None
        try:
            creds = await asyncio.to_thread(cli.bedrock_env)
            projects = sp2._sp._load_projects_json("projects") or {}
            pids = workspace.project_ids_of(todos)
            repos = await workspace.prepare(root, pids, projects, sp2)
            from v2 import no_tests_guard  # noqa: PLC0415
            out = await core.execute(
                repos, request=str(spec.get("user_message") or ""), criteria=workspace.criteria_of(spec),
                tenant=workspace.tenant_name(tenant_id), root=root, creds=creds,
                size=cli.size_of(len(todos), len(pids), str((spec.get("analysis") or {}).get("size") or "")),
                lessons_block=_lessons(tenant_id, pids, spec),
                tests_asked=bool(no_tests_guard.decide_for(spec.get("id", ""), where="single_agent").get("asked")))
            record(spec, tenant_id, "single_agent_shadow", out)
        except Exception as e:  # noqa: BLE001 — shadow never affects the request
            _log.warning("single_agent.shadow_failed", error=f"{type(e).__name__}: {str(e)[:200]}")
            record(spec, tenant_id, "single_agent_shadow", out, error=f"{type(e).__name__}: {str(e)[:200]}")
        finally:
            workspace.remove(root)


def _lessons(tenant_id: str, pids: list, spec: dict) -> str:
    try:
        from v2 import lessons  # noqa: PLC0415
        return lessons.retrieve_block(tenant_id=tenant_id, project_ids=pids,
                                      query=str(spec.get("user_message") or "")[:4000])
    except Exception as e:  # noqa: BLE001
        _log.debug("single_agent.lessons_failed", error=type(e).__name__)
        return ""


def start(spec: dict, todos: list, tenant_id: str, sp2) -> None:
    """Fire-and-forget; the staged pipeline continues untouched."""
    t = asyncio.get_running_loop().create_task(_run(spec, todos, tenant_id, sp2))
    _TASKS.add(t)
    t.add_done_callback(_TASKS.discard)
