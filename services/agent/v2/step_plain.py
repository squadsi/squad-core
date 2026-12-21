"""v2/step_plain.py — a step's chat message says WHAT changes for the owner, not the code.

Owner, 2026-11-24 (spec_6c22aa7fa587461c): the «⚙️ الخطوة N من M» messages carried the engineer's step text
verbatim — «Checkout-pane: …», «بيناديوا beginCheckout()», «(funnelSession + couponCode) والباك (… academyId …
orderTotal)», «(+{{bumpAmount}})», «PaymentIntent». owner_internals only strips paths / evidence tags, so
identifiers inside Arabic prose went through.

Rules (flag default ON, "off" = the previous behaviour):
  1. plain_title(): a leading component label in Latin letters («Checkout-pane: », «Backend: ») is dropped when
     the rest of the title is in Arabic;
  2. plain_body(): a step text that names code (camelCase / PascalCase identifiers, calls «x()», «{{x}}»,
     kebab-case routes, snake_case) is replaced by the step's own plain «done when» sentence (todos.data.done_when /
     acceptance — the same line the owner approved on the plan card); with no such sentence, the code-y brackets
     and identifiers are taken out of the text.
PURE; never raise.
"""
from __future__ import annotations

import re
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.step_plain")

_AR = re.compile("[\u0621-\u064A]")
_QUOTED = re.compile("«[^«»\n]*»")
_CODE = re.compile(
    r"\{\{[^}]*\}\}"                                   # {{bumpAmount}}
    r"|\b[A-Za-z_][A-Za-z0-9_]*\(\)"                  # beginCheckout()
    r"|\b[a-z]+[A-Z][A-Za-z0-9]*\b"                   # academyId, orderTotal
    r"|\b[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)+\b"         # PaymentIntent, FunnelPaymentsController
    r"|\b[a-z]+(?:-[a-z]+)+\b"                        # apply-coupon, checkout-intent
    r"|\b[a-z]+_[a-z0-9_]+\b")                        # snake_case
_LABEL = re.compile(r"^\s*[A-Za-z][A-Za-z0-9 _./-]{1,30}:\s+")
_CODE_PAREN = re.compile(r"\s*\([^()\n]*\)")


def on(tenant_id: str = "") -> bool:
    return True


def code_terms(text: str) -> list:
    """PURE. The code identifiers in text («quoted» words excluded)."""
    return _CODE.findall(_QUOTED.sub(" ", text or ""))


def plain_title(title: str) -> str:
    t = title or ""
    m = _LABEL.match(t)
    if m and _AR.search(t[m.end():]):
        return t[m.end():].strip()
    return t


def _done_when(todo: Optional[dict]) -> str:
    t = todo or {}
    d = t.get("data") or {}
    if isinstance(d, str):
        import json  # noqa: PLC0415
        try:
            d = json.loads(d)
        except ValueError as e:
            _log.debug("step_plain.bad_todo_data", error=str(e)[:80])
            d = {}
    return str((d or {}).get("done_when") or t.get("acceptance") or "").strip()


def plain_body(desc: str, todo: Optional[dict] = None) -> str:
    """PURE. The step text for the owner (see the module doc)."""
    if not desc or not _AR.search(desc) or not code_terms(desc):
        return desc
    dw = _done_when(todo)
    if dw and _AR.search(dw) and not code_terms(dw):
        return dw
    out = _CODE_PAREN.sub(lambda m: "" if code_terms(m.group(0)) else m.group(0), desc)
    out = _CODE.sub("", _QUOTED.sub(lambda m: m.group(0).replace(" ", "\u00a0"), out)).replace("\u00a0", " ")
    return re.sub(r"[ \t]{2,}", " ", out).strip()


def for_owner(title: str, desc: str, todo: Optional[dict] = None, tenant_id: str = "") -> tuple:
    """(title, desc) for the step's chat message. Never raises."""
    try:
        if not on(tenant_id):
            return title, desc
        nt, nd = plain_title(title), plain_body(desc, todo)
        if (nt, nd) != (title, desc):
            _log.info("step_plain.applied", todo=str((todo or {}).get("id") or "")[:14])
        return nt, nd
    except Exception as e:  # noqa: BLE001
        _log.warning("step_plain.failed", error=type(e).__name__)
        return title, desc


__all__ = ["code_terms", "for_owner", "on", "plain_body", "plain_title"]
