"""
api/admin_stage_presets.py — named stage-model presets.

Mounted at /api/admin/stage-presets/*. A preset is a NAMED snapshot of the
whole stage_model_config; applying one re-points EVERY stage at once (fast model
A/B testing) instead of editing each (stage, priority) by hand. Engine +
safety (atomic apply, auto-backup to '__previous', validation, auto
provider_id) live in v2/stage_presets.py.

Typical flow:
  1. tune stages via /api/admin/stage-models/*
  2. POST /api/admin/stage-presets/deep/save      → snapshot it as "deep"
  3. POST /api/admin/stage-presets/deep/apply     → flip every stage to "deep"
  4. POST /api/admin/stage-presets/__previous/apply → one-click revert
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from api.admin import verify_super_admin
from api.model_provider_field import require_provider
from api.ops_audit import audited
from v2 import stage_presets as P

router = APIRouter(prefix="/api/admin/stage-presets", tags=["admin-stage-presets"])


@router.get("", dependencies=[Depends(verify_super_admin)])
def list_presets() -> list[dict[str, Any]]:
    """All saved presets (name, row/stage counts, last updated)."""
    return P.list_presets()


@router.get("/{name}/diff", dependencies=[Depends(verify_super_admin)])
def preview_diff(name: str) -> dict[str, Any]:
    """Preview what applying this preset would change vs the live config —
    without changing anything."""
    from v2 import stage_models as sm
    rows = P.get_preset(name)
    if not rows:
        raise HTTPException(status_code=404, detail=f"preset {name!r} not found")
    return P.diff(sm.list_all(), rows)


@router.get("/{name}", dependencies=[Depends(verify_super_admin)])
def get_preset(name: str) -> list[dict[str, Any]]:
    """All rows of one preset (stage, priority, model_id, …)."""
    return P.get_preset(name)


@router.post("/{name}/save", dependencies=[Depends(verify_super_admin), Depends(audited("models.preset_save"))])
def save_preset(name: str) -> dict[str, Any]:
    """Snapshot the CURRENT stage_model_config into preset `name` (replaces any
    existing rows under that name)."""
    res = P.save_preset(name)
    if res.get("error"):
        raise HTTPException(status_code=400, detail=res["error"])
    return res


@router.post("/{name}/apply", dependencies=[Depends(verify_super_admin), Depends(audited("models.preset_apply"))])
def apply_preset(name: str) -> dict[str, Any]:
    """Atomically re-point every stage at preset `name`. The current config is
    auto-backed-up to '__previous' first — revert with
    POST /api/admin/stage-presets/__previous/apply."""
    res = P.apply_preset(name)
    if res.get("error"):
        raise HTTPException(status_code=400, detail=res)
    return res


class PresetRowIn(BaseModel):
    stage: str = Field(..., description="one of the pipeline stages")
    priority: int = Field(..., ge=1, le=10)
    model_id: str = Field(..., description="e.g. 'us.anthropic.claude-sonnet-4-6'")
    provider: str | None = Field(
        default=None, description="required: e.g. 'openai', 'anthropic', 'ollama', 'bedrock' (no default)")
    provider_id: str | None = Field(
        default=None, description="optional; auto-derived from model_id if unset")
    enabled: bool = Field(default=True)
    notes: str | None = None


@router.put("/{name}", dependencies=[Depends(verify_super_admin), Depends(audited("models.preset_put"))])
def set_preset(name: str, rows: list[PresetRowIn]) -> dict[str, Any]:
    """Author a preset DIRECTLY from supplied rows — build e.g. 'deep' by hand
    WITHOUT changing the live config first. Replaces the named preset."""
    for i, r in enumerate(rows):
        r.provider = require_provider(r.provider, where=f"rows[{i}].provider")
    payload = [
        (r.model_dump() if hasattr(r, "model_dump") else r.dict())
        for r in rows
    ]
    res = P.set_preset_rows(name, payload)
    if res.get("error"):
        raise HTTPException(status_code=400, detail=res)
    return res


@router.delete("/{name}", dependencies=[Depends(verify_super_admin), Depends(audited("models.preset_delete"))])
def delete_preset(name: str) -> dict[str, Any]:
    res = P.delete_preset(name)
    if res.get("error"):
        raise HTTPException(status_code=400, detail=res["error"])
    return res
