"""GET /api/channels/outbox - the web channel's live feed (admin only)."""
from __future__ import annotations

from fastapi import APIRouter, Depends

from api.admin import verify_admin_token
from channels.registry import enabled_adapters

router = APIRouter(prefix="/api/channels", tags=["channels"])


@router.get("/outbox", dependencies=[Depends(verify_admin_token)])
async def outbox(to: str | None = None, since: float = 0.0, limit: int = 100):
    web = next((a for a in enabled_adapters() if a.name == "web"), None)
    items = web.list(to=to, since=since, limit=min(max(limit, 1), 500)) if web else []
    return {"adapters": [a.name for a in enabled_adapters()], "messages": items}


@router.get("/adapters", dependencies=[Depends(verify_admin_token)])
async def adapters():
    return {"adapters": [{"name": a.name, "mirror": a.mirror} for a in enabled_adapters()]}
