"""v2/agents/diagnosis/topology_lens.py — the topology lens (S3.2, SHADOW).

Given the deployment-topology substrate (S3.0) + a cause_class (S3.1), reason in
TOPOLOGY terms — compare the origin that SERVES the frontend with the origin the
content/API is on — to see the class of bug that is invisible in any single repo
(SCORM: the SPA holds window.API on one origin, the iframe is served from
another → the content can't read window.parent.API).

This slice is the DETERMINISTIC core + the two read-only, NO-NETWORK tools. It is
PURE (substrate injected) → unit-tested. Wired SHADOW (log `diagnosis.topology_
shadow`) ; nothing consumes the verdict yet. The
LLM file-localization agent (which turns the verdict into a RootCause file) and
the runtime confirmation (S3.3 probe) are separate slices.

Hardened per review: cross-origin is the NORMAL architecture, so the verdict is
CLASS-CONDITIONAL — an origin split only flags the classes where it is the
pathology (api-discovery / frame-access). CORS needs the S3.3 probe to confirm;
here it stays `None` (not a bug on origin-split alone).
"""
from __future__ import annotations

from v2.topology import normalize_origin

from .cause_class import (
    CORS,
    CROSS_ORIGIN_API,
    CROSS_ORIGIN_FRAME,
    FRAME_DENIED,
)

# The origin-split alone is PATHOLOGICAL for these (the content is denied access
# to a parent/adapter on a different origin). For CORS a split is normal until a
# probe proves ACAO is actually missing → left None here.
_SPLIT_IS_PATHOLOGICAL = frozenset({CROSS_ORIGIN_API, CROSS_ORIGIN_FRAME, FRAME_DENIED})


def compare_origins(url_a: str, url_b: str, topology: dict | None = None) -> dict:
    """PURE, no network. Same-origin verdict (scheme+host+port) + each side's
    role from the substrate + a reverse-proxy-path note (same host, /api vs SPA
    path → NOT truly cross-origin even if the code looks absolute)."""
    a, b = normalize_origin(url_a), normalize_origin(url_b)
    if not a or not b:
        return {"comparable": False}
    roles = {o.get("url"): o.get("role") for o in (topology or {}).get("origins", [])}
    return {
        "comparable": True,
        "same_origin": a == b,
        "a": a, "b": b,
        "role_a": roles.get(a), "role_b": roles.get(b),
    }


def topology_verdict(topology: dict | None, cause_class: str) -> dict:
    """PURE. From the substrate + the class, is there a cross-origin split that is
    PATHOLOGICAL for this class? Returns is_cross_origin True/False/None
    (None = can't tell / not applicable / insufficient topology)."""
    origins = (topology or {}).get("origins", [])
    fe = sorted({o["url"] for o in origins if o.get("role") == "frontend"})
    served = sorted({o["url"] for o in origins
                     if o.get("role") in ("api", "frontend")})
    api = sorted({o["url"] for o in origins if o.get("role") == "api"})

    if cause_class not in _SPLIT_IS_PATHOLOGICAL:
        # e.g. CORS — an origin split is normal; needs the S3.3 probe.
        return {"is_cross_origin": None, "cause_class": cause_class,
                "note": "split not pathological for this class (needs probe)"
                if cause_class == CORS else "class is not origin-split based",
                "frontend": fe, "api": api}
    if not fe or not api:
        return {"is_cross_origin": None, "cause_class": cause_class,
                "note": "insufficient topology (need both a frontend and an api origin)",
                "frontend": fe, "api": api}
    # distinct frontend vs api origins → the content/adapter live on different
    # origins → the api-discovery/frame-access pathology.
    cross = bool(set(fe) - set(api)) and bool(set(api) - set(fe))
    return {"is_cross_origin": cross, "cause_class": cause_class,
            "frontend": fe[:3], "api": api[:3], "served": served[:5],
            "note": "frontend origin != api/content origin"
            if cross else "frontend and api share an origin"}


def build_topology_hint(verdict: dict | None) -> str:
    """S3.2b — turn a CONFIRMED cross-origin verdict into a spec-gen hint that
    points the fix at the FRONTEND (make it same-origin), NOT the backend — the
    exact steer the ~10 SCORM backend specs needed. '' unless the verdict is a
    pathological cross-origin split (so nothing fires on a normal split). PURE."""
    if not verdict or verdict.get("is_cross_origin") is not True:
        return ""
    fe = ", ".join(f"`{u}`" for u in (verdict.get("frontend") or []))
    api = ", ".join(f"`{u}`" for u in (verdict.get("api") or []))
    cls = str(verdict.get("cause_class") or "")
    lines = [
        "## 🌐 CROSS-ORIGIN — deployment topology (fix the FRONTEND, not the backend)",
        "",
        f"The frontend origin(s) {fe} differ from the api/content origin(s) {api}.",
    ]
    if cls in (CROSS_ORIGIN_API, CROSS_ORIGIN_FRAME):
        lines += [
            "Content is served from a DIFFERENT origin than the window holding the "
            "JS adapter/parent, so the browser's same-origin policy blocks "
            "`window.parent` access → the runtime API/handshake is never found → "
            "NOTHING reaches the backend. The backend record/commit path is NOT the "
            "cause.",
            "Fix in the FRONTEND: serve the content SAME-ORIGIN with the app — a "
            "relative URL + a proxy/CDN behavior on the frontend origin — instead of "
            "an absolute URL to the api origin. Do NOT patch the backend.",
        ]
    elif cls == FRAME_DENIED:
        lines += [
            "The content refuses to frame from the app origin. Fix: allow the "
            "frontend origin (X-Frame-Options / frame-ancestors) OR serve it "
            "same-origin — not a backend change.",
        ]
    lines += [
        "",
        "Confirm with the runtime probe before narrowing. Hard Rule 7b still "
        "applies — never drop a genuinely-affected project.",
    ]
    return "\n".join(lines)
