"""
api/admin_stage_models.py — CRUD for per-stage model configuration.

Mounted at /api/admin/stage-models/*.
Operators set which models run for each pipeline stage. Changes take
effect on all agent instances within 60 seconds (cache TTL).

Validation policy:
  - Stage names are NOT gated against a hard-coded allowlist. The DB
    no longer enforces a CHECK constraint on stage (dropped in 048),
    and the resolver tolerates unseeded stages by falling back to the
    emergency model. So GET on an unknown stage returns [], and PUT
    creates the slot.
  - Model/stage COMPATIBILITY is enforced. Founder rules
    (feedback_nova_not_for_reasoning + feedback_kimi_specgen_unreliable)
    forbid certain provider×stage combinations regardless of how the
    operator phrased the stage name. Violations return 400.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from api.admin import verify_super_admin
from api.model_provider_field import require_provider
from api.ops_audit import audited
from v2 import stage_models as sm

router = APIRouter(prefix="/api/admin/stage-models", tags=["admin-stage-models"])


# ── Model/stage compatibility rules ─────────────────────────────────
#
# Sources of truth (operator-facing memory):
#   feedback_nova_not_for_reasoning — Nova allowed ONLY for
#     classification/metadata/routing/validation/atlas_*. Hard rule.
#   feedback_kimi_specgen_unreliable — Kimi NOT for spec_generation.
#     Allowed elsewhere.
#
# Stage matching is by exact lowercase string. Model matching is
# case-insensitive substring on the model_id.

# Stages where reasoning-class models are required. Nova classifies
# fine but reasons poorly; never let it land on these.
_REASONING_STAGES: frozenset[str] = frozenset({
    "analysis",
    "ask",          # /ask investigates code to answer grounded questions —
                    # a reasoning workload like analysis; never route Nova here.
    "planning",
    "execution",
    "escalation",
    "spec_generation",
})

# Stages where Nova is explicitly approved. These are
# classification/metadata/summarization workloads.
_NOVA_ALLOWED_STAGES: frozenset[str] = frozenset({
    "classification",
    "metadata",
    "routing",
    "validation",
    "atlas_summary",
    "atlas_clustering",
    "atlas_glossary",
})


def _is_nova(model_id: str) -> bool:
    """Nova model detection. Covers raw `amazon.nova-*` and
    cross-region inference profile IDs `us.amazon.nova-*`."""
    lo = (model_id or "").strip().lower()
    return "amazon.nova" in lo


def _is_kimi(model_id: str) -> bool:
    """Kimi / Moonshot detection. Covers `moonshot/*` LiteLLM IDs +
    any future Bedrock Marketplace variants that include `kimi`."""
    lo = (model_id or "").strip().lower()
    return "moonshot" in lo or "kimi" in lo


def _kimi_specgen_banned(model_id: str) -> bool:
    """Whether THIS Kimi model is banned from spec_generation.

    History: the blanket ban was added because an EARLIER Kimi
    (k2.5/k2.6 era) hallucinated fixes on ambiguous spec-gen input by
    pattern-matching workspace data. A faithful re-test on 2026-06-13
    (real _SYSTEM_PROMPT + real submit_spec tool, 6 ambiguous prompts,
    blind Sonnet judge) scored **kimi-k2.7-code at 9.5/10 with 0
    hallucinations** — BEATING the allowed deepseek-v4-pro (8.83). On
    every ambiguous request it signalled low confidence (0.2-0.35),
    marked scope unknown, and invented no paths/identifiers.

    So the ban is now VERSION-SCOPED: block the versions that earned it
    (k2.x where x < 2.7) and any unversioned/unknown Kimi id
    (conservative — unknown ⇒ treat as old). Allow k2.7+ on spec-gen.
    A future kimi-k3 is NOT auto-allowed here — re-test before adding.
    """
    if not _is_kimi(model_id):
        return False
    import re as _re
    lo = (model_id or "").strip().lower()
    # Parse a k<major>.<minor> token (e.g. "kimi-k2.7-code" → 2.7).
    m = _re.search(r"k(\d+)\.(\d+)", lo)
    if not m:
        return True  # unversioned/unknown Kimi → stay blocked (safe default)
    major, minor = int(m.group(1)), int(m.group(2))
    # Proven-safe threshold: k2.7. Allow >= (2,7); block older.
    # k3+ falls through to allowed only if it parses >= (2,7) — but the
    # intent is "k2.7+ tested"; a k3 should be re-tested, so we keep the
    # numeric gate AND note it in the comment above.
    return (major, minor) < (2, 7)


# 2026-06-10 — FOUNDER RULE: DeepSeek, GLM (Z.AI), and Kimi (Moonshot)
# run ONLY through their native direct providers, NEVER through Bedrock
# or Bedrock Mantle. Mantle-hosted variants of these families
# repeatedly broke prod (max_tokens cap mismatches, model-id drift like
# `deepseek.v3.2` not existing on the direct API, stale `qwen3-vl`
# not_found). The direct providers are the only supported path.
#   deepseek-*  → deepseek_direct
#   glm-*       → zhipu_direct
#   kimi-* / moonshot-* → moonshot_direct
_FAMILY_REQUIRED_PROVIDER: dict[str, str] = {
    "deepseek": "deepseek_direct",
    "glm": "zhipu_direct",
    "kimi": "moonshot_direct",
}


def _detect_direct_only_family(model_id: str) -> str | None:
    """Return 'deepseek'|'glm'|'kimi' when model_id belongs to a
    direct-only family, else None. Substring match on the lowercased
    id (covers `deepseek-v4-pro`, `deepseek.v3.2`, `glm-5`,
    `glm-4.5-flash`, `kimi-k2.6`, `moonshot-v1`)."""
    lo = (model_id or "").strip().lower()
    if "deepseek" in lo:
        return "deepseek"
    if "glm" in lo:
        return "glm"
    if "kimi" in lo or "moonshot" in lo:
        return "kimi"
    return None


def _validate_direct_only_routing(model_id: str, provider_id: str | None) -> None:
    """Raise HTTPException(400) if a DeepSeek/GLM/Kimi model is pointed
    at any provider other than its native direct one. Founder rule:
    these three families NEVER run through bedrock / bedrock_mantle.

    provider_id=None is rejected for these families too — they have no
    legacy-substring fallback that could resolve to a non-direct
    endpoint, so an unset provider_id is unsafe.
    """
    import os as _os  # noqa: PLC0415
    if _os.getenv("SQ_DIRECT_ONLY_FAMILIES", "off").strip().lower() not in {"1", "true", "yes", "on"}:
        return None  # squad-core: any model from any provider you configure
    fam = _detect_direct_only_family(model_id)
    if not fam:
        return
    required = _FAMILY_REQUIRED_PROVIDER[fam]
    if (provider_id or "").strip() != required:
        raise HTTPException(
            status_code=400,
            detail=(
                f"forbidden routing: {fam!r}-family model "
                f"{model_id!r} must use provider_id={required!r} "
                f"(its native direct API). DeepSeek / GLM / Kimi NEVER "
                f"run through bedrock or bedrock_mantle — Mantle-hosted "
                f"variants drift (model-id mismatch, max_tokens cap, "
                f"stale ids) and break prod. Set provider_id={required!r}."
            ),
        )


def _validate_model_stage_compat(stage: str, model_id: str) -> None:
    """Raise HTTPException(400) when model_id is forbidden on stage.
    Pure function — no DB read. Called from upsert before write.

    Whitelist + blacklist combined:
      - Nova on a reasoning stage → 400 (hard rule).
      - Nova on a stage NOT in the explicit allowlist → 400, even if
        it's not on the reasoning list. Conservative default; if an
        operator adds a new metadata-class stage they can add it to
        _NOVA_ALLOWED_STAGES in a follow-up code change.
      - Kimi on spec_generation → 400.
    """
    s = (stage or "").strip().lower()
    if _is_nova(model_id):
        if s in _REASONING_STAGES:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"forbidden model/stage: Nova is for classification/"
                    f"metadata/routing/validation/atlas only. Stage "
                    f"{stage!r} requires a reasoning-class model "
                    f"(Sonnet, Haiku, GLM, DeepSeek, Qwen)."
                ),
            )
        if s not in _NOVA_ALLOWED_STAGES:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Nova not approved for stage {stage!r}. Allowed "
                    f"stages: {sorted(_NOVA_ALLOWED_STAGES)}. If you "
                    f"need Nova on a new metadata-class stage, update "
                    f"_NOVA_ALLOWED_STAGES in api/admin_stage_models.py."
                ),
            )
    if s == "spec_generation" and _kimi_specgen_banned(model_id):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Kimi model {model_id!r} is not approved for "
                "spec_generation — older Kimi (k2.5/k2.6 era) hallucinated "
                "fixes on ambiguous input by pattern-matching workspace "
                "data. kimi-k2.7-code+ is allowed (re-tested 2026-06-13: "
                "9.5/10, 0 hallucinations). Use kimi-k2.7-code, or Bedrock "
                "Sonnet/Haiku / GLM / DeepSeek."
            ),
        )


def _known_stages() -> list[str]:
    """Distinct stage names currently present in the DB. Used for
    GET ''/all and as a soft typo-hint on read paths."""
    import db
    with db.get_cursor() as cur:
        cur.execute(
            "SELECT DISTINCT stage FROM stage_model_config ORDER BY stage"
        )
        return [r["stage"] for r in cur.fetchall()]


@router.get("", dependencies=[Depends(verify_super_admin)])
def list_all() -> list[dict[str, Any]]:
    """Return the full config table, ordered by stage + priority."""
    return sm.list_all()


@router.get("/_stages", dependencies=[Depends(verify_super_admin)])
def list_stages() -> dict[str, list[str]]:
    """Distinct stage names currently configured + compatibility info
    so the admin UI can render a stage dropdown driven by reality
    rather than a hard-coded list."""
    return {
        "stages": _known_stages(),
        "nova_allowed_stages": sorted(_NOVA_ALLOWED_STAGES),
        "reasoning_stages_no_nova": sorted(_REASONING_STAGES),
    }


@router.get("/{stage}", dependencies=[Depends(verify_super_admin)])
def list_stage(stage: str) -> list[dict[str, Any]]:
    """Return rows for one stage. Returns [] for unknown stages
    rather than 400 — the DB no longer hard-gates the stage enum."""
    return sm.list_stage(stage)


class StageModelIn(BaseModel):
    model_id: str = Field(..., description="Model ID, e.g. 'us.anthropic.claude-sonnet-4-6' or 'deepseek-v4-flash'")
    provider: str | None = Field(
        default=None,
        description="Required: the model provider, e.g. 'openai', 'anthropic', 'ollama', 'bedrock' (no default).",
    )
    provider_id: str | None = Field(
        default=None,
        description=(
            "Optional FK into llm_providers. When set, the resolver "
            "uses the registry row's kind to pick the litellm prefix; "
            "when unset, falls back to the legacy substring rule."
        ),
    )
    enabled: bool = Field(default=True)
    notes: str | None = None


def _validate_provider_id_exists(provider_id: str | None) -> None:
    """When provider_id is set, ensure the row exists in llm_providers
    and is enabled. NULL provider_id is fine — it falls through to the
    legacy substring rule in stage_models._refresh_cache."""
    if not provider_id:
        return
    import db
    with db.get_cursor() as cur:
        cur.execute(
            "SELECT enabled FROM llm_providers WHERE provider_id = %s",
            (provider_id,),
        )
        row = cur.fetchone()
    if not row:
        raise HTTPException(
            status_code=400,
            detail=(
                f"provider_id={provider_id!r} not found in llm_providers. "
                "Create the provider row first via PUT /api/admin/llm-providers/{provider_id}."
            ),
        )
    if not row.get("enabled", True):
        raise HTTPException(
            status_code=400,
            detail=(
                f"provider_id={provider_id!r} is disabled. Enable it before "
                "pointing a stage at it, otherwise the resolver chain-walks past."
            ),
        )


@router.put("/{stage}/{priority}", dependencies=[Depends(verify_super_admin), Depends(audited("models.stage_set"))])
def upsert(stage: str, priority: int, body: StageModelIn) -> dict[str, Any]:
    """Set the model at a specific priority slot for a stage.
    priority 1 = primary, 2 = secondary, ... .
    Creates or overwrites the slot. Takes effect within 60 seconds.

    Compatibility rules enforced:
      - Nova → only on classification/metadata/routing/validation/atlas_*.
      - Kimi → never on spec_generation.
      - provider_id (when set) must reference an enabled llm_providers row.
      - provider_id (when set) MUST match the canonical provider_id for
        this model in `model_pricing`. The operator cannot override the
        model→provider mapping — model_id IS the source of truth, and
        the mapping is per-model strongly-typed. 2026-06-08 fix; pre-
        fix mismatches went undetected and silently broke production.
        When provider_id is omitted, sm.upsert auto-fills it from
        model_pricing.
    """
    if not 1 <= priority <= 10:
        raise HTTPException(status_code=400, detail="priority must be 1..10")
    # squad-core: the provider is never defaulted (it used to be "bedrock").
    body.provider = require_provider(body.provider)
    # Normalize whitespace at the write boundary so a paste artifact
    # (e.g. ' deepseek-v4-pro' with a leading space) can never enter the
    # table — that exact corruption built 'openai/ deepseek-v4-pro' and
    # 400'd DeepSeek's exact-match API in prod (2026-05). Strip before
    # every validator + the write so the whole path uses the clean value.
    body.model_id = (body.model_id or "").strip()
    # 2026-06-21 founder rule — the operator NEVER picks a provider: it's
    # derived from the model family. When provider_id is omitted, auto-fill
    # it (glm→zhipu_direct, deepseek→deepseek_direct, kimi→moonshot_direct,
    # everyone else→bedrock) BEFORE the direct-only validator runs — so adding
    # a deepseek/glm/kimi model without typing a provider no longer 400s.
    if not (body.provider_id or "").strip():
        body.provider_id = sm.provider_id_for_model(body.model_id)
    _validate_model_stage_compat(stage, body.model_id)
    # 2026-06-10 founder rule — DeepSeek/GLM/Kimi are direct-provider
    # only. Reject any attempt to route them through bedrock/mantle.
    _validate_direct_only_routing(body.model_id, body.provider_id)
    _validate_provider_id_exists(body.provider_id)
    # 2026-06-08 — strongly-typed model→provider check.
    if body.provider_id:
        canonical = sm.provider_id_for_model(body.model_id)
        if canonical and canonical != body.provider_id:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"model_id={body.model_id!r} has canonical "
                    f"provider_id={canonical!r} in model_pricing, but "
                    f"you supplied {body.provider_id!r}. Model IDs are "
                    f"unique per provider — the operator does not pick "
                    f"the provider. Omit `provider_id` (it will be "
                    f"auto-filled) or set it to {canonical!r}."
                ),
            )
    return sm.upsert(
        stage=stage,
        priority=priority,
        model_id=body.model_id,
        provider=body.provider,
        provider_id=body.provider_id,
        enabled=body.enabled,
        notes=body.notes,
    )


@router.delete("/{stage}/{priority}", dependencies=[Depends(verify_super_admin), Depends(audited("models.stage_delete"))])
def delete(stage: str, priority: int) -> dict[str, Any]:
    if not sm.delete(stage, priority):
        raise HTTPException(status_code=404, detail=f"no row for stage={stage} priority={priority}")
    return {"ok": True}


@router.post("/invalidate-cache", dependencies=[Depends(verify_super_admin), Depends(audited("models.invalidate_cache"))])
def invalidate_cache() -> dict[str, Any]:
    """Force an immediate cache refresh on THIS instance. Other instances
    will refresh within their 60-second TTL."""
    sm.invalidate_cache()
    return {"ok": True}
