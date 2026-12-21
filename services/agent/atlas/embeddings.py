"""atlas/embeddings.py — embedding helper for atlas nodes (configurable provider).

squad-core: pick the provider with SQ_EMBEDDINGS_PROVIDER:
  * off (default)       — no embeddings; atlas/search fall back to keyword search.
  * openai_compatible   — any OpenAI-compatible /v1/embeddings endpoint
                          (OpenAI, OpenRouter, vLLM, LM Studio, Ollama ...):
                          SQ_EMBEDDINGS_BASE_URL, SQ_EMBEDDINGS_MODEL,
                          SQ_EMBEDDINGS_API_KEY (optional for local servers).
  * local               — same as openai_compatible, defaulting to a local
                          Ollama (http://ollama:11434/v1, mxbai-embed-large, 1024-dim).
  * bedrock             — optional, only for installs that already use AWS:
                          Amazon Titan Text Embeddings v2 through the
                          `atlas_embed` stage (AWS credentials + AWS_BEDROCK_REGION).
AWS is not required: off / openai_compatible / local need no cloud account.

Vectors are SQ_EMBEDDINGS_DIM long (default 1024, atlas/vector_schema.py);
OpenAI text-embedding-3-* are asked for exactly that many dimensions,
mxbai-embed-large / bge-m3 are native 1024. A model returning another size
is rejected with a clear log line (fix: set SQ_EMBEDDINGS_DIM and run
`python -m tools.embeddings reindex`).

Each row in project_atlas gets a vector so atlas_search can do semantic
queries ("find auth handler") via pgvector cosine distance instead of
substring search over `name`. Cost is metered per call (stage=atlas_embed).

Never raises into atlas write paths — embedding failure returns None so
the node still upserts. Atlas reads still work without embeddings (they
just fall back to keyword search). Catching failures here keeps an
embeddings-API blip from blocking customer PRs.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from typing import Optional

_log = logging.getLogger(__name__)

# ── Model + dimensions ──────────────────────────────────────────────────
EMBED_MODEL: str = "amazon.titan-embed-text-v2:0"
EMBED_DIM:   int = __import__("atlas.vector_schema", fromlist=["_"]).configured_dim()  # SQ_EMBEDDINGS_DIM (default 1024) = the vector(N) columns
EMBED_MAX_CHARS: int = 24_000  # ~8K tokens cap (4 chars/token average)

# ── Singleton boto3 client (lazy + thread-safe) ──────────────────────────
_client_lock = threading.Lock()
_client = None


def _get_client():
    """Lazy Bedrock client (provider=bedrock only). Uses the default boto3
    credential chain (AWS_* env vars first, then the instance profile)."""
    global _client
    if _client is not None:
        return _client
    with _client_lock:
        if _client is not None:
            return _client
        try:
            import boto3
            from botocore.config import Config
            cfg = Config(
                read_timeout=30,
                connect_timeout=10,
                retries={"max_attempts": 2, "mode": "standard"},
                region_name=os.getenv("AWS_BEDROCK_REGION", "us-east-1"),
            )
            _client = boto3.client("bedrock-runtime", config=cfg)
        except Exception as e:
            _log.warning("atlas.embeddings: bedrock client init failed: %s", e)
            _client = None
    return _client


def _compose_node_text(*, kind: str, name: str, file_path: str,
                       signature: Optional[str] = None) -> str:
    """Build the text we embed. Mirrors what an LLM would search FOR
    when looking up a code artifact — kind + name carry the symbol
    identity; file_path adds package context; signature adds the
    "what does it do" surface area.

    The composition order matters for embedding quality:
      1. Symbol surface (kind + name)        ← discriminates artifacts
      2. Location context (file_path)        ← disambiguates duplicates
      3. Type/signature surface (signature)  ← captures semantics
    """
    parts = [f"{kind}: {name}"]
    if file_path:
        parts.append(f"@ {file_path}")
    if signature:
        sig = signature.strip()
        if sig:
            parts.append(sig)
    text = " | ".join(parts)
    if len(text) > EMBED_MAX_CHARS:
        text = text[:EMBED_MAX_CHARS]
    return text


_off_noted = False


def embeddings_provider() -> str:
    return (os.getenv("SQ_EMBEDDINGS_PROVIDER") or "off").strip().lower()


def _note_off_once() -> None:
    global _off_noted
    if not _off_noted:
        _off_noted = True
        _log.info("atlas.embeddings: SQ_EMBEDDINGS_PROVIDER=off — semantic search disabled, keyword search only")


def _embed_openai_compatible(text: str, provider: str) -> Optional[list[float]]:
    """POST /embeddings on an OpenAI-compatible server. Returns None on failure (logged)."""
    import httpx

    local = provider == "local"
    base = (os.getenv("SQ_EMBEDDINGS_BASE_URL") or ("http://ollama:11434/v1" if local else "")).rstrip("/")
    model = os.getenv("SQ_EMBEDDINGS_MODEL") or ("mxbai-embed-large" if local else "text-embedding-3-small")
    if not base:
        _log.error("atlas.embeddings: SQ_EMBEDDINGS_BASE_URL is required for provider=openai_compatible")
        return None
    key = os.getenv("SQ_EMBEDDINGS_API_KEY", "")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    body = {"model": model, "input": text[:EMBED_MAX_CHARS]}
    if model.startswith("text-embedding-3"):
        body["dimensions"] = EMBED_DIM
    try:
        r = httpx.post(base + "/embeddings", json=body, headers=headers, timeout=30)
        r.raise_for_status()
        vec = (r.json().get("data") or [{}])[0].get("embedding")
    except Exception as e:  # noqa: BLE001
        _log.warning("atlas.embeddings: %s call failed: %s", provider, type(e).__name__)
        return None
    if not isinstance(vec, list) or len(vec) != EMBED_DIM:
        _log.error("atlas.embeddings: model %s returned %s dims; the schema needs %s (SQ_EMBEDDINGS_DIM). "
                   "Set SQ_EMBEDDINGS_DIM to the model's size and run: python -m tools.embeddings reindex",
                   model, len(vec) if isinstance(vec, list) else "?", EMBED_DIM)
        return None
    return [float(x) for x in vec]


def embed_text(text: str, *,
               spec_id: Optional[str] = None,
               tenant_id: Optional[str] = None,
               project_id: Optional[str] = None) -> Optional[list[float]]:
    """Compute an SQ_EMBEDDINGS_DIM-long embedding for `text` with the
    configured provider (None when off). Returns None on any failure
    (provider unavailable, throttle, wrong size, parse error). Cost metered
    when ids are provided.

    Synchronous on purpose — extractors run in a tight loop and atomic
    upserts. If we ever need batched async, add `embed_many` separately
    rather than parameterizing this one.
    """
    if not text or not text.strip():
        return None
    provider = embeddings_provider()
    if provider == "off":
        _note_off_once()
        return None
    if provider in ("openai_compatible", "local"):
        return _embed_openai_compatible(text, provider)
    if provider != "bedrock":
        _log.error("atlas.embeddings: unknown SQ_EMBEDDINGS_PROVIDER=%r (use off|openai_compatible|local|bedrock)",
                   provider)
        return None
    client = _get_client()
    if client is None:
        return None

    # ── 2026-05-18 (Phase A: A13 + A10) ──
    # Read the embedding model from `stage_model_config` (stage:
    # `atlas_embed`) instead of the hardcoded EMBED_MODEL (bedrock provider
    # only). Operators can tune it from the admin Models panel.
    model_chain = _resolve_embed_chain()
    body = json.dumps({
        "inputText": text[:EMBED_MAX_CHARS],
        "dimensions": EMBED_DIM,
        "normalize": True,
    })

    import time as _time
    payload = None
    used_model = ""
    for attempt_idx, candidate in enumerate(model_chain):
        used_model = candidate
        _t0 = _time.time()
        try:
            resp = client.invoke_model(
                modelId=candidate,
                body=body,
                contentType="application/json",
                accept="application/json",
            )
            payload = json.loads(resp["body"].read())
            break
        except Exception as e:
            _latency_ms = int((_time.time() - _t0) * 1000)
            _is_last = attempt_idx == len(model_chain) - 1
            _is_transient = _is_transient_embed_error(e)
            _log.warning(
                "atlas.embeddings.invoke_model stage=atlas_embed model=%s "
                "failed (%s) — %s",
                candidate, type(e).__name__,
                "exhausted chain" if _is_last else (
                    "walking to next priority" if _is_transient else "permanent (no walk)"
                ),
            )
            _safe_log_embed_decision(
                model=candidate, ok=False, err=str(e)[:300],
                tenant_id=tenant_id, spec_id=spec_id, project_id=project_id,
                latency_ms=_latency_ms,
            )
            if _is_last or not _is_transient:
                return None
            continue
    if payload is None:
        return None

    vec = payload.get("embedding") or []
    tok_in = int(payload.get("inputTextTokenCount") or 0)
    if not isinstance(vec, list) or len(vec) != EMBED_DIM:
        _log.warning(
            "atlas.embeddings: bad response shape len=%s expected=%s",
            len(vec) if isinstance(vec, list) else "?", EMBED_DIM,
        )
        return None

    # Log + meter
    _safe_log_embed_decision(
        model=used_model, ok=True, err="",
        tenant_id=tenant_id, spec_id=spec_id, project_id=project_id,
        input_tokens=tok_in,
    )
    if tok_in > 0 and (spec_id or tenant_id):
        try:
            from cost.meter import charge as _charge
            _charge(
                spec_id=spec_id, tenant_id=tenant_id, project_id=project_id,
                kind="tokens", model=used_model,
                input_tokens=tok_in, output_tokens=0,
                stage="atlas_embed",
                metadata={"stage": "atlas_embed"},
            )
        except Exception:
            pass

    return [float(x) for x in vec]


def _resolve_embed_chain() -> list[str]:
    """Read the `atlas_embed` model chain from `stage_model_config`.
    Bedrock provider only. Falls back to `[EMBED_MODEL]` on resolver error
    so embeddings still work if the DB is unreachable."""
    try:
        from v2.stage_models import get_stage_models
        rows = list(get_stage_models("atlas_embed")) or []
        chain = []
        for model, _provider in rows:
            # _get_litellm_model wraps with "bedrock/" prefix — strip it.
            m = model[len("bedrock/"):] if model.startswith("bedrock/") else model
            if m:
                chain.append(m)
        if chain:
            return chain
    except Exception as e:
        _log.warning("atlas.embeddings: stage_model_config lookup failed: %s", e)
    return [EMBED_MODEL]


def _is_transient_embed_error(exc: BaseException) -> bool:
    """Transient Bedrock errors worth retrying with the next model in
    the chain. Mirrors atlas/llm_client._is_transient_bedrock_error."""
    err_name = type(exc).__name__
    err_str = str(exc).lower()
    if "Timeout" in err_name or "RateLimit" in err_name:
        return True
    for frag in (
        "serviceunavailable", "service unavailable",
        "throttlingexception", "throttling",
        "overloaded", "modelerrorexception",
        "internalservererror", "internal server error",
        "bedrockexception", "unable to process your request",
        "503", "502", "504",
    ):
        if frag in err_str:
            return True
    return False


def _safe_log_embed_decision(
    *,
    model: str,
    ok: bool,
    err: str = "",
    tenant_id: Optional[str] = None,
    spec_id: Optional[str] = None,
    project_id: Optional[str] = None,
    input_tokens: int = 0,
    latency_ms: int = 0,
) -> None:
    """Best-effort `db.log_llm_decision` write for an embedding call.
    Atlas uses boto3 directly so the LiteLLM hook never fires; this
    keeps the admin Decisions view aware of embed call activity."""
    try:
        import db  # noqa: PLC0415
        if not hasattr(db, "log_llm_decision"):
            return
        decision_blob = {
            "spec_id":    spec_id or "",
            "project_id": project_id or "",
        }
        db.log_llm_decision(
            kind="atlas_embed",
            task_type="atlas_embed",
            model=model,
            tenant_id=tenant_id or "",
            decision=decision_blob,
            input_tokens=input_tokens,
            output_tokens=0,
            latency_ms=latency_ms,
            error=err if not ok else "",
        )
    except Exception:
        pass


def embed_node(*, kind: str, name: str, file_path: str,
               signature: Optional[str] = None,
               tenant_id: Optional[str] = None,
               project_id: Optional[str] = None) -> Optional[list[float]]:
    """Convenience: compose-and-embed for one atlas node."""
    text = _compose_node_text(
        kind=kind, name=name, file_path=file_path, signature=signature,
    )
    return embed_text(text, tenant_id=tenant_id, project_id=project_id)
