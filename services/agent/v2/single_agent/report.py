"""Report-first requests: a read-only findings report in the request's thread.

Used for every tenant when intake-report-first is on (independent of
single-agent-exec): the owner asked for findings first and approves any
implementation later, so Squad answers with the report and opens no PR.
"""
from __future__ import annotations

import asyncio
import os

from observability.logging import get_logger

from . import cli, core, shadow, workspace

_log = get_logger("squadcode.single_agent")
MAX_CHARS = 3500


def is_report_request(spec: dict, todos: list) -> bool:
    from v2 import report_first  # noqa: PLC0415
    if not report_first.on():
        return False
    if any((t.get("data") or {}).get("report_only") for t in todos or []):
        return True
    return report_first.detect(str((spec or {}).get("user_message") or ""))


def _clip(text: str) -> str:
    t = (text or "").strip()
    return t if len(t) <= MAX_CHARS else t[:MAX_CHARS].rsplit("\n", 1)[0] + "\n…"


async def run(*, session: dict, spec: dict, todos: list, wa_send, sp2) -> bool:
    """True = report sent and the request closed; False = fall back to the staged path."""
    from v2.orchestration import session_manager  # noqa: PLC0415
    from v2.spec import list_milestones_for_todo, update_milestone_status, update_spec  # noqa: PLC0415
    tenant_id = session.get("tenant_id", "") or ""
    root = os.path.join(workspace.ROOT, "report", str(spec.get("id") or "x"))
    out = None
    try:
        creds = await asyncio.to_thread(cli.bedrock_env)
        projects = sp2._sp._load_projects_json("projects") or {}
        pids = workspace.project_ids_of(todos)
        repos = await workspace.prepare(root, pids, projects, sp2)
        out = await core.execute(
            repos, request=str(spec.get("user_message") or ""), criteria=workspace.criteria_of(spec),
            tenant=workspace.tenant_name(tenant_id), root=root, creds=creds, size="M",
            lessons_block=shadow._lessons(tenant_id, pids, spec), report_only=True)
    except Exception as e:  # noqa: BLE001 — no report → the staged path runs the report step
        _log.warning("single_agent.report_failed", error=f"{type(e).__name__}: {str(e)[:200]}")
        return False
    finally:
        workspace.remove(root)
    shadow.record(spec, tenant_id, "single_agent_report", out)
    if not (out and out.ok and (out.report or "").strip()):
        return False
    phone = session.get("phone") or ""
    await sp2._safe_send(wa_send, phone, _clip(out.report), session.get("channel", "web") or "web",
                         session.get("chat_id", phone) or phone)
    for t in todos:
        for m in list_milestones_for_todo(t["id"]) or []:
            update_milestone_status(m["id"], "complete", no_diff=True, no_diff_reason="report only (owner approves first)")
    update_spec(spec.get("id", ""), state="completed")
    session_manager.update(session["id"], state=sp2._sp.STATE_COMPLETED)
    return True
