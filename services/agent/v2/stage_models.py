"""
v2/stage_models.py — DB-backed per-stage model configuration.

THE single source of truth for which model (and fallback chain) to
use per pipeline stage. Read by _get_litellm_model() / _get_litellm_fallback()
in claude_runner.py — there is no other path. The legacy `_MODEL_PLANS`
dict, `MODEL_PLAN` env, and `SQ_MODEL_<TASK>` per-task envs were
removed 2026-05-05; if this table is empty for a stage the resolver
logs loudly and falls back to a single hardcoded last-resort
(Sonnet 4.6 on Bedrock) — see claude_runner._EMERGENCY_MODEL.

The cache refreshes every 60 seconds so admin-panel changes land on
all agent instances within ~1 minute without a restart.

Format stored in DB:
    stage = "spec_generation"
    priority 1 → "us.anthropic.claude-sonnet-4-6" (primary)
    priority 2 → "zai.glm-5"                      (secondary)
    priority 3 → "deepseek.v3.2"                  (tertiary)
    priority 4 → "qwen.qwen3-vl-235b-a22b"        (quaternary)

Format returned (endpoint derived per model family — see
`endpoint_for_model`):
    [("bedrock/us.anthropic.claude-sonnet-4-6", "bedrock"),
     ("bedrock_mantle/zai.glm-5",              "bedrock_mantle"), ...]
"""

from __future__ import annotations

import logging
import time
from typing import Any

_log = logging.getLogger(__name__)

_CACHE_TTL = 60.0
_cache: dict[str, list[tuple[str, str]]] = {}
_cache_ts: float = 0.0

# ── Endpoint routing (2026-05-21) ────────────────────────────────────
# Bedrock exposes two endpoints. Anthropic Claude + Amazon's own models
# run on the classic `bedrock-runtime` (Converse) endpoint. Every other
# vendor — Z.AI GLM, Moonshot Kimi, DeepSeek, Qwen — is an open-weight
# model whose TOOL CALLING only works through the OpenAI-compatible
# `bedrock-mantle` endpoint; on the Converse path litellm drops their
# tool calls and they leak as plain text (litellm #24993).
#
# Verified 2026-05-21 against live Bedrock: GLM 5, GLM 4.7, Kimi K2.5,
# and DeepSeek V3.2 each returned a structured `tool_calls` response via
# bedrock_mantle and none via bedrock/Converse. Analysis is an agentic
# tool loop, so a model that can't tool-call there produces a preamble
# that GATE 1 rejects → analysis_ok=False.
_CONVERSE_FAMILIES = ("anthropic", "claude", "nova", "titan", "amazon")


def endpoint_for_model(model_id: str) -> str:
    """Pick the litellm provider/endpoint for a raw Bedrock model id.

    LEGACY fallback for stage_model_config rows that don't carry a
    provider_id (pre-053 migration). New rows MUST set provider_id —
    the upsert validator now auto-fills it from `model_pricing` via
    `provider_id_for_model()` so this substring rule only runs on
    in-flight legacy rows, never on new writes.

    Anthropic + Amazon models → "bedrock" (Converse — battle-tested,
    and the engine's Anthropic prompt-cache path depends on it).
    Every other vendor → "bedrock_mantle" (OpenAI-compatible; the only
    path on which their tool calls survive).

    DOESN'T know about direct providers (deepseek_direct, zhipu_direct,
    moonshot_direct) — those were added 2026-05-26 after this function.
    A model like `deepseek-v4-pro` falls into the `bedrock_mantle`
    bucket here and gets rejected by Bedrock with a 404. Use
    `provider_id_for_model()` for new code paths.

    A model id that already carries a "/" is operator-qualified and
    passes through untouched.
    """
    m = (model_id or "").lower()
    if any(fam in m for fam in _CONVERSE_FAMILIES):
        return "bedrock"
    return "bedrock_mantle"


# 2026-06-08 — strongly-typed model→provider_id resolution.
#
# Background — 12:32 UTC incident: 131 stage_model_config rows had
# provider_id="" so the resolver fell back to endpoint_for_model()
# which classified deepseek-v4-pro as "bedrock_mantle" (wrong;
# DeepSeek runs through deepseek_direct, not Bedrock). Every routing
# call burned 4 attempts on bedrock_mantle 404 before chain-walking
# to Sonnet. Founder rule (per memory feedback_bedrock_mantle_for
# _open_models): model_id IS unique per provider_id; the operator
# should NEVER pick a provider — it's derived.
#
# The lookup table is `model_pricing` — primary key (provider_id,
# model_id), but model_id is unique within the table (each model
# has exactly ONE canonical provider). This function does that
# lookup at upsert time so stored rows can't diverge from the truth.
_PROVIDER_ID_LOOKUP_CACHE: dict[str, str] = {}
_PROVIDER_ID_LOOKUP_TS: float = 0.0


def provider_id_for_model(model_id: str) -> str | None:
    """Return the canonical `provider_id` for `model_id`.

    Resolution order: model_pricing lookup → us.-prefix normalisation →
    FAMILY fallback (glm*→zhipu_direct, deepseek*→deepseek_direct,
    kimi*→moonshot_direct, grok*/xai*→xai_direct, else Bedrock
    open-weight/classic). The family fallback (2026-06-21) means a
    just-released, not-yet-seeded version still routes to the right
    provider without the operator picking one. Empty model_id → None.

    Reads `model_pricing` (provider_id stamped on every seed row in db.py)
    and caches by model_id.
    """
    global _PROVIDER_ID_LOOKUP_CACHE, _PROVIDER_ID_LOOKUP_TS

    if not model_id:
        return None
    model_id = model_id.strip()
    if not model_id:
        return None

    # Refresh cache every 5 minutes — model_pricing only changes when
    # an operator adds a new model, which is rare. 5min cap means a
    # newly-added pricing row picks up within 5 min on every host.
    now = time.time()
    if now - _PROVIDER_ID_LOOKUP_TS > 300 or not _PROVIDER_ID_LOOKUP_CACHE:
        try:
            import db
            with db.get_cursor() as cur:
                cur.execute(
                    "SELECT model_id, provider_id FROM model_pricing"
                )
                rows = cur.fetchall() or []
            # Build the lookup. If a model_id appears for multiple
            # provider_ids (shouldn't but defensive), the LAST row
            # wins. Operator can fix by deleting the wrong row.
            new_lookup: dict[str, str] = {}
            for r in rows:
                mid = (r["model_id"] or "").strip()
                pid = (r["provider_id"] or "").strip()
                if mid and pid:
                    new_lookup[mid] = pid
            _PROVIDER_ID_LOOKUP_CACHE = new_lookup
            _PROVIDER_ID_LOOKUP_TS = now
        except Exception as e:
            _log.warning("provider_id_for_model: model_pricing lookup failed: %s", e)
            # Keep using stale cache if we have one; otherwise return
            # None and let the caller fall back to endpoint_for_model.
            if not _PROVIDER_ID_LOOKUP_CACHE:
                return None

    # Direct hit.
    if model_id in _PROVIDER_ID_LOOKUP_CACHE:
        return _PROVIDER_ID_LOOKUP_CACHE[model_id]
    # Cross-region inference profile fallback: pricing rows use the
    # "us." prefix for Anthropic/Nova models. If the stage row dropped
    # the prefix, look it up that way.
    if ("us." + model_id) in _PROVIDER_ID_LOOKUP_CACHE:
        return _PROVIDER_ID_LOOKUP_CACHE["us." + model_id]
    if model_id.startswith("us.") and model_id[3:] in _PROVIDER_ID_LOOKUP_CACHE:
        return _PROVIDER_ID_LOOKUP_CACHE[model_id[3:]]

    # ── Family fallback (2026-06-21, founder rule) ──────────────────
    # When the model isn't in model_pricing (e.g. a just-released
    # version like glm-5.2, deepseek-v5, kimi-k3), derive the provider
    # from the model FAMILY so the operator NEVER has to pick one:
    #   glm*       → zhipu_direct       (Z.AI direct)
    #   deepseek*  → deepseek_direct
    #   kimi*      → moonshot_direct
    #   everyone else → Bedrock (Converse families → bedrock_anthropic_
    #   classic; open-weight → bedrock_mantle_openweight).
    # This makes the 3 direct-only families route correctly even for
    # versions not yet seeded in model_pricing, killing the "I had to
    # pick the provider again" papercut and the desync-to-bedrock_mantle
    # 404 class of bugs.
    # squad-core: no implicit provider guessing — the operator names the
    # provider for each stage row. Opt in with SQ_MODEL_FAMILY_ROUTING=on.
    import os as _os  # noqa: PLC0415
    if _os.getenv("SQ_MODEL_FAMILY_ROUTING", "off").strip().lower() not in {"1", "true", "yes", "on"}:
        return None
    _m = model_id.lower()
    if "glm" in _m:
        return "zhipu_direct"
    if "deepseek" in _m:
        return "deepseek_direct"
    if "kimi" in _m:
        return "moonshot_direct"
    # xAI Grok direct (api.x.ai/v1, openai-compatible; 2026-07-09). Both
    # `grok*` and the vendor-qualified `xai.*` id form route here so a
    # just-released version (e.g. grok-5) still maps to xai_direct without
    # the operator picking a provider. NOTE: the Bedrock-Mantle Grok id
    # `bedrock_mantle/xai.grok-4.3` carries a "/" and is handled as an
    # operator-qualified override upstream in _refresh_cache — this
    # family rule only fires on bare ids, so it never hijacks the
    # legacy mantle path for grok-4.3.
    if "grok" in _m or "xai" in _m:
        return "xai_direct"
    return (
        "bedrock_anthropic_classic"
        if endpoint_for_model(model_id) == "bedrock"
        else "bedrock_mantle_openweight"
    )


def get_stage_models(stage: str) -> list[tuple[str, str]]:
    """Return ordered [(litellm_model_str, provider), ...] for a stage.
    Returns [] if the stage has no DB config — caller (claude_runner._get_litellm_model)
    then logs loudly and uses the hardcoded emergency last-resort.
    Caches all stages together; a single DB read per refresh interval."""
    global _cache, _cache_ts
    now = time.time()
    if now - _cache_ts < _CACHE_TTL:
        return _cache.get(stage, [])
    _refresh_cache()
    return _cache.get(stage, [])


def _refresh_cache() -> None:
    """Reload stage_model_config + llm_providers into the in-memory cache.

    Each cache entry is `(litellm_model_str, provider_id_or_kind)`.
    The second element is:
      * The DB-backed `provider_id` (FK into llm_providers) when the
        row has one set — this is the post-053 happy path.
      * The substring-derived kind string (`bedrock` / `bedrock_mantle`)
        when `provider_id` is NULL — legacy fallback for rows that
        existed before migration 053 ran, OR rows an operator created
        without choosing a provider in the admin UI.

    Downstream (`_provider_creds_present`, `_glm_kwargs`) accepts both
    forms: it tries the registry first by `provider_id`, then falls
    back to the legacy 2-kind check. Same chain-walk behaviour as
    before; new direct providers slot in once they're configured.
    """
    global _cache, _cache_ts
    try:
        import db
        # Pre-load the providers table once so we can derive the
        # litellm prefix per row from `llm_providers.kind` rather than
        # the substring rule. Rows in stage_model_config without a
        # provider_id fall through to the legacy `endpoint_for_model`
        # branch below.
        providers: dict[str, dict] = {}
        try:
            with db.get_cursor() as pcur:
                pcur.execute(
                    "SELECT provider_id, kind, api_base, api_key_env, enabled "
                    "FROM llm_providers"
                )
                providers = {r["provider_id"]: dict(r) for r in pcur.fetchall()}
        except Exception:
            # Table doesn't exist yet (pre-053 boot). Empty dict →
            # every row falls into the legacy substring branch.
            providers = {}

        with db.get_cursor() as cur:
            # provider_id may not exist on pre-053 DBs that somehow
            # missed the migration; LEFT-style fallback via COALESCE
            # would push errors deeper. Just SELECT it directly and
            # let the resolver handle NULL.
            cur.execute(
                """
                SELECT stage, model_id, provider, provider_id
                FROM stage_model_config
                WHERE enabled = TRUE
                ORDER BY stage, priority
                """
            )
            rows = cur.fetchall()
        new_cache: dict[str, list[tuple[str, str]]] = {}
        for r in rows:
            stage = r["stage"]
            # Strip whitespace — a corrupt stage_model_config row with a
            # leading/trailing space in model_id (e.g. ' deepseek-v4-pro',
            # an operator paste artifact) builds 'openai/ deepseek-v4-pro',
            # litellm strips the prefix, and DeepSeek's exact-match API
            # 400s ("supported names are deepseek-v4-pro ... but you passed
            #  deepseek-v4-pro"). Defends every downstream build at one
            # point. (Prod incident 2026-05/06; the bad row was also
            # healed in-place — this stops recurrence.)
            model_id = (r["model_id"] or "").strip()
            db_provider_id = r.get("provider_id") or ""
            prov_row = providers.get(db_provider_id) if db_provider_id else None

            # Already-qualified id (`bedrock/...`, `openai/...`) wins —
            # an operator override path that bypasses everything.
            if "/" in model_id:
                lm = model_id
                # Use registry provider_id when present so cred-check
                # can read the right env var; otherwise use the
                # prefix as the kind hint (legacy behaviour).
                second = db_provider_id or model_id.split("/", 1)[0]
                new_cache.setdefault(stage, []).append((lm, second))
                continue

            if prov_row and prov_row.get("enabled", True):
                # Happy path — derive the litellm prefix from the
                # registered kind. This is the surface that replaces
                # the substring rule for new rows.
                kind = prov_row.get("kind") or "openai_compatible"
                prefix = _LITELLM_PREFIX_BY_KIND.get(kind, "openai")
                lm = f"{prefix}/{model_id}"
                new_cache.setdefault(stage, []).append((lm, db_provider_id))
            else:
                # Legacy fallback — no provider_id, or the registry
                # row was deleted/disabled. Use the same substring
                # rule the resolver used pre-053 so behaviour is
                # byte-identical for unchanged rows.
                kind = endpoint_for_model(model_id)
                lm = f"{kind}/{model_id}"
                new_cache.setdefault(stage, []).append((lm, kind))
        _cache = new_cache
        _cache_ts = time.time()
        _log.debug(
            "stage_models cache refreshed: %s stages configured (%s providers)",
            len(new_cache), len(providers),
        )
    except Exception as e:
        _log.warning("stage_models cache refresh failed: %s", e)
        _cache_ts = time.time()  # Don't hammer DB on repeated errors


# Maps llm_providers.kind → the litellm provider prefix the resolver
# prepends to model_id. Mirrors the `litellm_prefix` class attribute on
# each ProviderAdapter subclass — kept here as a small map (instead of
# importing the adapter module) to avoid a circular import at boot.
_LITELLM_PREFIX_BY_KIND: dict[str, str] = {
    "bedrock": "bedrock",
    "bedrock_mantle": "bedrock_mantle",
    "openai_compatible": "openai",
    "anthropic_direct": "anthropic",
}


def invalidate_cache() -> None:
    global _cache_ts
    _cache_ts = 0.0


def upsert(
    *,
    stage: str,
    priority: int,
    model_id: str,
    provider: str = "bedrock",
    enabled: bool = True,
    notes: str | None = None,
    provider_id: str | None = None,
) -> dict[str, Any]:
    """Insert or replace one (stage, priority) slot.

    `provider_id` (optional): FK into llm_providers. When set, the
    resolver derives the litellm prefix from llm_providers.kind. When
    NULL/empty, this function AUTO-DERIVES it from `model_pricing` via
    `provider_id_for_model()` — the model_id IS unique per provider
    so the operator never has to pick a provider. Removes a whole
    class of misconfiguration where (model_id, provider_id) desync
    (2026-06-08 incident: 131 rows had provider_id="" → resolver fell
    back to endpoint_for_model substring rule → DeepSeek routed to
    bedrock_mantle → 404 → routing stage burned 4 attempts per spec).

    If the model_id isn't in model_pricing (unrecognized), we keep
    the caller-supplied provider_id (which may be empty) and the
    resolver still falls back to endpoint_for_model. Logged so the
    operator can add the missing pricing row.
    """
    # 2026-06-08 — auto-derive provider_id from model_id.
    if not provider_id:
        auto_pid = provider_id_for_model(model_id)
        if auto_pid:
            _log.info(
                "stage_models.upsert auto-derived provider_id=%s for model=%s "
                "(stage=%s priority=%s)", auto_pid, model_id, stage, priority,
            )
            provider_id = auto_pid
        else:
            _log.warning(
                "stage_models.upsert: model_id=%r not in model_pricing — "
                "provider_id not auto-derived. Resolver will fall back to "
                "endpoint_for_model substring rule (stage=%s priority=%s).",
                model_id, stage, priority,
            )
    import db
    with db.get_cursor() as cur:
        cur.execute(
            """
            INSERT INTO stage_model_config
                (stage, priority, model_id, provider, provider_id,
                 enabled, notes, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (stage, priority) DO UPDATE SET
                model_id   = EXCLUDED.model_id,
                provider   = EXCLUDED.provider,
                provider_id = EXCLUDED.provider_id,
                enabled    = EXCLUDED.enabled,
                notes      = EXCLUDED.notes,
                updated_at = NOW()
            RETURNING id, stage, priority, model_id, provider, provider_id,
                      enabled, notes, updated_at
            """,
            (stage, priority, model_id, provider, provider_id, enabled, notes),
        )
        row = cur.fetchone()
    invalidate_cache()
    return dict(row)


def list_all() -> list[dict[str, Any]]:
    import db
    with db.get_cursor() as cur:
        # 2026-06-08 fix — include provider_id in the projection.
        # Pre-fix this SELECT omitted provider_id, so the admin UI +
        # operator scripts (e.g. heal_stage_models) couldn't see the
        # FK that's actually used by the resolver, only the legacy
        # `provider` text column. Read-time bug only — the upsert
        # below DOES persist provider_id correctly; verifying state
        # via this function gave the false impression that 131
        # healed rows hadn't landed.
        cur.execute(
            """
            SELECT id, stage, priority, model_id, provider, provider_id,
                   enabled, notes, updated_at
            FROM stage_model_config
            ORDER BY stage, priority
            """
        )
        return [dict(r) for r in cur.fetchall()]


def list_stage(stage: str) -> list[dict[str, Any]]:
    import db
    with db.get_cursor() as cur:
        cur.execute(
            """
            SELECT id, stage, priority, model_id, provider, provider_id,
                   enabled, notes, updated_at
            FROM stage_model_config
            WHERE stage = %s
            ORDER BY priority
            """,
            (stage,),
        )
        return [dict(r) for r in cur.fetchall()]


def delete(stage: str, priority: int) -> bool:
    import db
    with db.get_cursor() as cur:
        cur.execute(
            "DELETE FROM stage_model_config WHERE stage = %s AND priority = %s RETURNING id",
            (stage, priority),
        )
        row = cur.fetchone()
    invalidate_cache()
    return bool(row)
