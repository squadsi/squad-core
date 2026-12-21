"""api/chat_cli.py — the operator's chat over HTTP (`squad chat`, `squad run`).

  POST /api/setup/operator   {email, name?}        create the first operator (admin token)
  GET  /api/chat/whoami                            the operator this token acts as
  POST /api/chat/send        {text, repos?: [..]}  one message into the engine
  GET  /api/chat/messages?since=<ts>               what the engine said (web outbox)
  POST /api/chat/click       {action_id, key, text?}  answer a card (same checks as any click)

Auth: the admin token (X-Admin-Token / Bearer — static ADMIN_WEB_TOKEN or a
service token from `python -m tools.first_run admin-token`). The operator is
X-Squad-Operator (e-mail) or SQ_OPERATOR_EMAIL or the tenant's first owner.
Messages travel on the built-in "web" channel with the operator's
conversation key (web:<user id>).
"""
from __future__ import annotations

import os

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from api.admin import verify_admin_token
from observability.logging import get_logger

_log = get_logger("api.chat_cli")

router = APIRouter(tags=["chat-cli"])


class OperatorIn(BaseModel):
    email: str
    name: str = ""


class SendIn(BaseModel):
    text: str = Field(..., min_length=1, max_length=20000)
    repos: list[str] = Field(default_factory=list)
    session_id: str = ""


class ClickIn(BaseModel):
    action_id: str
    key: str
    text: str = ""


def _operator(request: Request) -> dict:
    import operators

    email = (request.headers.get("x-squad-operator") or os.getenv("SQ_OPERATOR_EMAIL") or "").strip()
    try:
        op = operators.get_operator(email)
    except Exception as e:  # noqa: BLE001
        _log.warning("chat_cli.operator_lookup_failed", error=type(e).__name__)
        raise HTTPException(status_code=503, detail="database not reachable") from e
    if not op:
        raise HTTPException(status_code=409, detail="no operator yet — run: squad admin create --email you@example.com")
    return op


@router.post("/api/setup/operator", dependencies=[Depends(verify_admin_token)])
async def create_operator(body: OperatorIn):
    import operators

    try:
        user, created = operators.ensure_operator(body.email, body.name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {"created": created, "user_id": user["id"], "tenant_id": user["tenant_id"],
            "email": user.get("email"), "role": user.get("role"),
            "conversation": operators.conversation_key(user["id"])}


@router.get("/api/chat/whoami", dependencies=[Depends(verify_admin_token)])
async def whoami(request: Request):
    import operators

    op = _operator(request)
    return {"user_id": op["id"], "tenant_id": op["tenant_id"], "email": op.get("email"),
            "role": op.get("role"), "conversation": operators.conversation_key(op["id"])}


@router.post("/api/chat/send", dependencies=[Depends(verify_admin_token)])
async def send(body: SendIn, request: Request):
    import operators
    from channels import inbound

    op = _operator(request)
    text = body.text.strip()
    if body.repos:
        text = "Repos: " + ", ".join(r.strip() for r in body.repos if r.strip()) + "\n\n" + text
    key = operators.conversation_key(op["id"])
    try:
        out = await inbound.submit(sender=key, text=text, channel="web", chat_id=key,
                                   tenant_id=op["tenant_id"], session_id=body.session_id)
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    reply = (out or {}).get("reply") if isinstance(out, dict) else None
    return {"reply": reply, "conversation": key}


@router.get("/api/chat/messages", dependencies=[Depends(verify_admin_token)])
async def messages(request: Request, since: float = 0.0, limit: int = 200):
    import operators
    from channels.registry import enabled_adapters

    op = _operator(request)
    key = operators.conversation_key(op["id"])
    web = next((a for a in enabled_adapters() if a.name == "web"), None)
    items = []
    if web is not None:
        for to in (key, op["id"]):
            items += web.list(to=to, since=since, limit=min(max(limit, 1), 500))
    items.sort(key=lambda m: m.get("created_at") or 0)
    return {"conversation": key, "messages": items}


@router.post("/api/chat/click", dependencies=[Depends(verify_admin_token)])
async def click(body: ClickIn, request: Request):
    import operators
    from chat import actions

    op = _operator(request)
    key = operators.conversation_key(op["id"])
    res = await actions.click(tenant_id=op["tenant_id"], user_id=op["id"], action_id=body.action_id,
                              key=body.key, channel="web", chat_id=key, channel_user_id=key)
    reply = getattr(res, "reply", "") or ""
    if body.text and getattr(res, "state", "") == "pending_text":
        from channels import inbound

        out = await inbound.submit(sender=key, text=body.text, channel="web", chat_id=key, tenant_id=op["tenant_id"])
        reply = "\n".join(x for x in (reply, (out or {}).get("reply") or "") if x)
    return {"ok": bool(getattr(res, "ok", False)), "state": getattr(res, "state", ""), "reply": reply}
