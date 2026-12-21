"""Which SERVICE a consumer must call for a contract, and through which base-URL key (F2, 2026-11-09).

S-AKXQ8J (Acme funnel builder): the contract funnel_ai_guide_step says POST /v1/funnel-ai/guide-step,
served by the AI service. The planner and the executor LAW gave method, path and fields, never WHICH service,
so the Main App called it on environment.API (Backend V1) -> proven wrong_service at finalize, never repaired.

This module names the target for a consumer party:

  * the producer project (the service that serves the route);
  * the consumer's base-URL key bound to that project (environment.<KEY> in Angular env files, .env keys,
    config members), found by scanning the consumer checkout's config files and binding each key with the
    SAME binder the finalize checker uses (service_bind.bind) - so plan time and check time agree;
  * the other base keys that point at OTHER services (named, so "don't call it there" is concrete).

Pure apart from reading a handful of small config files under the given roots. Never raises; unknown parts
are omitted (the line still names the target service).
"""
from __future__ import annotations

import glob
import os
import re
from typing import Iterable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.contracts.target_service")

# Config files that declare base URLs (the base_url catalogue + common .env shapes).
_FILES = ("src/environments/environment.ts", "src/environments/environment.prod.ts",
          "environments/environment.ts", "src/config.ts", "src/app/config.ts", ".env", ".env.production",
          ".env.example", "config/*.ts")
_MAX_BYTES = 200_000
# KEY: 'https://host/...'  /  KEY = "https://..."  /  KEY=https://...
_KV = re.compile(r"""(?m)^[ \t]*(?:export[ \t]+)?(?:const[ \t]+)?([A-Za-z_]\w*)[ \t]*[:=][ \t]*['"\x60]?(https?://[^\s'"\x60,;]+)""")


def roots_for_project(project_id: str, spec_id: str = "") -> list:
    """Checkout roots of a project: the workspace pool (when on) + the local clone dirs. Never raises."""
    out: list = []
    try:
        from v2.contracts.base_url import roots_for  # noqa: PLC0415
        out += list(roots_for(spec_id, project_id) or []) if spec_id else []
    except Exception as e:  # noqa: BLE001
        _log.debug("target_service_pool_roots_failed", error=str(e)[:120])
    try:
        from workspace.local_repo import WORKSPACES_ROOT  # noqa: PLC0415
        base = os.path.join(str(WORKSPACES_ROOT), str(project_id or ""))
        if project_id and os.path.isdir(base):
            out += [os.path.join(base, d) for d in sorted(os.listdir(base))
                    if os.path.isdir(os.path.join(base, d)) and not d.startswith(".")]
    except Exception as e:  # noqa: BLE001
        _log.debug("target_service_clone_roots_failed", error=str(e)[:120])
    return out


def base_texts(roots: Iterable) -> dict:
    """{path: text} of the base-URL config files under the roots (small files only)."""
    texts: dict = {}
    for root in roots or []:
        r = str(root or "")
        if not r or not os.path.isdir(r):
            continue
        for pat in _FILES:
            for path in sorted(glob.glob(os.path.join(r, pat)))[:12]:
                try:
                    if os.path.getsize(path) > _MAX_BYTES:
                        continue
                    with open(path, encoding="utf-8", errors="replace") as fh:
                        texts.setdefault(os.path.relpath(path, r), fh.read())
                except OSError as e:
                    _log.debug("target_service_read_failed", path=path[-80:], error=str(e)[:80])
    return texts


def _host(url: str) -> str:
    return str(url or "").split("://", 1)[-1].split("/", 1)[0][:80]


def base_keys(texts: dict) -> dict:
    """{key: url} declared in the config texts (first value wins)."""
    out: dict = {}
    for _p, t in sorted((texts or {}).items()):
        for m in _KV.finditer(t or ""):
            out.setdefault(m.group(1), m.group(2))
    return out


def _expr(key: str, texts: dict) -> str:
    """How code reads the key: environment.KEY for Angular env files, else the key itself."""
    for p, t in (texts or {}).items():
        if "environment" in p and re.search(r"\b" + re.escape(key) + r"\s*:", t or ""):
            return f"environment.{key}"
    return key


def resolve(contract: dict, consumer_project: Optional[dict], catalog: list, texts: dict) -> dict:
    """{producer_id, producer_name, key, expr, host, others:[(expr, host, project_name)]}. Never raises."""
    out: dict = {"producer_id": "", "producer_name": "", "key": "", "expr": "", "host": "", "others": []}
    try:
        prod = (contract or {}).get("producer") or {}
        pid = str(prod.get("project_id") or "")
        cat = [p for p in (catalog or []) if isinstance(p, dict) and p.get("id")]
        pp = next((p for p in cat if p.get("id") == pid), None) or {}
        out["producer_id"], out["producer_name"] = pid, str(pp.get("name") or "")
        if not texts or not pid:
            return out
        from v2.contracts.service_bind import bind  # noqa: PLC0415
        for key, url in base_keys(texts).items():
            proj, _why = bind(key, cat, texts, consumer_project, {pid})
            if proj is None:
                continue
            if proj.get("id") == pid:
                if not out["key"]:
                    out.update(key=key, expr=_expr(key, texts), host=_host(url))
            elif len(out["others"]) < 4:
                out["others"].append((_expr(key, texts), _host(url), str(proj.get("name") or proj.get("id"))))
    except Exception as e:  # noqa: BLE001
        _log.warning("target_service_resolve_failed", error=str(e)[:160])
    return out


def target_line(contract: dict, role: str, target: dict) -> str:
    """One binding line for a CONSUMER: the service + base-URL key to call, and where NOT to call it."""
    if str(role or "").lower() != "consumer" or not (target or {}).get("producer_name"):
        return ""
    ep = (contract or {}).get("endpoint") or {}
    route = f"{str(ep.get('method') or '').upper()} {ep.get('path') or ''}".strip()
    line = (f"TARGET SERVICE (binding): {route} is served by {target['producer_name']} - the consumer MUST call "
            f"it on that service's base URL")
    if target.get("expr"):
        line += f", base-URL key {target['expr']}" + (f" (= {target['host']})" if target.get("host") else "")
    line += "."
    if target.get("others"):
        line += " Do NOT call it on " + "; ".join(
            f"{e} ({h} = {n})" for e, h, n in target["others"]) + "."
    return line


def target_for(contract: dict, role: str, consumer_project: Optional[dict], *, catalog: Optional[list] = None,
               tenant_id: str = "", spec_id: str = "", texts: Optional[dict] = None) -> str:
    """target_line with the catalog / checkout looked up when not given. Never raises."""
    try:
        if str(role or "").lower() != "consumer" or not isinstance(contract, dict):
            return ""
        cat = catalog if catalog is not None else tenant_catalog(
            tenant_id or str((consumer_project or {}).get("tenant_id") or ""))
        if texts is None:
            texts = base_texts(roots_for_project(str((consumer_project or {}).get("id") or ""), spec_id))
        return target_line(contract, role, resolve(contract, consumer_project, cat, texts))
    except Exception as e:  # noqa: BLE001
        _log.warning("target_service_line_failed", error=str(e)[:160])
        return ""


def law_enabled(tenant_id: str = "") -> bool:
    """contract-law-target (default on): the executor's contract LAW names the target service + base key."""
    return True


def law_target(contract: dict, role: str, project_id: str, project: Optional[dict] = None,
               meta: Optional[dict] = None) -> str:
    """The TARGET SERVICE line appended to a consumer's contract LAW block (claude_runner), '' otherwise."""
    m = meta if isinstance(meta, dict) else {}
    proj = dict(project or {}) if isinstance(project, dict) else {}
    proj.setdefault("id", project_id)
    tenant = str(m.get("tenant_id") or proj.get("tenant_id") or "")
    if str(role or "").lower() != "consumer" or not law_enabled(tenant):
        return ""
    line = target_for(contract, role, proj, tenant_id=tenant, spec_id=str(m.get("spec_id") or ""))
    if line:
        _log.info("contract_law_target", contract_id=str((contract or {}).get("id") or "")[:60],
                  project_id=str(project_id)[:20], keyed="base-URL key" in line)
    return line


def with_target(law: str, contract: dict, role: str, project_id: str, project: Optional[dict] = None,
                meta: Optional[dict] = None) -> str:
    """A contract LAW block + its TARGET SERVICE line (consumer only; the block unchanged otherwise)."""
    if not law:
        return law
    try:
        line = law_target(contract, role, project_id, project, meta)
    except Exception as e:  # noqa: BLE001
        _log.warning("target_service_with_target_failed", error=str(e)[:160])
        line = ""
    return law + "\n" + line if line else law


def tenant_catalog(tenant_id: str) -> list:
    """The tenant's projects (service-binding candidates). [] on any failure."""
    if not tenant_id:
        return []
    try:
        import db  # noqa: PLC0415
        return [p for p in (db.get_projects_by_tenant(tenant_id) or []) if isinstance(p, dict)]
    except Exception as e:  # noqa: BLE001
        _log.warning("target_service_catalog_failed", error=str(e)[:120])
        return []


__all__ = ["base_keys", "base_texts", "law_enabled", "law_target", "resolve", "roots_for_project", "target_for",
           "target_line", "tenant_catalog", "with_target"]
