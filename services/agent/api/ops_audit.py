"""api/ops_audit.py — audit trail for every mutating Ops action.

Ops pages call the existing admin endpoints (stage models, providers, pricing,
coupons, heal, incident fixes, flags, …). Each of those routes carries
`Depends(audited("<action>"))` AFTER its auth dependency, so:

  * an audit_log row (actor, action, path, reason) is written BEFORE the
    handler runs; if that write fails the action is refused (503) — never act
    unaudited;
  * requests from the Ops UI (header `X-Ops-Surface: ops`) must carry a reason
    (`X-Ops-Reason`, >= 4 chars) or get 400;
  * if the handler raises, the row is marked failed (status='failed').

Other callers (scripts, the customer panel for tenant-scoped routes) keep
working unchanged; their calls are audited too, with an empty reason.
"""
from __future__ import annotations

from typing import Iterator, Optional
from urllib.parse import unquote

from fastapi import HTTPException, Request

SURFACE_HEADER = "x-ops-surface"
REASON_HEADER = "x-ops-reason"
MIN_REASON = 4


def reason_of(request: Request) -> tuple[str, bool]:
    """(reason, from_ops_ui). Header values are URL-encoded by the UI (non-ASCII safe)."""
    raw = request.headers.get(REASON_HEADER) or ""
    reason = unquote(raw, errors="replace").strip()
    return reason[:300], (request.headers.get(SURFACE_HEADER) or "").lower() == "ops"


def audited(action: str, authenticate: bool = False):
    """FastAPI dependency factory: `dependencies=[Depends(verify_super_admin), Depends(audited("x"))]`."""

    def _dep(request: Request) -> Iterator[Optional[int]]:
        # Late import: api.ops_v2/__init__ imports api.admin, which imports this module.
        from api.ops_v2 import _common as c  # noqa: PLC0415
        if authenticate:  # routes that authorise in-handler: never audit an anonymous call
            from api.admin import verify_admin_token  # noqa: PLC0415
            verify_admin_token(request, request.headers.get("x-admin-token"))
        reason, from_ui = reason_of(request)
        if from_ui and len(reason) < MIN_REASON:
            raise HTTPException(status_code=400, detail="a reason is required (it is written to the audit log)")
        details = {"reason": reason, "method": request.method}
        if request.url.query:
            details["query"] = request.url.query[:200]
        aid = c.audit(c.operator(request), f"ops.{action}", request.url.path[:200], details)
        if not aid:
            raise HTTPException(status_code=503, detail="audit write failed — not acting")
        try:
            yield aid
        except HTTPException as e:
            c.audit_failed(aid, f"HTTP {e.status_code}: {str(e.detail)[:160]}")
            raise
        except Exception as e:  # noqa: BLE001
            c.audit_failed(aid, f"{type(e).__name__}: {str(e)[:160]}")
            raise

    _dep.__name__ = f"audited_{action.replace('.', '_')}"
    return _dep
