"""Registry-lookup helpers kept OUT of `contract_registry` (a frozen module at
its size ceiling).

Two rules live here, both from the 2026-09-07 hunt:

  * an outage is not evidence — a failed read must never read as "no spec has
    ever produced this endpoint", which turns a DB blip into a blocking GHOST
    catch and tells the customer their endpoints were not built;
  * the lookup must not be STRICTER than the rule that let the row in — every
    other layer compares paths with `resolve.paths_agree`, so a route recorded
    without its controller prefix is the same endpoint.
"""
from __future__ import annotations

import threading
from contextlib import contextmanager

_state = threading.local()


def _log():
    from observability.logging import get_logger  # noqa: PLC0415
    return get_logger("squadcode.contract_registry")


def mark_lookup_failed(err: Exception) -> None:
    """Record that the read this thread is inside of failed."""
    box = getattr(_state, "box", None)
    if isinstance(box, dict):
        box["ok"] = False
        box["error"] = str(err)


@contextmanager
def lookup_health():
    """`with lookup_health() as h:` — after the block, `h["ok"]` is False when a
    lookup inside it failed. Re-entrant safe: the previous box is restored."""
    prev = getattr(_state, "box", None)
    box: dict = {"ok": True, "error": ""}
    _state.box = box
    try:
        yield box
    finally:
        _state.box = prev


def find_producers_for_endpoint(
    tenant_id: str, method: str, path: str, exclude_spec_id: str = "",
    workspace_id: str = "",
) -> list[dict]:
    """Registered contracts (from ANY spec of this tenant) that PRODUCE the
    endpoint (method, path). Empty = no spec has ever produced it → a consumer
    of it may be calling a ghost. Path is matched on the canonical cmp-key, so
    `/x/{id}` and `/x/{formId}` unify. Best-effort; never raises.

    Scoping (2026-09-06 audit, finalize-registry): the lookup REFUSES an empty
    tenant — a tenant-less query would match every tenant's rows (the table is
    cross-tenant) and could ground one customer's ghost on another customer's
    producer. `workspace_id`, when given, narrows to that workspace's rows
    (`'' = match any workspace of the tenant`, for callers that have none)."""
    m = (method or "").strip().upper()
    from v2.contracts.resolve import _cmp_key  # noqa: PLC0415
    p = _cmp_key(path or "")
    if not m or not p:
        return []
    if not (tenant_id or "").strip():
        _log().warning(
            "registry lookup refused: empty tenant_id for %s %s "
            "(a tenant-less lookup would cross the tenant boundary)", m, p)
        return []
    ws = (workspace_id or "").strip()
    try:
        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute(
                """
                SELECT contract_id, spec_id, producer_project_id,
                       response_fields, schema_hash
                FROM contract_registry
                WHERE tenant_id = %s AND method = %s AND path = %s
                  AND producer_project_id <> ''
                  AND (%s = '' OR spec_id <> %s)
                  AND (%s = '' OR workspace_id = %s)
                ORDER BY updated_at DESC
                """,
                (tenant_id.strip(), m, p, exclude_spec_id or "", exclude_spec_id or "",
                 ws, ws),
            )
            rows = [dict(row) for row in (cur.fetchall() or [])]
            if rows:
                return rows
            # EXACT cmp-key found nothing, but every other layer agrees under
            # `paths_agree` (a route recorded without its controller prefix is
            # the same endpoint). Asking "has anyone produced this?" with a
            # STRICTER rule than the one that let the row in produced a false
            # ghost (2026-09-07 hunt). Second pass, same verb, shared rule.
            return agreeing_producer_rows(cur, tenant_id.strip(), m, p, ws,
                                          exclude_spec_id or "")
    except Exception as _e:
        _log().debug("registry lookup failed for %s %s: %s", m, p, _e)
        mark_lookup_failed(_e)
        return []

def agreeing_producer_rows(cur, tenant: str, method: str, path: str,
                           ws: str, exclude_spec_id: str) -> list[dict]:
    """Registered rows for `method` whose stored path AGREES with `path` under
    the shared rule. Bounded to this tenant's rows for this one verb."""
    from v2.contracts.resolve import paths_agree  # noqa: PLC0415
    cur.execute(
        """
        SELECT contract_id, spec_id, producer_project_id,
               response_fields, schema_hash, path
        FROM contract_registry
        WHERE tenant_id = %s AND method = %s
          AND producer_project_id <> ''
          AND (%s = '' OR spec_id <> %s)
          AND (%s = '' OR workspace_id = %s)
        ORDER BY updated_at DESC
        LIMIT 200
        """,
        (tenant, method, exclude_spec_id, exclude_spec_id, ws, ws),
    )
    out: list[dict] = []
    for row in (cur.fetchall() or []):
        d = dict(row)
        if paths_agree(str(d.get("path") or ""), path):
            d.pop("path", None)
            out.append(d)
    return out




def lookup_catch(contract_id: str, method: str, path: str, consumer_party: str,
                 consumer_fields, producers, health: dict):
    """The audit catch for ONE consumer endpoint lookup, or None when a real
    producer was found.

    An outage is `producer_unverifiable` (blocking, but it never tells the
    customer their endpoints were not built); a clean read with no rows is the
    `no_registered_producer` ghost."""
    if not (health or {}).get("ok", True):
        return {"contract_id": contract_id, "reason": "producer_unverifiable",
                "endpoint": (method, path), "consumer_party": consumer_party,
                "detail": f"contract registry unavailable: {str((health or {}).get('error', ''))[:120]}"}
    if not producers:
        return {"contract_id": contract_id, "reason": "no_registered_producer",
                "endpoint": (method, path), "consumer_party": consumer_party,
                "consumer_fields": consumer_fields}
    return None


__all__ = ["agreeing_producer_rows", "find_producers_for_endpoint",
           "lookup_catch", "lookup_health", "mark_lookup_failed"]
