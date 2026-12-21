"""
routers/webhooks.py — Webhook endpoints.
  /webhook/github   /webhook/sentry   /webhook/linear   /webhook/jira   /webhook/errors
Extracted from api/admin.py — logic unchanged.
"""
import asyncio
import os

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel

from audit.logger import WEBHOOK_RECEIVED
from audit.logger import log as audit_log
from proactive.monitor import handle_error_report
from webhooks.github import (
    handle_check_run,
    handle_deployment_status,
    handle_issue_comment,
    handle_pull_request,
    handle_push,
    handle_workflow_run,
    verify_signature,
)
from webhooks.integrations import resolve_project
from webhooks.jira import parse_jira_payload, verify_jira_signature
from webhooks.linear import parse_linear_payload, verify_linear_signature
from webhooks.sentry import parse_sentry_payload, verify_sentry_signature

router = APIRouter()

# ── GitHub Webhook ────────────────────────────────────────────────────
@router.post("/webhook/github")
async def github_webhook(request: Request):
    body      = await request.body()
    signature = request.headers.get("X-Hub-Signature-256", "")
    event     = request.headers.get("X-GitHub-Event", "")

    if not verify_signature(body, signature):
        raise HTTPException(status_code=401, detail="Invalid signature")

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    if   event == "push":               await handle_push(payload)
    elif event == "pull_request":       await handle_pull_request(payload)
    elif event == "check_run":          await handle_check_run(payload)
    elif event == "workflow_run":       await handle_workflow_run(payload)
    elif event == "deployment_status":  await handle_deployment_status(payload)
    elif event == "issue_comment":      await handle_issue_comment(payload)

    return {"ok": True, "event": event}


# ── Sentry Webhook ────────────────────────────────────────────────────
@router.post("/webhook/sentry")
async def sentry_webhook(request: Request):
    body      = await request.body()
    signature = request.headers.get("sentry-hook-signature", "")

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    sentry_project = (
        payload.get("project")
        or payload.get("data", {}).get("event", {}).get("project", "")
        or "unknown"
    )

    project_id, secret = resolve_project("sentry", sentry_project)
    if not project_id:
        return {"ok": True, "message": f"project '{sentry_project}' not mapped"}

    if not verify_sentry_signature(body, signature, secret or ""):
        raise HTTPException(status_code=401, detail="Invalid signature")

    parsed = parse_sentry_payload(payload)
    if not parsed:
        return {"ok": True, "message": "event ignored"}

    audit_log(WEBHOOK_RECEIVED, project_id=project_id, actor="sentry",
              channel="sentry", details={"title": parsed["title"][:200]})
    asyncio.create_task(handle_error_report(
        project_id=project_id,
        error_title=parsed["title"],
        error_message=parsed["message"],
        stack_trace=parsed["stack_trace"],
        source="sentry",
    ))
    return {"ok": True, "project_id": project_id, "title": parsed["title"]}


# ── Linear Webhook ────────────────────────────────────────────────────
@router.post("/webhook/linear")
async def linear_webhook(request: Request):
    body      = await request.body()
    signature = request.headers.get("linear-signature", "")

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    parsed = parse_linear_payload(payload)
    if not parsed:
        return {"ok": True, "message": "event ignored"}

    ext_key = parsed["project_key"]
    project_id, secret = resolve_project("linear", ext_key)
    if not project_id:
        return {"ok": True, "message": f"team '{ext_key}' not mapped"}

    if not verify_linear_signature(body, signature, secret or ""):
        raise HTTPException(status_code=401, detail="Invalid signature")

    audit_log(WEBHOOK_RECEIVED, project_id=project_id, actor="linear",
              channel="linear", details={"title": parsed["title"][:200]})
    asyncio.create_task(handle_error_report(
        project_id=project_id,
        error_title=parsed["title"],
        error_message=parsed["message"],
        stack_trace="",
        source="linear",
    ))
    return {"ok": True, "project_id": project_id, "title": parsed["title"]}


# ── Jira Webhook ──────────────────────────────────────────────────────
@router.post("/webhook/jira")
async def jira_webhook(request: Request):
    body      = await request.body()
    signature = request.headers.get("x-hub-signature", "")

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    parsed = parse_jira_payload(payload)
    if not parsed:
        return {"ok": True, "message": "event ignored"}

    ext_key = parsed["project_key"]
    project_id, secret = resolve_project("jira", ext_key)
    if not project_id:
        return {"ok": True, "message": f"project key '{ext_key}' not mapped"}

    if not verify_jira_signature(body, signature, secret or ""):
        raise HTTPException(status_code=401, detail="Invalid signature")

    audit_log(WEBHOOK_RECEIVED, project_id=project_id, actor="jira",
              channel="jira", details={"title": parsed["title"][:200]})
    asyncio.create_task(handle_error_report(
        project_id=project_id,
        error_title=parsed["title"],
        error_message=parsed["message"],
        stack_trace="",
        source="jira",
    ))
    return {"ok": True, "project_id": project_id, "title": parsed["title"]}


# ── Generic Error Webhook ─────────────────────────────────────────────
class SentryAlert(BaseModel):
    project_slug: str
    title:        str
    message:      str = ""
    stack_trace:  str = ""
    source:       str = "sentry"

@router.post("/webhook/errors")
async def error_webhook(alert: SentryAlert, x_squadcode_token: str = Header(...)):
    """Generic error monitoring webhook (Sentry/Datadog/etc.)"""
    # 2026-11-09: a service token with scope webhook/super_admin
    # (security/admin_credentials); the static ADMIN_WEB_TOKEN only while
    # SQ_DISABLE_STATIC_ADMIN_TOKEN=off.
    from security.admin_credentials import service_principal, static_token_ok
    if not (service_principal(x_squadcode_token, None, need="webhook")
            or static_token_ok(x_squadcode_token, where="error_webhook")):
        raise HTTPException(status_code=401, detail="Unauthorized")

    asyncio.create_task(handle_error_report(
        project_id=alert.project_slug,
        error_title=alert.title,
        error_message=alert.message,
        stack_trace=alert.stack_trace,
        source=alert.source,
    ))
    return {"ok": True, "message": "Error received — proactive AI triggered"}
