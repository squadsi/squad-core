"""v2/contracts/finalize_gate.py — honest end-state when a contract is unmet.

The gap (spec_d70647e5, 2026-08-14): a spec promised 6 cross-project HTTP
contracts (frontend UsersApiService ↔ backend); the finalize audit caught 12
violations (`no_registered_producer` / `no_producer_impl` — the backend built
NONE of the 6 endpoints the frontend calls); the bounded repair reconciled NOTHING
(`reconciled: []`); yet the spec still finalized `state='completed'` because the
contract engine is REPAIR>BLOCK + never-block-the-customer (I1) — so a broken
feature shipped as a success. "مافي التزام بالعقد."

This module is the honest-state gate: when contract violations SURVIVE the bounded
repair, a clean `completed` is downgraded to `partial_success` (an honest terminal
— NOT a hard reject per I1; the RED PR contract-status still holds the merge). The
customer is told EXACTLY which promised endpoints were not built. Mirrors the
REPRODUCE+VERIFY `completed → completed_unverified` override shape.

(shadow → log-only, strict → apply), resolved
per-tenant like the other contract gates. Pure + unit-tested — no DB, no LLM.
"""
from __future__ import annotations

from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.contracts.finalize_gate")

# ONLY these reasons mean "the backend never built the endpoint" — the honest
# "not built" claim. Drift reasons (unverifiable / wrong_endpoint / field_drift)
# are NOT unbuilt: `unverifiable` is a route the extractor can't resolve (the
# engine's own "can't see ≠ violation" rule) and would make "not built" a FALSE
# claim (fable). Keep this matcher to the two reasons the audit actually emits.
# `route_not_served` joins them (2026-09-07 hunt): the zero-contract route pass
# already TELLS the customer "Marked partial", so the state must actually move —
# a UI calling a route no service serves is the same "not built" class.
_UNBUILT_REASONS = ("no_registered_producer", "no_producer_impl", "route_not_served")


def _fmt_endpoint(ep: Any) -> str:
    """'GET /users' from ['GET','/users'] — '' if not a meaningful path."""
    if isinstance(ep, (list, tuple)) and len(ep) == 2:
        m, p = str(ep[0]).strip(), str(ep[1]).strip()
        if p and p not in ("/id", "/"):
            return f"{m} {p}".strip()
    if isinstance(ep, str):
        # The zero-contract route pass records its endpoint as the tag
        # `"GET /api/x"` (it has no contract to split it from) — dropping the
        # string form silently discarded every one of those catches
        # (2026-09-07 hunt).
        parts = ep.strip().split(None, 1)
        if len(parts) == 2 and parts[1].startswith("/") and parts[1] not in ("/id", "/"):
            return f"{parts[0].strip()} {parts[1].strip()}"
    return ""


def unbuilt_items(audit_catches: Optional[list],
                  enforce_result: Optional[dict]) -> list[dict]:
    """Distinct UNMET contracts (the backend never built the producer) — from the
    audit catches AND residual rows, filtered to the unbuilt reasons ONLY (drift /
    unverifiable rows are NOT 'not built'). Each: {contract_id, endpoint}."""
    seen: set[str] = set()
    out: list[dict] = []

    def _add(cid, ep):
        # A zero-contract catch has no contract id (there are no contracts) —
        # its ENDPOINT is the identity. Requiring an id dropped every one of
        # them, so the customer was told "Marked partial" while the spec was
        # recorded `completed` (2026-09-07 hunt).
        endpoint = _fmt_endpoint(ep)
        key = str(cid or "").strip() or endpoint
        if key and key not in seen:
            seen.add(key)
            out.append({"contract_id": str(cid or "").strip(), "endpoint": endpoint})

    for c in (audit_catches or []):
        if isinstance(c, dict) and c.get("reason") in _UNBUILT_REASONS:
            _add(c.get("contract_id"), c.get("endpoint"))
    for r in ((enforce_result or {}).get("residual") or []):
        if isinstance(r, dict) and r.get("reason") in _UNBUILT_REASONS:
            _add(r.get("contract_id"), r.get("endpoint"))
    return sorted(out, key=lambda x: x["contract_id"])


def unbuilt_contracts(audit_catches: Optional[list],
                      enforce_result: Optional[dict]) -> list[str]:
    """The distinct UNMET contract ids (backward-compatible thin wrapper)."""
    return [i["contract_id"] for i in unbuilt_items(audit_catches, enforce_result)]


def contract_downgrade_verdict(*, enforce_result: Optional[dict],
                               audit_catches: Optional[list],
                               current_spec_state: str,
                               tenant_id: str = "") -> dict[str, Any]:
    """PURE: should this spec's clean `completed` be downgraded because a promised
    contract was never met? Returns {downgrade, mode, new_state, unbuilt, reason}.

    Downgrades ONLY:
      • when the honest-state gate is 'strict' (shadow → observe, never change),
      • a currently-CLEAN spec (`completed`) — a `partial_success`/`failed` spec is
        already honest, and `completed_unverified` (reproduce gate) is left as-is,
      • AND ≥1 contract stayed unmet after the bounded repair.
    → `partial_success`. Triggers ONLY on genuinely-UNBUILT producers — NOT on
    `resolved: false` alone (drift/unverifiable residuals must not read as 'not
    built', fable)."""
    items = unbuilt_items(audit_catches, enforce_result)
    unbuilt = [i["contract_id"] for i in items]
    verdict: dict[str, Any] = {
        "downgrade": False, "mode": "strict", "new_state": current_spec_state,
        "unbuilt": unbuilt, "items": items, "reason": "",
    }
    if not unbuilt:
        return verdict
    if current_spec_state != "completed":
        verdict["reason"] = f"not_clean:{current_spec_state}"
        return verdict
    verdict["reason"] = "contract_unmet"
    verdict["downgrade"] = True
    verdict["new_state"] = "partial_success"
    return verdict


def _one_language() -> bool:
    """the bilingual EN+AR note reached Arabic readers as the SAME
    warning twice in two phrasings (the outbound layer translated the English half
    too). English source only; the language layer renders the reader's language."""
    try:
        from v2.contracts import drift_explain as _dx  # noqa: PLC0415
        return _dx.one_post_on()
    except Exception as _swallowed:  # noqa: BLE001
        __import__("observability.logging", fromlist=["get_logger"]).get_logger("v2.contracts.finalize_gate").debug("best_effort_default", error=type(_swallowed).__name__)
        return False


def _label(items: Optional[list], unbuilt: Optional[list]) -> str:
    """Human list: 'search_users (GET /users), delete_user' — endpoint when known,
    else the contract id. Accepts the rich `items` or a bare id list."""
    if items:
        parts = []
        for i in items[:10]:
            cid, ep = i.get("contract_id", ""), i.get("endpoint", "")
            parts.append(f"{cid} ({ep})" if ep else cid)
        return ", ".join(p for p in parts if p)
    return ", ".join((unbuilt or [])[:10]) or "some endpoints"


def honest_customer_message(unbuilt: list[str], *, items: Optional[list] = None) -> str:
    """Honest BILINGUAL note naming the promised endpoints the backend never built
    (matches the sibling downgrade blocks' EN+AR shape)."""
    names = _label(items, unbuilt)
    if _one_language():   # English source, the outbound layer renders it ONCE
        return ("⚠️ Some promised API endpoints were not built on the backend "
                f"({names}) — the UI calls routes that don't exist yet, so the feature is "
                "incomplete. Marked partial; the PRs are held by the contract check.")
    return (
        "⚠️ Some promised API endpoints were not built on the backend "
        f"({names}) — the UI calls routes that don't exist yet, so the feature is "
        "incomplete. Marked partial; the PRs are held by the contract check.\n"
        "⚠️ بعض الـendpoints الموعودة ما انبنت بالباك-إند "
        f"({names}) — فالواجهة بتنادي مسارات لسا مش موجودة، فالميزة غير مكتملة. "
        "علّمناها إنجاز جزئي، والـPRات محجوزة للمراجعة.")


def unserved_route_customer_message(routes: list[str]) -> str:
    """Honest BILINGUAL line for the zero-contract route pass (2026-09-06
    audit, finalize-registry): the UI calls route(s) no project of the tenant
    serves at that path. Before, the check only painted the PR RED — the
    customer read "completed" and found the 404 alone. Same EN+AR shape as
    `honest_customer_message`."""
    names = ", ".join(sorted({str(r).strip() for r in (routes or []) if str(r).strip()})) or "?"
    if _one_language():
        return ("⚠️ The UI calls API route(s) no service currently serves at that path "
                f"({names}) — those calls will 404 until the backend exposes them. "
                "Marked partial; the PRs are held by the contract check.")
    return (
        "⚠️ The UI calls API route(s) no service currently serves at that path "
        f"({names}) — those calls will 404 until the backend exposes them. "
        "Marked partial; the PRs are held by the contract check.\n"
        "⚠️ الواجهة بتنادي مسارات API ما فيه أي خدمة بتخدمها على هذا المسار حالياً "
        f"({names}) — هذي النداءات بترجع 404 لين الباك-إند يوفّرها. "
        "علّمناها إنجاز جزئي، والـPRات محجوزة للمراجعة.")


__all__ = ["unbuilt_items", "unbuilt_contracts",
           "contract_downgrade_verdict", "honest_customer_message",
           "unserved_route_customer_message"]
