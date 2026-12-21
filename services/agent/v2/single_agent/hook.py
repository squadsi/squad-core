"""The ONE entry point the staged pipeline calls (run_per_todo_pipeline_serial_v2).

Returns True when this module handled the request (the staged driver must not
run), False to continue with the staged pipeline unchanged. Never raises.
"""
from __future__ import annotations

from observability.logging import get_logger

_log = get_logger("squadcode.single_agent")


async def take_over(*, session: dict, spec: dict, approved_todos: list, wa_send, sp2) -> bool:
    tenant_id = session.get("tenant_id", "") or ""
    try:
        from . import report  # noqa: PLC0415
        if report.is_report_request(spec, approved_todos):
            if await report.run(session=session, spec=spec, todos=approved_todos, wa_send=wa_send, sp2=sp2):
                return True
    except Exception as e:  # noqa: BLE001 — the staged pipeline is always the fallback
        _log.warning("single_agent.hook_failed", error=f"{type(e).__name__}: {str(e)[:300]}")
    return False
