"""
routers/integrations.py — Integrations API endpoints.
  GET    /api/integrations
  DELETE /api/integrations/{platform}/{ext_key}
  POST   /api/integrations/jira/validate
  POST   /api/integrations/jira/connect
  POST   /api/integrations/jira/poll
  GET    /api/integrations/jira/seen
  POST   /api/integrations/linear/validate
  POST   /api/integrations/linear/connect
  POST   /api/integrations/sentry/validate
  POST   /api/integrations/sentry/connect
  POST   /api/integrations/google-drive/validate
  POST   /api/integrations/google-drive/connect
  POST   /api/integrations/figma/validate
  POST   /api/integrations/figma/connect
Extracted from api/admin.py — logic unchanged.
"""
import httpx
from fastapi import APIRouter, Depends
from pydantic import BaseModel

from audit.logger import INTEGRATION_ADDED
from audit.logger import log as audit_log
from proactive.jira_poller import get_seen_tickets
from proactive.jira_poller import poll_now as jira_poll_now
from routers.auth import verify_super_admin
from webhooks.connector import (
    jira_delete_webhook,
    jira_list_projects,
    jira_register_webhook,
    jira_validate,
    linear_delete_webhook,
    linear_list_teams,
    linear_register_webhook,
    linear_validate,
    sentry_delete_webhook,
    sentry_list_projects,
    sentry_register_webhook,
    sentry_validate,
)
from webhooks.integrations import get_all as get_integrations
from webhooks.integrations import remove_integration, set_integration

router = APIRouter()


@router.get("/api/integrations", dependencies=[Depends(verify_super_admin)])
def api_get_integrations():
    """Returns all integrations (without sensitive credentials)"""
    raw = get_integrations()
    safe = {}
    for platform, entries in raw.items():
        safe[platform] = {}
        for ext_key, info in entries.items():
            safe[platform][ext_key] = {
                "project_id":   info.get("project_id"),
                "webhook_id":   info.get("webhook_id", ""),
                "connected_at": info.get("connected_at", ""),
            }
    return safe


@router.delete("/api/integrations/{platform}/{ext_key}", dependencies=[Depends(verify_super_admin)])
async def api_disconnect(platform: str, ext_key: str):
    """Disconnects integration and deletes webhook from external platform"""
    if platform == "jira":
        await jira_delete_webhook(ext_key)
    elif platform == "linear":
        await linear_delete_webhook(ext_key)
    elif platform == "sentry":
        await sentry_delete_webhook(ext_key)
    ok = remove_integration(platform, ext_key)
    return {"ok": ok}


# ─── Jira ──────────────────────────────────────────────────────────
class JiraValidateBody(BaseModel):
    jira_url: str; email: str; token: str

@router.post("/api/integrations/jira/validate", dependencies=[Depends(verify_super_admin)])
async def api_jira_validate(body: JiraValidateBody):
    result = await jira_validate(body.jira_url, body.email, body.token)
    if not result["ok"]:
        return result
    projects = await jira_list_projects(body.jira_url, body.email, body.token)
    return {**result, "projects": projects}


class JiraConnectBody(BaseModel):
    jira_url: str; email: str; token: str
    jira_project_key: str; sq_project_id: str

@router.post("/api/integrations/jira/connect", dependencies=[Depends(verify_super_admin)])
async def api_jira_connect(body: JiraConnectBody):
    result = await jira_register_webhook(
        body.jira_url, body.email, body.token,
        body.jira_project_key, body.sq_project_id
    )
    if result.get("ok"):
        audit_log(INTEGRATION_ADDED, project_id=body.sq_project_id,
                  actor="admin", channel="jira",
                  details={"ext_key": body.jira_project_key})
    return result


@router.post("/api/integrations/jira/poll", dependencies=[Depends(verify_super_admin)])
async def api_jira_poll_now():
    """Trigger immediate Jira poll (manual / test)."""
    return await jira_poll_now()


@router.get("/api/integrations/jira/seen", dependencies=[Depends(verify_super_admin)])
def api_jira_seen(limit: int = 50):
    """List recently seen/processed Jira tickets."""
    return {"tickets": get_seen_tickets(limit)}


# ─── Linear ────────────────────────────────────────────────────────
class LinearValidateBody(BaseModel):
    api_key: str

@router.post("/api/integrations/linear/validate", dependencies=[Depends(verify_super_admin)])
async def api_linear_validate(body: LinearValidateBody):
    result = await linear_validate(body.api_key)
    if not result["ok"]:
        return result
    teams = await linear_list_teams(body.api_key)
    return {**result, "teams": teams}


class LinearConnectBody(BaseModel):
    api_key: str; team_id: str; team_key: str; sq_project_id: str

@router.post("/api/integrations/linear/connect", dependencies=[Depends(verify_super_admin)])
async def api_linear_connect(body: LinearConnectBody):
    return await linear_register_webhook(
        body.api_key, body.team_id, body.team_key, body.sq_project_id
    )


# ─── Sentry ────────────────────────────────────────────────────────
class SentryValidateBody(BaseModel):
    auth_token: str; org_slug: str

@router.post("/api/integrations/sentry/validate", dependencies=[Depends(verify_super_admin)])
async def api_sentry_validate(body: SentryValidateBody):
    result = await sentry_validate(body.auth_token, body.org_slug)
    if not result["ok"]:
        return result
    projects = await sentry_list_projects(body.auth_token, body.org_slug)
    return {**result, "projects": projects}


class SentryConnectBody(BaseModel):
    auth_token: str; org_slug: str
    sentry_project_slug: str; sq_project_id: str

@router.post("/api/integrations/sentry/connect", dependencies=[Depends(verify_super_admin)])
async def api_sentry_connect(body: SentryConnectBody):
    return await sentry_register_webhook(
        body.auth_token, body.org_slug,
        body.sentry_project_slug, body.sq_project_id
    )


# ─── Google Drive ───────────────────────────────────────────────────
class GoogleDriveValidateBody(BaseModel):
    api_key: str

@router.post("/api/integrations/google-drive/validate", dependencies=[Depends(verify_super_admin)])
async def api_google_drive_validate(body: GoogleDriveValidateBody):
    """Validate a Google Drive API key by making a test Drive API call."""
    if not body.api_key or not body.api_key.strip():
        return {"ok": False, "error": "API key is required"}
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                "https://www.googleapis.com/drive/v3/files",
                params={"key": body.api_key, "pageSize": "1"},
            )
        if resp.status_code == 200:
            return {"ok": True, "message": "Google Drive API key is valid"}
        if resp.status_code == 400:
            return {"ok": False, "error": "Invalid API key format"}
        if resp.status_code == 403:
            err = resp.json().get("error", {}).get("message", "")
            if "not been used" in err or "disabled" in err:
                return {"ok": False, "error": "Drive API is not enabled. Enable it at Google Cloud Console → APIs & Services → Google Drive API"}
            return {"ok": False, "error": "API key does not have Drive API access"}
        return {"ok": False, "error": f"Drive API returned HTTP {resp.status_code}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


class GoogleDriveConnectBody(BaseModel):
    api_key: str

@router.post("/api/integrations/google-drive/connect", dependencies=[Depends(verify_super_admin)])
async def api_google_drive_connect(body: GoogleDriveConnectBody):
    """Save the Google Drive API key so agents can use it."""
    if not body.api_key or not body.api_key.strip():
        return {"ok": False, "error": "API key is required"}
    set_integration(
        platform="google_drive",
        external_key="default",
        project_id="*",
        secret=body.api_key,
        extra={"api_key": body.api_key},
    )
    audit_log(INTEGRATION_ADDED, project_id="*", actor="admin",
              channel="google_drive", details={"ext_key": "default"})
    return {"ok": True, "message": "Google Drive connected"}


# ═══════════════════════════════════════════════════════════════════
# Figma
# ═══════════════════════════════════════════════════════════════════

class FigmaValidateBody(BaseModel):
    api_key: str

@router.post("/api/integrations/figma/validate", dependencies=[Depends(verify_super_admin)])
async def api_figma_validate(body: FigmaValidateBody):
    """Validate a Figma Personal Access Token."""
    if not body.api_key or not body.api_key.strip():
        return {"ok": False, "error": "API token is required"}
    from integrations.figma import validate_token
    return await validate_token(body.api_key.strip())


class FigmaConnectBody(BaseModel):
    api_key: str

@router.post("/api/integrations/figma/connect", dependencies=[Depends(verify_super_admin)])
async def api_figma_connect(body: FigmaConnectBody):
    """Save the Figma API token so agents can fetch designs."""
    if not body.api_key or not body.api_key.strip():
        return {"ok": False, "error": "API token is required"}
    set_integration(
        platform="figma",
        external_key="default",
        project_id="*",
        secret=body.api_key.strip(),
        extra={"api_key": body.api_key.strip()},
    )
    audit_log(INTEGRATION_ADDED, project_id="*", actor="admin",
              channel="figma", details={"ext_key": "default"})
    return {"ok": True, "message": "Figma connected"}
