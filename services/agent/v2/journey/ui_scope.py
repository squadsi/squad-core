"""v2/journey/ui_scope.py — which pages a journey's ui step may open (sq-card-1121b, owner 2026-11-21).

spec_19c9cbc8 (superagent#58 + v1API#461) changed an agent prompt and a .NET controller — no front-end file — yet the
journey got «BR-2-show-all-courses», a ui step on «/» looking for a «course» control → "no control" → journey 0/1.
Rule: a ui step (an owner call's ui block, a visitor walk) only on a page the PR changes, or a page whose front code
calls one of the changed routes (it renders what they answer; evidence = the front's own call sites). A back-end /
agent-only change → [] → the journey is API-only (spec.ui_scope + the API_ONLY_RULE prompt line).

* allowed_pages(changes, recipe, changed_pages, evidence, svc_changed) — PURE: list | [] | None (unknown → as before).
* evidence_pages(front_root, routes, changed_routes) — pages whose code calls a changed back route (any method).
* attach(reach, …) — sets reach["ui_pages"] for run.execute. Never raises.

journey-ui-scope (default on; =off → as before).
"""
from __future__ import annotations

import asyncio
from typing import Optional

from observability.logging import get_logger

log = get_logger("squadcode.journey")

_OFF = ("0", "off", "false", "no")


def enabled(tenant_id: str = "") -> bool:
    return True


def evidence_pages(front_root: str, routes: list, changed: Optional[list]) -> list:
    """The front pages whose code calls one of the changed back routes (any method). [] when none / unknown."""
    keys = {str(c) for c in changed or [] if str(c).split(" ")[0] in ("GET", "POST", "PUT", "PATCH", "DELETE", "ANY")}
    pick = [dict(r) for r in routes or [] if f"{str(r.get('method') or '').upper()} {r.get('path')}" in keys]
    for r in pick:
        r.pop("ui_pages", None)
    if not pick or not front_root:
        return []
    from v2.journey import run as _run  # noqa: PLC0415
    _run.front_call_pages(front_root, pick, methods=("GET", "POST", "PUT", "PATCH", "DELETE", "ANY"))
    return sorted({p for r in pick for p in r.get("ui_pages") or []})[:12]


def allowed_pages(changes: Optional[list], recipe: dict, changed_pages: list, evidence: list,
                  svc_changed: Optional[list] = None) -> Optional[list]:
    """PURE. The PR's files unknown → None. No front-end / service-page file changed → only the evidence pages
    ([] → API-only). Front files changed and their pages known → changed + evidence pages. Front files changed but
    their pages not resolved → None (never narrow on a guess)."""
    if changes is None:
        return None
    from v2.journey import visual as _vis  # noqa: PLC0415
    ui = _vis.front_changes(changes, _vis.front_repo_names(recipe) or None)
    if not ui and not svc_changed and not any(":" in str(p) for p in changed_pages or []):
        return list(evidence or [])
    if changed_pages:
        return list(dict.fromkeys([*changed_pages, *(evidence or [])]))
    return None


async def attach(reach: dict, changes: Optional[list], recipe: dict, routes: list, abs_repos: dict,
                 visual: Optional[dict], run_dir: str, repos: dict, *, tenant_id: str = "") -> None:
    if not enabled(tenant_id):
        return
    try:
        from v2.journey import visual as _vis  # noqa: PLC0415
        fr_root = abs_repos.get((recipe.get("front") or {}).get("repo") or "", "")
        ev = await asyncio.to_thread(evidence_pages, fr_root, routes, reach.get("changed_routes")) \
            if reach.get("changed_routes") else []
        svc = (visual or {}).get("service_changed") if visual else \
            (await asyncio.to_thread(_vis.service_changes, changes, recipe, run_dir, repos) if changes else [])
        reach["ui_pages"] = allowed_pages(changes, recipe, reach.get("changed_pages") or [], ev, svc)
        log.info("journey.ui_scope", pages=None if reach["ui_pages"] is None else len(reach["ui_pages"]),
                 api_only=reach["ui_pages"] == [])
    except Exception as e:  # noqa: BLE001 — unknown scope: as before
        log.warning("journey.ui_scope_failed", error=type(e).__name__)
        reach["ui_pages"] = None


__all__ = ["enabled", "evidence_pages", "allowed_pages", "attach"]
