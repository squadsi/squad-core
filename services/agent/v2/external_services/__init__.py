"""External services a tenant's code talks to that are NOT repos in the workspace (sq-external, 2026-11-22).

Owner 2026-11-22: Example's superagent reaches the Orbit (مدار) practice/test engine (OrbitClient ->
settings.orbit_base_url, X-API-Key) and v1API proxies it (OrbitController, MAS_ORBIT_* tables) - but Orbit is no
repo of the workspace, so Squad had no idea what it is, its API, its auth or where it lives, and the owner had
no way to tell Squad about "external things".

  discover.py   PURE. Candidates from the code: own HTTP clients (doc line, aliases, auth header, contract paths),
                *_base_url / BaseUrl / *_URL settings, vendor SDKs (Bedrock, Stripe, OpenAI ...), literal hosts;
                a base that points at a sibling repo of the workspace is never external.
  registry.py   The per-workspace record (workspace doc EXTERNAL_SERVICES.json - no migration): discovered
                candidates merged with what the owner said (owner wins); planner / spec section; contract-check
                matcher; refresh from the code (route_truth facts, cached per repo SHA).
  intake.py     Chat: «ضيف خدمة خارجية اسمها مدار …» / "add external service Orbit …" (owner only),
                «شو الخدمات الخارجية؟» (list), «شيل الخدمة الخارجية مدار»; and the ONE plain question before
                planning when a request names a service Squad found in the code but nobody described yet.

  source_repo.py  sq-external2: a service's SOURCE REPO Squad can READ, never change («الخدمة X كودها بـ <github
                link>»): tenant-scoped access check (its own GitHub App installation, or public) - else one line saying
                exactly what access is missing; read-only index (real routes, settings, README) for the planner / spec
                and the contract check; never a PR there. (default on).

(default on; "off" in the flag store = previous behaviour, no restart).
"""
from __future__ import annotations


def enabled(tenant_id: str = "") -> bool:
    return True


__all__ = ["enabled"]
