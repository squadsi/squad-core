"""api/goal_run_shots.py — the owner's link to an end-of-goal real-run screenshot.

GET /api/goal-run/shot/{run_id}/{name}?t=<hmac> streams goal-runs/<run_id>/<name> from the
build-sources bucket (EB role) or, failing that, from the shared volume
(/workspaces/goal_runs/<run_id>/shots/<name>). Capability token = HMAC(secret,
"goal-shot:<key>") — same secret family as the live page (SQ_STREAM_SECRET, else
INTERNAL_WA_SECRET); no secret -> every request refused (fail closed). The link outlives
S3 presigned URLs, which die with the instance-role session after a few hours.
"""
from __future__ import annotations

import asyncio
import hmac
import os

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

from observability.logging import get_logger

log = get_logger("goal_run_shots")

router = APIRouter()


def _load(key: str, run_id: str, name: str) -> bytes:
    from initiatives import goal_run  # noqa: PLC0415
    p = os.path.join(goal_run.runs_root(), run_id, "shots", name)
    with open(p, "rb") as f:
        return f.read()


@router.get("/api/goal-run/shot/{run_id}/{name}")
async def goal_run_shot(run_id: str, name: str, t: str = ""):
    from initiatives import goal_run  # noqa: PLC0415
    key = f"goal-runs/{run_id}/{name}"
    want = goal_run.shot_token(key)
    if not want or not t or not hmac.compare_digest(want, t):
        raise HTTPException(status_code=403, detail="invalid link")
    try:
        body = await asyncio.to_thread(_load, key, run_id, name)
    except OSError:
        raise HTTPException(status_code=404, detail="screenshot not found") from None
    return Response(content=body, media_type="image/png",
                    headers={"Cache-Control": "private, max-age=86400"})
