"""api/admin_llm_providers.py — CRUD for the LLM provider registry.

Mounted at /api/admin/llm-providers/*.
Operator-only (verify_super_admin).

Surfaces the `llm_providers` table introduced in migration 053. Lets
operators add a new direct provider (DeepSeek, OpenAI, Together, etc.)
without a code deploy. Each row pairs a `provider_id` with one of the
four kinds the in-code ProviderAdapter dispatcher knows about:
`bedrock`, `bedrock_mantle`, `openai_compatible`, `anthropic_direct`.

The /test endpoint issues a real probe call through the adapter with
a minimal "say hello" prompt so an operator can verify credentials +
network reachability before pointing a stage_model_config row at the
provider. Probe response masks the API key in any error message.

Per memory feedback_saas_onboarding_automation: every new infra
dependency ships with admin CRUD + Test button + admin panel UI.
"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

import db
from api.admin import verify_super_admin
from api.ops_audit import audited

router = APIRouter(prefix="/api/admin/llm-providers", tags=["admin-llm-providers"])


# Mirror of the CHECK in migration 053. Keep in sync.
_VALID_KINDS = frozenset({
    "bedrock",
    "bedrock_mantle",
    "openai_compatible",
    "anthropic_direct",
})


# ─────────────────────────────────────────────────────────────────────
# CRUD
# ─────────────────────────────────────────────────────────────────────


def _row_dict(r: dict) -> dict[str, Any]:
    """Normalise one DB row for the API: ISO timestamps, no None for
    optional strings."""
    if not r:
        return {}
    out = dict(r)
    for ts_col in ("created_at", "updated_at"):
        v = out.get(ts_col)
        if v is not None:
            out[ts_col] = v.isoformat()
    return out


@router.get("", dependencies=[Depends(verify_super_admin)])
def list_providers() -> list[dict[str, Any]]:
    """Return the full registry, oldest first.

    Augments each row with `has_credentials` (True when the env var
    named in api_key_env is set on THIS process). The chain-walk
    resolver uses the same check, so this surfaces "row exists but
    won't be reached because the key is missing" in the UI.
    """
    import os as _os
    with db.get_cursor() as cur:
        cur.execute(
            "SELECT provider_id, kind, display_name, api_base, "
            "       api_key_env, enabled, notes, created_at, updated_at "
            "FROM llm_providers ORDER BY created_at"
        )
        rows = [_row_dict(r) for r in cur.fetchall()]
    for r in rows:
        r["has_credentials"] = (r.get("api_key_env") or "").upper() in ("", "NONE") or bool(_os.getenv(r.get("api_key_env") or ""))
    return rows


@router.get("/{provider_id}", dependencies=[Depends(verify_super_admin)])
def get_provider(provider_id: str) -> dict[str, Any]:
    with db.get_cursor() as cur:
        cur.execute(
            "SELECT provider_id, kind, display_name, api_base, "
            "       api_key_env, enabled, notes, created_at, updated_at "
            "FROM llm_providers WHERE provider_id = %s",
            (provider_id,),
        )
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"provider {provider_id!r} not found")
    out = _row_dict(row)
    import os as _os
    out["has_credentials"] = (out.get("api_key_env") or "").upper() in ("", "NONE") or bool(_os.getenv(out.get("api_key_env") or ""))
    return out


class ProviderIn(BaseModel):
    kind: str = Field(..., description="One of: bedrock, bedrock_mantle, openai_compatible, anthropic_direct")
    display_name: str = ""
    api_base: Optional[str] = None
    api_key_env: str = Field("NONE", description="Name of the env var holding the API key; NONE for keyless local servers")
    enabled: bool = True
    notes: str = ""


@router.put("/{provider_id}", dependencies=[Depends(verify_super_admin), Depends(audited("models.provider_put"))])
def upsert_provider(provider_id: str, body: ProviderIn) -> dict[str, Any]:
    """Insert or replace one provider row. provider_id is the URL key
    and forms part of the stable contract — stage_model_config rows
    that already reference it survive an update; deletions cascade
    via ON DELETE SET NULL on the FK.

    Validation:
      - kind must be one of the four known kinds.
      - api_key_env must be a plausible env-var name (uppercase/_).
      - api_base must be a real URL when set (cheap sanity check).
    """
    if not provider_id or not provider_id.replace("_", "").replace("-", "").isalnum():
        raise HTTPException(
            status_code=400,
            detail="provider_id must be alphanumeric / underscore / hyphen",
        )
    if body.kind not in _VALID_KINDS:
        raise HTTPException(
            status_code=400,
            detail=f"kind must be one of {sorted(_VALID_KINDS)}",
        )
    if not body.api_key_env.replace("_", "").isalnum() or not body.api_key_env.isupper():
        raise HTTPException(
            status_code=400,
            detail="api_key_env must be an UPPER_CASE_WITH_UNDERSCORES env var name",
        )
    if body.api_base and not body.api_base.startswith(("http://", "https://")):
        raise HTTPException(
            status_code=400,
            detail="api_base must start with http:// or https://",
        )
    # 2026-06-08 — openai_compatible REQUIRES a non-blank api_base.
    # Without it, litellm's `openai/<model>` route defaults to
    # https://api.openai.com/v1 and every call gets rejected with
    # "Incorrect API key" because the right key was sent to the wrong
    # server. That's exactly how DeepSeek/GLM/Kimi sat broken in prod
    # for weeks until the FAQ-spec incident exposed it.
    if body.kind == "openai_compatible" and not (body.api_base or "").strip():
        raise HTTPException(
            status_code=400,
            detail=(
                "api_base is required for openai_compatible providers. "
                "Without it, calls default to https://api.openai.com/v1 "
                "and every key gets rejected as invalid. Set the vendor's "
                "real base URL (e.g. https://api.deepseek.com/v1)."
            ),
        )

    with db.get_cursor() as cur:
        cur.execute(
            """
            INSERT INTO llm_providers
                (provider_id, kind, display_name, api_base, api_key_env,
                 enabled, notes, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (provider_id) DO UPDATE SET
                kind         = EXCLUDED.kind,
                display_name = EXCLUDED.display_name,
                api_base     = EXCLUDED.api_base,
                api_key_env  = EXCLUDED.api_key_env,
                enabled      = EXCLUDED.enabled,
                notes        = EXCLUDED.notes,
                updated_at   = NOW()
            RETURNING provider_id, kind, display_name, api_base,
                      api_key_env, enabled, notes, created_at, updated_at
            """,
            (provider_id, body.kind, body.display_name, body.api_base,
             body.api_key_env, body.enabled, body.notes),
        )
        row = cur.fetchone()
    # Bust the resolver cache so the new row lands within the next request.
    try:
        from v2 import stage_models as _sm
        _sm.invalidate_cache()
    except Exception:
        pass
    return _row_dict(row)


@router.delete("/{provider_id}", dependencies=[Depends(verify_super_admin), Depends(audited("models.provider_delete"))])
def delete_provider(provider_id: str) -> dict[str, Any]:
    """Remove a row. ON DELETE SET NULL on stage_model_config.provider_id
    means stage rows that referenced it just fall back to the legacy
    substring-rule routing — they don't break, they just lose the
    explicit pointer."""
    with db.get_cursor() as cur:
        cur.execute(
            "DELETE FROM llm_providers WHERE provider_id = %s "
            "RETURNING provider_id",
            (provider_id,),
        )
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"provider {provider_id!r} not found")
    try:
        from v2 import stage_models as _sm
        _sm.invalidate_cache()
    except Exception:
        pass
    return {"ok": True, "provider_id": provider_id}


# ─────────────────────────────────────────────────────────────────────
# /test — live probe through the adapter
# ─────────────────────────────────────────────────────────────────────


class TestRequest(BaseModel):
    model: str = Field(..., description="Model id to probe with (e.g. deepseek-v4-flash)")
    prompt: str = Field(default="Reply with the single word: pong.", max_length=2000)


def _mask(s: str) -> str:
    """Redact API-key fragments before any error string leaves the process."""
    if not s:
        return s
    import re
    # Common prefixes: sk-, sk_live_, Bearer, ABSK… (Bedrock-Mantle).
    s = re.sub(r"(?i)\b(sk[-_][A-Za-z0-9]{4})[A-Za-z0-9-_]{8,}", r"\1***", s)
    s = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._-]{8,}", "Bearer ***", s)
    s = re.sub(r"\bABSK[A-Za-z0-9+/=]{20,}", "ABSK***", s)
    return s


@router.post("/{provider_id}/test", dependencies=[Depends(verify_super_admin), Depends(audited("models.provider_test"))])
def test_provider(provider_id: str, body: TestRequest) -> dict[str, Any]:
    """Issue one live LLM call through the adapter dispatch path. Used
    by the admin UI's Test button to verify credentials + network
    reachability before pointing a stage_model_config row at the
    provider.

    Returns:
      {ok, model, response_text, input_tokens, output_tokens,
       cache_hit_tokens, latency_ms, error}

    The probe is bounded to 80 output tokens + 30s timeout. Errors
    are masked to remove any leaked API key fragments before returning.
    """
    import time as _time

    from v2.provider_adapter import adapter_for_provider_id

    prow, adapter = adapter_for_provider_id(provider_id)
    if not prow or not adapter:
        raise HTTPException(
            status_code=404,
            detail=f"provider {provider_id!r} not found or disabled",
        )
    _keyless = (prow.api_key_env or "").strip().upper() in ("", "NONE")
    if not prow.api_key and not _keyless:
        return {
            "ok": False,
            "model": body.model,
            "error": f"env var {prow.api_key_env!r} is not set on this process",
        }

    # Build the litellm model string: prefix/model
    prefix = adapter.litellm_prefix or "openai"
    lm_model = f"{prefix}/{body.model}"

    from contracts.model_limits import model_out_limit
    base_kwargs: dict[str, Any] = {
        "model": lm_model,
        "messages": [{"role": "user", "content": body.prompt}],
        "max_tokens": model_out_limit(lm_model),
        "temperature": adapter.safe_temperature(body.model, 0.0),
        "timeout": 30,
    }
    base_kwargs.update(adapter.build_kwargs(prow, body.model, base_kwargs))

    t0 = _time.time()
    try:
        import litellm
        resp = litellm.completion(**base_kwargs)
    except Exception as exc:
        return {
            "ok": False,
            "model": lm_model,
            "latency_ms": int((_time.time() - t0) * 1000),
            "error": _mask(f"{type(exc).__name__}: {exc}")[:600],
        }

    text = adapter.extract_text(resp) or ""
    usage = getattr(resp, "usage", None) or {}
    in_tok = 0
    out_tok = 0
    cache_hit = 0
    if hasattr(usage, "prompt_tokens"):
        in_tok = int(getattr(usage, "prompt_tokens", 0) or 0)
        out_tok = int(getattr(usage, "completion_tokens", 0) or 0)
    elif isinstance(usage, dict):
        in_tok = int(usage.get("prompt_tokens", 0) or 0)
        out_tok = int(usage.get("completion_tokens", 0) or 0)
    # DeepSeek + OpenAI carry cached-token detail under
    # usage.prompt_tokens_details.cached_tokens; surface it so the UI
    # can confirm caching is working end-to-end.
    try:
        raw = resp.to_dict()
        details = raw.get("usage", {}).get("prompt_tokens_details", {}) or {}
        cache_hit = int(details.get("cached_tokens", 0) or 0)
    except Exception:
        pass

    return {
        "ok": True,
        "model": lm_model,
        "response_text": (text or "")[:600],
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "cache_hit_tokens": cache_hit,
        "latency_ms": int((_time.time() - t0) * 1000),
    }
