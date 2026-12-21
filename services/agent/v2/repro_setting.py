"""v2/repro_setting.py — the workspace owner turns «🔬 إعادة إنتاج المشكلة» (runtime repro,
v2/runtime_diag) on / off himself (2026-11-03, owner 11:16; Example had it switched off by
ops at 0e55a079).

  * portal Settings page: a toggle (GET/PUT /api/settings/tenant key 'runtime_repro' —
    security/tenant_settings.py); the page shows the current state;
  * chat: «وقّف إعادة إنتاج المشكلة» / «شغّل إعادة إنتاج المشكلة» / "turn off problem
    reproduction" / "turn on problem reproduction" (+ «شو وضع إعادة إنتاج المشكلة» = state) →
    a confirm card «✅ نعم / ✖️ لا» with the current state (initiatives/owner_ask.py).
Owner-only: the workspace owner / admin (security/admin_roles — tenants.owner_id/owner_email or
an admin role in the tenant). Writes ONLY the existing per-tenant 'runtime_diag' feature flag
 + audit_log 'tenant.runtime_repro_set'
with the real user. prior_attempts (memory) is never read or written here — it stays on and is
not an owner switch. (env, default on). Never raises.
"""
from __future__ import annotations

import re
from typing import Optional

from observability.logging import get_logger

log = get_logger(__name__)

TENANT_FLAG = "runtime_diag"
AUDIT_ACTION = "tenant.runtime_repro_set"

_SUBJ_AR = r"(?:إ|ا)عاد(?:ة|ه)\s+(?:إ|ا)نتاج(?:\s+(?:ال)?مشكل(?:ة|ه))?"
_SUBJ_EN = r"(?:problem|bug|issue|runtime)\s+(?:repro(?:duction)?|reproducing)|runtime[ _-]?diag|repro mode"
_OFF_AR = re.compile(r"(?:وقّ?ف|وقف|طفّ?ي|طفي|سكّ?ر|الغ[يِ]?|ألغ[يِ]?|بطّ?ل|عطّ?ل)\S*\s+" + _SUBJ_AR)
_ON_AR = re.compile(r"(?:شغّ?ل|شغل|فعّ?ل|فعل|رجّ?ع|ارجع)\S*\s+" + _SUBJ_AR)
_ASK_AR = re.compile(r"(?:شو|كيف)\s+(?:وضع|حالة|حال)\s+" + _SUBJ_AR)
_OFF_EN = re.compile(r"\b(?:turn\s+off|switch\s+off|disable|stop)\s+(?:the\s+)?(?:" + _SUBJ_EN + r")\b",
                     re.I)
_ON_EN = re.compile(r"\b(?:turn\s+on|switch\s+on|enable|start)\s+(?:the\s+)?(?:" + _SUBJ_EN + r")\b",
                    re.I)
_ASK_EN = re.compile(r"\b(?:is|what'?s|status of)\s+(?:the\s+)?(?:" + _SUBJ_EN + r")\b", re.I)


def enabled() -> bool:
    return True


def parse(text: str) -> Optional[dict]:
    """PURE. {'op': 'repro', 'on': True|False|None (None = just show the state)} | None."""
    s = (text or "").strip()
    if not s or len(s) > 200 or s.startswith("/"):
        return None
    if _OFF_AR.search(s) or _OFF_EN.search(s):
        return {"op": "repro", "on": False}
    if _ON_AR.search(s) or _ON_EN.search(s):
        return {"op": "repro", "on": True}
    if _ASK_AR.search(s) or _ASK_EN.search(s):
        return {"op": "repro", "on": None}
    return None


def state(tenant_id: str) -> dict:
    """{on, mode, tenant, env_off}: on = the customer sees the 🔬 repro (engine mode 'on')."""
    from v2.runtime_diag import engine  # noqa: PLC0415
    mode = engine.mode(tenant_id)
    return {"on": mode == "on", "mode": mode, "tenant": engine.tenant_flag(tenant_id),
            "env_off": False}


def is_owner(tenant_id: str, user: Optional[dict]) -> bool:
    """The workspace owner / admin (fails closed)."""
    try:
        from security import admin_roles  # noqa: PLC0415
        u = user or {}
        role = admin_roles._lookup_tenant_role(str(u.get("id") or ""), tenant_id,
                                               str(u.get("email") or "").strip().lower())
        return role in admin_roles.ADMIN_ROLES or role == "owner"
    except Exception as e:  # noqa: BLE001
        log.warning("repro_setting_owner_check_failed", error=str(e)[:160])
        return False


def set_on(tenant_id: str, on: bool, *, actor: str, actor_name: str = "",
           channel: str = "chat") -> dict:
    """Write the tenant's runtime_diag flag ('on' | 'off') + audit. {ok, before, after}."""
    try:
        before = state(tenant_id)
        from flags import service as _flags  # noqa: PLC0415
        _flags.set_flag(TENANT_FLAG, value="on" if on else "off", scope="tenant",
                        scope_id=tenant_id)
        after = state(tenant_id)
        from security import audit  # noqa: PLC0415
        audit.record(AUDIT_ACTION, tenant_id=tenant_id, actor=actor or "unknown",
                     actor_name=actor_name or actor, target=tenant_id, channel=channel,
                     details={"to": "on" if on else "off", "before": before.get("mode"),
                              "after": after.get("mode")})
        log.warning("tenant_runtime_repro_set", tenant_id=tenant_id, on=bool(on),
                    mode=after.get("mode"), channel=channel)
        return {"ok": True, "before": before, "after": after}
    except Exception as e:  # noqa: BLE001
        log.warning("repro_setting_set_failed", tenant_id=tenant_id, error=str(e)[:200])
        return {"ok": False, "why": "error"}


def state_line(st: dict, lang: str) -> str:
    """PURE. One line: the current state."""
    ar = (lang or "en").startswith("ar")
    if st.get("env_off"):
        return ("🔬 إعادة إنتاج المشكلة: موقّفة لكل المنصّة." if ar else
                "🔬 Problem reproduction: off platform-wide.")
    if st.get("on"):
        return "🔬 إعادة إنتاج المشكلة: شغّالة." if ar else "🔬 Problem reproduction: on."
    return "🔬 إعادة إنتاج المشكلة: موقّفة." if ar else "🔬 Problem reproduction: off."


__all__ = ["enabled", "is_owner", "parse", "set_on", "state", "state_line"]
