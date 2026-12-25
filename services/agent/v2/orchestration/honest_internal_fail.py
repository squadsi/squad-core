"""v2/orchestration/honest_internal_fail.py — when spec_gen fails on OUR side, the
customer hears that honestly; a project-choice question is asked ONLY when the
request really is ambiguous (forensic-specgen 2026-11-08, clar_224fce25, deploy 4).

Incident: our validator rejected our own model's spec twice (a dependency cycle, then
a project marked as changed with no step) and the customer got error_spec_schema_invalid
— "could you specify which project(s) need editing?" — for a request that was specific.

honest-internal-fail (default on; off = the legacy classified copy):
  * our-side failure (spec_gen result.spec_reject.origin == "validator", or a
    schema-invalid / unparseable classification) -> ONE honest message, composed in
    English and rendered ONCE in the request's stored language through the shared
    language layer (any language; English on a translation failure). It names no
    internal tool / model / vendor and does not blame the request;
  * a project-choice question only when the request is actually ambiguous: the failure
    is about which project to change AND discovery listed >= 2 projects with low
    grounding (discovery_confidence < 0.72) AND the request names none of them.
"""
from __future__ import annotations

import re
from typing import Optional

HONEST_EN = (
    "⚠️ Something went wrong inside Squad while planning your request: its planner "
    "produced an inconsistent plan, so nothing was changed. There was nothing wrong with "
    "your request — please send it again as a new message and it gets planned from scratch.")

_INTERNAL_KEYS = ("error_spec_schema_invalid", "error_spec_unparseable")
_PROJECT_REASONS = ("edit_project_without_todo", "unknown_project", "multi_project_requires_contracts")
_LOW_GROUNDING = 0.72


def enabled() -> bool:
    return True


def is_internal(result: dict, key: str) -> bool:
    rj = (result or {}).get("spec_reject") or {}
    return rj.get("origin") == "validator" or key in _INTERNAL_KEYS


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", str(s or "").lower()).strip()


def _project_reason(result: dict) -> bool:
    from v2.agents.spec_recovery import reason_key  # noqa: PLC0415
    rj = (result or {}).get("spec_reject") or {}
    err = str((result or {}).get("error") or "")
    k = rj.get("reason_key") or reason_key(err.replace("spec schema invalid:", "").strip())
    return k in _PROJECT_REASONS or "edit_project_ids" in err.lower()


def ambiguous_projects(result: dict, session_data: dict, request: str,
                       project_names: Optional[dict]) -> list:
    """Names of the equally-likely projects to ask about, or [] (= not ambiguous)."""
    sd = session_data or {}
    names = project_names or {}
    affected = [str(p) for p in (sd.get("discovery_affected_project_ids") or []) if p]
    if len(affected) < 2 or not _project_reason(result):
        return []
    raw_conf = sd.get("discovery_confidence")
    conf = float(raw_conf) if isinstance(raw_conf, (int, float)) else 1.0   # unknown = well grounded
    if conf >= _LOW_GROUNDING:
        return []
    req = _norm(request)
    for pid in affected:
        nm = _norm(names.get(pid) or "")
        if pid.lower() in req or (len(nm) >= 3 and nm in req):
            return []   # the customer named one -> not ambiguous
    return [names.get(pid) or pid for pid in affected][:6]


def project_question_en(choices: list) -> str:
    listed = ", ".join(f"“{c}”" for c in choices[:-1]) + f" or “{choices[-1]}”"
    return (f"Which project should this change go into: {listed}? "
            "You can name more than one.")
