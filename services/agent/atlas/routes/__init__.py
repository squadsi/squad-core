"""atlas.routes - repo-level HTTP route resolver (the PRODUCER side of the atlas).

Why this exists (2026-10-22 atlas-accuracy audit): per-file regex extraction could
not see routes whose effective path is assembled ACROSS declarations or files -
a controller-level [Route("v1")] read from more than 6 lines above the class,
[Route] inherited from a base controller, partial controllers, conventional
MapControllerRoute routes, minimal-API MapGroup/MapGet, Django include()
prefixes, DRF router registrations, FastAPI include_router prefixes, Express
app.use('/prefix', router) mounts, Next.js app-router route.ts files. It also
never saw files over the scanner's 100 KB cap (the 253-route API.cs controller).
This module resolves the complete route table for a whole repo in one pass so the
atlas stores what the server actually serves.

Contract:
    resolve_repo(files: Mapping[rel_path, text]) -> list[Route]
Pure, stdlib-only, self-contained (no package-relative imports, so it can also be
shipped verbatim into a read-only measurement run). Never raises on bad source:
a file that fails to parse contributes zero routes.

Not producers (deliberately ignored): Angular/React/Vue frontends - their
http.get('/api/x') calls are CONSUMER evidence handled by the http_calls scan.
"""
from __future__ import annotations

import logging
import re
from typing import Mapping

from ._common import (
    _GENERATED_RE,
    HTTP_VERBS,
    Route,
    _slash,
    compare,
    is_excluded,
    norm_path,
    route_key,
)
from .csharp import _cs_resolve, _cs_scan_file, _CsClass
from .python import _django_resolve, _PyRepo, _pyweb_resolve
from .typescript import _TS_EXTS, _ts_resolve

_log = logging.getLogger("atlas.routes")

# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------

_CANDIDATE_RE = re.compile(
    r"\[\s*(?:[^\[\]\n]*,\s*)?(?:Http(?:Get|Post|Put|Delete|Patch|Options|Head)|Route|ApiController|AcceptVerbs|Area)\b"
    r"|\bMap(?:Get|Post|Put|Delete|Patch|Methods|Group|ControllerRoute|AreaControllerRoute|Route|DefaultControllerRoute)\s*\("
    r"|:\s*(?:Controller|ControllerBase)\b|\bconst\s+string\b|Controller\b"
    r"|urlpatterns|ROOT_URLCONF|\.register\s*\(|include_router|register_blueprint|APIRouter|Blueprint|FastAPI\s*\(|Flask\s*\("
    r"|\bclass\s+\w+\s*\([^)]*(?:View|ViewSet|Mixin)[^)]*\)|@api_view|@action\b|\.as_view\(|@require_"
    r"|\bdef\s+(?:get|post|put|patch|delete|list|create|retrieve|update|partial_update|destroy)\s*\("
    r"|express|Router\s*\(|@Controller|setGlobalPrefix|export\s+(?:async\s+)?function\s+(?:GET|POST|PUT|PATCH|DELETE)\b"
    r"|export\s+(?:const|let)\s+(?:GET|POST|PUT|PATCH|DELETE)\b|\.use\s*\("
)


def is_candidate(rel: str, text: str) -> bool:
    """Cheap pre-filter: could this file contribute to the repo's route table?
    (route declarations, mount points, base controllers, const route strings,
    view classes referenced by routers). The scanner uses it to hand the resolver
    a complete-but-small file set on DELTA re-indexes."""
    r = rel.replace("\\", "/")
    if not r.endswith((".cs", ".py") + _TS_EXTS) or is_excluded(r):
        return False
    if r.endswith(_TS_EXTS) and ("/pages/api/" in "/" + r or re.search(r"(^|/)app/(.+/)?route\.[cm]?[jt]sx?$", r)):
        return True
    return bool(_CANDIDATE_RE.search(text or ""))


def resolve_repo(files: Mapping[str, str], *, max_bytes: int = 5_000_000) -> list[Route]:
    """Resolve every HTTP route the repo serves. files maps repo-relative POSIX
    path -> source text (non-route files may be included; they are cheap)."""
    src = {r.replace("\\", "/"): t for r, t in files.items()
           if isinstance(t, str) and len(t) <= max_bytes and not is_excluded(r.replace("\\", "/"))}
    out: list[Route] = []
    consts: dict[str, str] = {}
    classes: dict[str, list[_CsClass]] = {}
    conv: list = []
    minimal: list[Route] = []
    for rel, text in src.items():
        if rel.endswith(".cs") and not _GENERATED_RE.search(rel):
            try:
                _cs_scan_file(rel, text, consts, classes, conv, minimal)
            except (RecursionError, ValueError, IndexError) as e:
                _log.debug("atlas.routes cs scan skipped %s: %s", rel, e)
                continue
    if classes:
        try:
            out.extend(_cs_resolve(classes, conv, consts))
        except (RecursionError, ValueError) as e:
            _log.warning("atlas.routes csharp resolve failed: %s", e)
    out.extend(minimal)
    if any(r.endswith(".py") for r in src):
        try:
            repo = _PyRepo(src)
            out.extend(_django_resolve(repo))
            out.extend(_pyweb_resolve(repo))
        except (RecursionError, ValueError) as e:
            _log.warning("atlas.routes python resolve failed: %s", e)
    try:
        out.extend(_ts_resolve(src))
    except (RecursionError, ValueError) as e:
        _log.warning("atlas.routes typescript resolve failed: %s", e)
    seen: set = set()
    uniq: list[Route] = []
    for r in out:
        k = (r.method, norm_path(r.path), r.file)
        if k in seen:
            continue
        seen.add(k)
        uniq.append(r)
    uniq.sort(key=lambda r: (r.file, r.line, r.method, r.path))
    return uniq


__all__ = ["Route", "compare", "is_candidate", "is_excluded", "norm_path", "resolve_repo", "route_key"]
