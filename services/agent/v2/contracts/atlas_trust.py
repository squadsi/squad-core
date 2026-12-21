"""When is "the producer does not serve it" PROVEN? (contract-engine follow-up #1, spec_e9dbb034).

spec_e9dbb034 (Example, Studyportal#214 + v1API#360) posted RED "producer delivered a diff
with no route registration and POST /v1/mylecturecontents is not served by the producer
project - promised but never built" although v1API serves it:
MAS.APII/Controllers/API.cs:1499 [HttpPost("mylecturecontents")] under the class-level
[Route("v1")]. The producer todo only edited a DTO and a service (APIService.cs), so the
route had to be found OUTSIDE the diff.

Root cause - the verifier treated the ATLAS as a complete list of the producer routes and a
route missing from it as proof of absence:
  * atlas.db.producer_routes_for() reads kind=endpoint rows with LIMIT 500 and no ORDER BY;
    v1API has 542 endpoint rows, so an arbitrary 42 are dropped on every read;
  * worse, the atlas never indexed the 253-route [Route("v1")] controller in API.cs
    (9 /v1 rows of 542, none for mylecturecontents).
The P2b route index (the producer checkout) is the only source that sees API.cs; whenever
that checkout was not read for the producer party (checkout unavailable / not cloned, scan
skipped, replay without a tarball) the verdict fell back to "atlas says absent" ->
no_producer_impl -> RED.

Rule: absence from the atlas is evidence of absence only
when (a) the atlas read was complete (fewer rows than the cap) AND (b) the producer checkout
was actually scanned by the route index for this spec (repo-context files present for the
producer party) - two independent sources both miss the route. Otherwise the producer side
is UNKNOWN (couldn't verify), never RED. Presence evidence is never discarded. Legacy / pure
callers that pass no party files keep the old behaviour. Pure, never raises.
"""
from __future__ import annotations

from observability.logging import get_logger

_log = get_logger("squadcode.contracts.atlas_trust")
_TRUTHY = {"1", "true", "on", "yes", "enabled"}
ATLAS_ROUTE_CAP = 5000


def on() -> bool:
    """atlas absence alone never proves never-built."""
    return True


class PartialRoutes(list):
    """A producer route list known to be INCOMPLETE (the atlas read hit its cap)."""
    partial = True


def is_partial(served) -> bool:
    return bool(getattr(served, "partial", False))


def mark(rows: list, cap: int = ATLAS_ROUTE_CAP) -> list:
    """rows read with limit=cap+1: more than cap -> PartialRoutes (the first cap rows)."""
    if len(rows) > cap:
        _log.warning("atlas_routes_truncated", rows=len(rows), cap=cap)
        return PartialRoutes(rows[:cap])
    return rows


def read_routes(reader, tenant_id: str, *, workspace_id: str, project_id: str):
    """atlas.db.producer_routes_for with limit=cap+1 (its default LIMIT 500 cut v1API's
    542 rows); readers without a limit parameter are called as before."""
    try:
        return reader(tenant_id, workspace_id=workspace_id, project_id=project_id,
                      limit=ATLAS_ROUTE_CAP + 1)
    except TypeError as e:
        _log.debug("atlas_trust_reader_no_limit", error=str(e)[:120])
        return reader(tenant_id, workspace_id=workspace_id, project_id=project_id)


def absence_proven(served, prod_full, *, files_given: bool) -> tuple:
    """(proven, why) - may the verifier call a route missing from ``served`` (atlas)
    not served by the producer?"""
    try:
        if is_partial(served):
            return False, "atlas route list is truncated"
        if not files_given:
            return True, "no party files (legacy caller)"
        from .full_files import SCANNED_KEY, repo_context_on, repo_files  # noqa: PLC0415
        if not repo_context_on():
            return True, "repo context off"
        if repo_files(prod_full) or SCANNED_KEY in (prod_full or {}):
            return True, "checkout scanned and atlas both miss it"
        return False, "producer checkout not scanned; the atlas alone is incomplete"
    except Exception as e:  # noqa: BLE001
        _log.warning("atlas_trust_failed", error=str(e)[:160])
        return False, "check error"


__all__ = ["ATLAS_ROUTE_CAP", "PartialRoutes", "absence_proven", "is_partial", "mark", "on", "read_routes"]
