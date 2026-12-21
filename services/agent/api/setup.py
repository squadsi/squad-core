"""First-run setup status (squad-core).

GET /api/setup/status is public and returns only booleans / names — never a
secret — so the admin UI can show a "finish setup" checklist before anyone
can log in.
"""
from __future__ import annotations

import os

from fastapi import APIRouter, Depends, HTTPException

from api.admin import verify_super_admin
from api.ops_audit import audited
from observability.logging import get_logger

_log = get_logger("api.setup")

router = APIRouter(prefix="/api/setup", tags=["setup"])


def _provider_keys() -> list[str]:
    names = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY", "GLM_API_KEY", "ZHIPU_API_KEY", "MOONSHOT_API_KEY",
             "XAI_API_KEY", "OPENROUTER_API_KEY", "OPENAI_COMPATIBLE_API_KEY", "GEMINI_API_KEY")
    return [n for n in names if os.getenv(n)]


def _db_ok() -> bool:
    try:
        import db

        with db.get_cursor() as cur:
            cur.execute("SELECT 1")
            return True
    except Exception as e:  # noqa: BLE001
        _log.warning("setup.db_check_failed", error=type(e).__name__)
        return False


def _operator_exists() -> bool:
    try:
        import operators

        return operators.get_operator() is not None
    except Exception as e:  # noqa: BLE001
        _log.info("setup.operator_check_failed", error=type(e).__name__)
        return False


def _github_app_missing() -> list[str]:
    """Names of the GitHub App settings still unset ([] when complete or SQ_GIT_HOST=local).
    GITHUB_APP_NAME has no default: each install names its own App (the install link)."""
    if __import__("githost").is_local():
        return []
    missing = [n for n in ("GITHUB_APP_ID", "GITHUB_APP_NAME") if not os.getenv(n, "").strip()]
    if not (os.getenv("GITHUB_APP_PRIVATE_KEY") or os.getenv("GITHUB_APP_PRIVATE_KEY_FILE")):
        missing.append("GITHUB_APP_PRIVATE_KEY_FILE")
    return missing


def _github_installations() -> int:
    """How many GitHub App installations are bound to the workspace (0 on the local host:
    nothing to bind). Without one, Squad cannot clone or open a pull request."""
    if __import__("githost").is_local():
        return 0
    try:
        import operators
        from api.github_app import _get_installations

        return len([i for i in _get_installations(operators._tenant_id())
                    if isinstance(i, dict) and i.get("installation_id")])
    except Exception as e:  # noqa: BLE001 - shown as "not bound" on the Setup page
        _log.info("setup.installations_check_failed", error=type(e).__name__)
        return 0


@router.get("/status")
async def setup_status():
    from security.admin_static_secret import current as _admin_token

    providers_in_db = 0
    try:
        import db

        with db.get_cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM llm_providers WHERE enabled IS NOT FALSE")
            row = cur.fetchone()
            providers_in_db = int((row or {}).get("n") or 0) if isinstance(row, dict) else int(row[0])
    except Exception as e:  # noqa: BLE001
        _log.warning("setup.providers_count_failed", error=type(e).__name__)
        providers_in_db = 0
    keys = _provider_keys()
    github_missing = _github_app_missing()
    local_host = __import__("githost").is_local()
    installs = 0 if (local_host or github_missing) else _github_installations()
    usable = False
    import model_setup

    cov = model_setup.coverage()
    usable = cov["complete"]
    steps = {
        "database": _db_ok(),
        "admin_access": bool(_admin_token()) or bool(os.getenv("SQ_SUPER_ADMIN_EMAILS")),
        "model_provider": usable,   # every required stage resolves to a usable model
        "operator": _operator_exists(),
        # a GitHub App (id + private key + the App's own name) with an installation bound
        # to the workspace, or the local git host (SQ_GIT_HOST=local: bare repos, local PR records)
        "github_app": not github_missing and (local_host or installs > 0),
    }
    return {
        "edition": "squad-core",
        "complete": all(steps.values()),
        "steps": steps,
        "provider_key_env_present": keys,
        "providers_in_db": providers_in_db,
        "models": {"missing_stages": cov["missing"], "presets": cov["presets"],
                   "hint": "" if usable else "python -m tools.first_run preset apply <" + "|".join(cov["presets"]) + ">"},
        "channels": [c.strip() for c in os.getenv("SQ_CHANNELS", "web,log").split(",") if c.strip()],
        "git_host": __import__("githost").current().name,
        # env var NAMES still unset for the GitHub host (never values); [] on the local host
        "github_app_missing": github_missing,
        # installations bound to the workspace; 0 with the App configured -> bind one
        "github_installations": installs,
        "github_hint": "" if (local_host or github_missing or installs) else
                       "python -m tools.first_run github-install --installation-id N",
        "docs": "README.md#quickstart-5-commands",
    }


# ── model presets (admin) — the Setup wizard's "pick a preset" step ─────────

@router.get("/presets", dependencies=[Depends(verify_super_admin)])
async def presets():
    """model_presets/presets.json with, per preset: the model per tier, the
    providers it needs, which of them are configured, and which key env vars are
    missing on the server (names only, never values)."""
    import db  # noqa: PLC0415
    import model_setup  # noqa: PLC0415

    with db.get_cursor() as cur:
        cur.execute("SELECT provider_id, api_key_env, enabled FROM llm_providers")
        known = {r["provider_id"]: dict(r) for r in cur.fetchall() or []}
    out = []
    for name, p in model_setup.presets().items():
        tiers = {}
        need: set[str] = set()
        for tname, ref in (p.get("tiers") or {}).items():
            if not ref:
                continue
            info = model_setup.model_info(ref)
            tiers[tname] = {"model": info.get("model"), "provider_id": info.get("provider_id")}
            need.add(info.get("provider_id") or "")
        need.discard("")
        missing_providers = sorted(x for x in need if x not in known)
        keys = sorted({(known[x].get("api_key_env") or "").strip() for x in need if x in known}
                      - {"", "NONE", "none"})
        out.append({"name": name, "label": p.get("label") or name, "description": p.get("description") or "",
                    "tiers": tiers, "providers": sorted(need), "missing_providers": missing_providers,
                    "missing_keys": [k for k in keys if not os.getenv(k)]})
    return {"presets": out}


@router.post("/presets/{name}/apply", dependencies=[Depends(verify_super_admin), Depends(audited("models.preset_apply"))])
async def apply_preset(name: str):
    """Point every stage at the preset's models (same as `python -m tools.first_run preset apply`)."""
    import model_setup  # noqa: PLC0415

    try:
        res = model_setup.apply_preset(name)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    cov = model_setup.coverage()
    return {**res, "complete": cov["complete"], "missing_stages": cov["missing"]}


# ── opt-in telemetry (P0-09): OFF by default; this is the UI toggle ──────────
@router.get("/telemetry", dependencies=[Depends(verify_super_admin)])
async def telemetry_status():
    """Is anonymous usage reporting on, where would it go, and the EXACT payload it would send."""
    import asyncio  # noqa: PLC0415

    import telemetry  # noqa: PLC0415

    st = await asyncio.to_thread(telemetry.status)
    return {**st, "preview": await asyncio.to_thread(telemetry.preview)}


@router.put("/telemetry", dependencies=[Depends(verify_super_admin), Depends(audited("telemetry.toggle"))])
async def telemetry_toggle(body: dict):
    """{"enabled": true|false}. An env SQ_TELEMETRY setting overrides this toggle (reported as source=env)."""
    import asyncio  # noqa: PLC0415

    import telemetry  # noqa: PLC0415

    if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
        raise HTTPException(status_code=400, detail='body must be {"enabled": true|false}')
    await asyncio.to_thread(telemetry.set_enabled, body["enabled"])
    return await asyncio.to_thread(telemetry.status)
