"""model_setup — model presets and "is every pipeline stage pointed at a usable model?".

Data (model_presets/, shipped with the code, editable):
  presets.json  stage tiers (reasoning / coding / light / vision) and the
                presets cheapest / best-quality / all-chinese / fully-local
  models.json   per-model capabilities (tools, json_mode, vision, context)
  prices.json   public list prices (USD per 1M tokens)

squad-core ships NO default model (alembic 114 removed the hosted Bedrock
stage rows): a fresh install has every stage unconfigured and the resolver
raises ModelNotConfigured until the operator applies a preset
(`python -m tools.first_run preset apply cheapest`) or picks a model
(`... use-model`). Setup is not complete until every stage of a required
tier resolves to a usable model (provider enabled + its key present).

Core-side helper for GET /api/setup/status and tools.first_run — lives
outside api/ so the API edge does not import the resolver directly.
"""
from __future__ import annotations

import json
import os
from functools import lru_cache

from observability.logging import get_logger

_log = get_logger("model_setup")
_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "model_presets")


@lru_cache(maxsize=1)
def load_data() -> dict:
    out = {}
    for name in ("presets", "models", "prices"):
        with open(os.path.join(_DIR, f"{name}.json"), encoding="utf-8") as f:
            out[name] = json.load(f)
    return out


def tiers() -> dict:
    return load_data()["presets"]["tiers"]


def all_stages(required_only: bool = False) -> list[str]:
    out: list[str] = []
    for t in tiers().values():
        if required_only and not t.get("required"):
            continue
        out += [s for s in t["stages"] if s not in out]
    return out


def presets() -> dict:
    return load_data()["presets"]["presets"]


def model_info(ref: str) -> dict:
    return load_data()["models"]["models"].get(ref) or {}


def price(ref: str) -> dict:
    return load_data()["prices"]["prices"].get(ref) or {}


def validate_data() -> list[str]:
    """Consistency of the shipped data (pinned by tests)."""
    problems: list[str] = []
    seen: dict[str, str] = {}
    for tname, t in tiers().items():
        for s in t["stages"]:
            if s in seen:
                problems.append(f"stage {s} in tiers {seen[s]} and {tname}")
            seen[s] = tname
    for pname, p in presets().items():
        for tname, t in tiers().items():
            ref = p["tiers"].get(tname)
            if not ref:
                if t.get("required"):
                    problems.append(f"preset {pname}: required tier {tname} has no model")
                continue
            info = model_info(ref)
            if not info:
                problems.append(f"preset {pname}: {ref} missing from models.json")
                continue
            for cap in t.get("needs") or []:
                if not info.get(cap):
                    problems.append(f"preset {pname}: {ref} lacks {cap} needed by tier {tname}")
            if not price(ref):
                problems.append(f"preset {pname}: {ref} missing from prices.json")
        tier_of = {s: tn for tn, t in tiers().items() for s in t["stages"]}
        for stage, ref in (p.get("stages") or {}).items():     # per-stage overrides
            if stage not in tier_of:
                problems.append(f"preset {pname}: stage override {stage} is not a known stage")
                continue
            info = model_info(ref)
            if not info:
                problems.append(f"preset {pname}: {ref} missing from models.json")
                continue
            for cap in tiers()[tier_of[stage]].get("needs") or []:
                if not info.get(cap):
                    problems.append(f"preset {pname}: {ref} lacks {cap} needed by stage {stage}")
            if not price(ref):
                problems.append(f"preset {pname}: {ref} missing from prices.json")
    return problems


def preset_rows(name: str) -> list[tuple[str, str, str]]:
    """[(stage, provider_id, model)] for one preset."""
    p = presets().get(name)
    if not p:
        raise KeyError(f"unknown preset {name!r} (one of: {', '.join(presets())})")
    rows = []
    over = p.get("stages") or {}          # per-stage overrides win over the tier's model
    for tname, t in tiers().items():
        ref = p["tiers"].get(tname)
        for s in t["stages"]:
            r = over.get(s) or ref
            if not r:
                continue
            info = model_info(r)
            rows.append((s, info["provider_id"], info["model"]))
    return rows


def apply_preset(name: str) -> dict:
    """Point every stage of the preset at its model (one row per stage, no
    fallback chain). Returns {stages, providers, missing_keys}."""
    import db

    rows = preset_rows(name)
    providers = sorted({p for _s, p, _m in rows})
    with db.get_cursor() as cur:
        cur.execute("SELECT provider_id, kind, enabled, api_key_env FROM llm_providers WHERE provider_id = ANY(%s)",
                    (providers,))
        known = {r["provider_id"]: dict(r) for r in cur.fetchall() or []}
        missing = [p for p in providers if p not in known]
        if missing:
            raise ValueError(f"provider(s) not configured: {', '.join(missing)} (Admin -> Models -> Providers)")
        for stage, pid, model in rows:
            cur.execute("DELETE FROM stage_model_config WHERE stage = %s", (stage,))
            cur.execute(
                "INSERT INTO stage_model_config (stage, priority, model_id, provider, provider_id, enabled, notes) "
                "VALUES (%s, 1, %s, %s, %s, TRUE, %s)",
                (stage, model, known[pid]["kind"], pid, f"preset {name}"))
        for pid in providers:
            if not known[pid]["enabled"]:
                cur.execute("UPDATE llm_providers SET enabled = TRUE WHERE provider_id = %s", (pid,))
    _invalidate()
    keys = [known[p]["api_key_env"] for p in providers
            if (known[p].get("api_key_env") or "").strip() and known[p]["api_key_env"].strip().lower() != "none"]
    return {"preset": name, "stages": len(rows), "providers": providers,
            "missing_keys": [k for k in keys if not os.getenv(k)]}


SMOKE_PROMPT = "Reply with the single word OK."


def _mask(text: str) -> str:
    try:
        from security.secret_redactor import redact_text

        text = redact_text(text)
    except Exception as e:  # noqa: BLE001 - fall back to the plain patterns below
        _log.info("model_setup.redactor_unavailable", error=type(e).__name__)
    import re

    text = re.sub(r"(?i)\b(sk-[A-Za-z0-9_-]{8,}|Bearer\s+[A-Za-z0-9._-]{8,})", "***", text)
    return text[:400]


def smoke_check(name: str, call=None) -> list[dict]:
    """One tiny live call per distinct model of a preset, sent the way the pipeline sends it
    (provider adapter kwargs, temperature 0 through the per-model parameter policy).

    ``preset apply`` used to print «ok» for every stage after only RESOLVING the model; a model
    that rejects a parameter (Claude Opus 5.6 and temperature=0) then failed at the first real
    stage call («Something went wrong preparing the plan»). Returns one row per model:
    {ref, stages, ok, error}. call(kwargs) is injectable for tests (default litellm.completion).
    """
    import model_params

    by_model: dict[tuple[str, str], list[str]] = {}
    for stage, pid, model in preset_rows(name):
        by_model.setdefault((pid, model), []).append(stage)
    out: list[dict] = []
    for (pid, model), stages in by_model.items():
        row = {"ref": f"{pid}/{model}", "stages": stages, "ok": False, "error": ""}
        try:
            from v2.provider_adapter import adapter_for_provider_id

            prow, adapter = adapter_for_provider_id(pid)
            if not prow or not adapter:
                row["error"] = f"provider {pid} is not configured or disabled"
                out.append(row)
                continue
            kwargs = {
                "model": f"{adapter.litellm_prefix or 'openai'}/{model}",
                "messages": [{"role": "user", "content": SMOKE_PROMPT}],
                "max_tokens": 16,
                "temperature": adapter.safe_temperature(model, 0.0),
                "timeout": 30,
            }
            kwargs.update(adapter.build_kwargs(prow, model, kwargs))
            model_params.apply(kwargs)
            if call is None:
                import litellm

                from cost import context as cost_ctx

                # setup probe: platform spend, not a customer's (like the provider Test button)
                with cost_ctx.platform_scope("setup", source="tools.first_run preset apply"),                         cost_ctx.scope(stage="preset_smoke"):
                    litellm.completion(**kwargs)
            else:
                call(kwargs)
            row["ok"] = True
        except Exception as e:  # noqa: BLE001 - reported per model, the operator decides
            row["error"] = _mask(f"{type(e).__name__}: {e}")
            _log.warning("model_setup.smoke_failed", model=row["ref"], error=type(e).__name__)
        out.append(row)
    return out


def _invalidate() -> None:
    try:
        from v2 import stage_models

        fn = getattr(stage_models, "invalidate_cache", None)
        if fn:
            fn()
    except Exception as e:  # noqa: BLE001 - the 60 s cache expires anyway
        _log.info("model_setup.cache_invalidate_failed", error=type(e).__name__)


def stage_usable(stage: str) -> tuple[bool, str, str]:
    """(usable, model, error_name) for one stage via the normal resolver."""
    try:
        from claude_runner import _get_litellm_model

        model, _provider = _get_litellm_model(stage)
        return bool(model), model or "", ""
    except Exception as e:  # noqa: BLE001 - ModelNotConfigured = not usable yet
        _log.info("model_setup.stage_not_usable", stage=stage, error=type(e).__name__)
        return False, "", type(e).__name__


def execution_usable() -> bool:
    return stage_usable("execution")[0]


def coverage() -> dict:
    """Every stage -> resolved model (or why not). complete = every stage of a
    required tier is usable."""
    out: dict = {}
    for s in all_stages():
        ok, model, err = stage_usable(s)
        out[s] = {"usable": ok, "model": model, "error": err}
    req = all_stages(required_only=True)
    missing = [s for s in req if not out[s]["usable"]]
    return {"complete": not missing, "missing": missing, "stages": out,
            "presets": sorted(presets())}
