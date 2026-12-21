"""Protected planner context.

unified.run_unified_analysis head-clips the planner's '## Project Context' at SQ_PLAN_CONTEXT_CHARS (16 000).
The project docs come first and are often 17-23k on their own, so everything behind them was cut. On
S-AKXQ8J (Acme funnel builder) planner_context_clip showed, for ALL 5 contract-party milestones, the
original request and the three contract blocks (CONTRACTS YOU MUST SATISFY / COMPILED CONTRACT / CONTRACT
BINDINGS) lost; the plans then contradicted the contracts ("out of scope", environment.API for an AI route).
The follow-up passes inside _plan_milestone (gate-2 contract drift re-plan, plan repair, self-heal, read-first
recovery) APPEND their directive to that same context, so it was cut too.

This module keeps the request and the binding material OUTSIDE the clip:

  * take_contract_parts(parts)  removes the three contract blocks from the planner's memory parts
 and returns them;
  * compose(...)                wraps the planner context as
                                    OPEN <protected section> CLOSE <clippable context> END
                                The protected section = the prior-attempt failure reason / contract-redo
                                directive, the original user request (moved out of the clippable part, not
                                duplicated), the contract blocks + one TARGET SERVICE line per consumer
                                contract (service + base-URL key, v2/contracts/target_service.py);
  * project_context(ctx, cap)   used by unified.py: the clippable part is clipped exactly as before (docs
                                first, memory after), then the protected section, then any directive a
                                follow-up pass appended after END - all three outside the clip (the
                                protected part has its own cap, plan-protected-chars, default 14 000).
                                A context without the markers renders byte-identically to before.
  * split(ctx)                  for planner_clip_telemetry (protected chars are reported, clip measured on
                                the clippable part only).

Off (plan-protected-context off) = the legacy composition (prior failure folded by contract_redo, request
and contracts inside the clipped context). Never raises.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.planner_protected")
OPEN = "\n<<<SQ_PROTECTED_CONTEXT>>>\n"
CLOSE = "\n<<<SQ_PROTECTED_CONTEXT_END>>>\n"
END = "\n<<<SQ_CLIPPED_CONTEXT_END>>>\n"
REQUEST_HDR = "## Original user request\n"
CONTRACT_HDRS = ("## CONTRACTS YOU MUST SATISFY", "## COMPILED CONTRACT", "## CONTRACT BINDINGS")
_REQ_CAP = 4000
_TAIL_CAP = 8000
_JSON_RE = re.compile(r"\x60\x60\x60json\n(.*?)\n\x60\x60\x60", re.S)


def _on(flag: str, tenant_id: str = "") -> bool:
    raw = ""
    try:
        from flags import service as _flags  # noqa: PLC0415
        raw = str(_flags.get(flag, tenant_id=tenant_id or None, default="") or "")
    except Exception as e:  # noqa: BLE001 - flag store down -> env
        _log.debug("planner_protected_flag_failed", flag=flag, error=str(e)[:120])
    v = (raw or os.getenv(flag, "on") or "on").strip().strip('"').lower()
    return v not in ("off", "0", "false", "no", "shadow")


def protected_cap() -> int:
    try:
        return 14000
    except (TypeError, ValueError) as e:
        _log.debug("planner_protected_cap_unparsable", error=str(e)[:80])
        return 14000


def is_contract_part(part: Any) -> bool:
    return isinstance(part, str) and part.lstrip().startswith(CONTRACT_HDRS)


def take_contract_parts(parts: list, tenant_id: str = "") -> list:
    """Remove the contract blocks from the planner's memory parts (in place) and return them. [] when off."""
    try:
        if not isinstance(parts, list):
            return []
        taken = [p for p in parts if is_contract_part(p)]
        if taken:
            parts[:] = [p for p in parts if not is_contract_part(p)]
        return taken
    except Exception as e:  # noqa: BLE001
        _log.warning("planner_protected_take_failed", error=str(e)[:160])
        return []


def contracts_of(parts: list) -> list:
    """The contract dicts embedded in the CONTRACTS block's json fence."""
    for p in parts or []:
        if isinstance(p, str) and p.lstrip().startswith(CONTRACT_HDRS[0]):
            m = _JSON_RE.search(p)
            if m:
                try:
                    got = json.loads(m.group(1))
                    return [c for c in got if isinstance(c, dict)] if isinstance(got, list) else []
                except ValueError as e:
                    _log.debug("planner_protected_contract_json_failed", error=str(e)[:80])
    return []


def target_block(contracts: list, project: Optional[dict], *, tenant_id: str = "", spec_id: str = "",
                 catalog: Optional[list] = None, texts: Optional[dict] = None) -> str:
    """'## CONTRACT TARGET SERVICES' - one line per contract this project CONSUMES. '' when none."""
    try:
        from v2.contracts import target_service as _ts  # noqa: PLC0415
        pid = str((project or {}).get("id") or "")
        cat = catalog if catalog is not None else _ts.tenant_catalog(tenant_id)
        if texts is None:
            texts = _ts.base_texts(_ts.roots_for_project(pid, spec_id)) if pid else {}
        lines = []
        for c in contracts or []:
            prod = str(((c.get("producer") or {}) if isinstance(c, dict) else {}).get("project_id") or "")
            if not pid or not prod or prod == pid:
                continue
            ln = _ts.target_line(c, "consumer", _ts.resolve(c, project, cat, texts))
            if ln:
                lines.append(f"- contract {c.get('id') or '?'}: {ln}")
        if not lines:
            return ""
        return ("## CONTRACT TARGET SERVICES (binding - which service each contract call goes to)\n"
                + "\n".join(lines)
                + "\nYour plan and executor_brief MUST call each contract endpoint on the service and base-URL "
                  "key named above, and MUST NOT call it \"out of scope\": this todo is a contract party. If a "
                  "sibling step in the same repo already adds the call, reuse that client method.")
    except Exception as e:  # noqa: BLE001
        _log.warning("planner_protected_target_failed", error=str(e)[:160])
        return ""


def _prior_section(prior_fail: Any) -> str:
    from v2.orchestration import contract_redo as _credo  # noqa: PLC0415
    from v2.orchestration import zero_change_replan as _zcr  # noqa: PLC0415
    redo = _credo.planner_redo_section(prior_fail)
    if redo:
        return redo.strip()
    zc = _zcr.planner_section(prior_fail)
    if zc:
        return zc.strip()
    return _credo.GENERIC_PLAN_FAILURE_BLOCK.format(reason=str(prior_fail or "")[:600]).strip()


def compose(planner_context: str, *, user_message: str = "", contract_parts: Optional[list] = None,
            prior_fail: Any = None, project: Optional[dict] = None, session: Optional[dict] = None,
            catalog: Optional[list] = None, texts: Optional[dict] = None) -> str:
    """The planner context with its protected section (see module doc). Legacy fold when off. Never raises."""
    ctx = str(planner_context or "")
    tenant = str((session or {}).get("tenant_id") or "") if isinstance(session, dict) else ""
    try:
        sections: list[str] = []
        if prior_fail:
            sections.append(_prior_section(prior_fail))
        req = str(user_message or "").strip()
        if req:
            block = REQUEST_HDR + req
            ctx = ctx.replace(block, "", 1) if block in ctx else ctx
            sections.append(REQUEST_HDR + (req[:_REQ_CAP] + (" [...]" if len(req) > _REQ_CAP else "")))
        parts = [str(p).strip() for p in (contract_parts or []) if str(p or "").strip()]
        if parts:
            sd = (session or {}).get("data") if isinstance(session, dict) else None
            sid = str((sd or {}).get("spec_id") or "") if isinstance(sd, dict) else ""
            tb = target_block(contracts_of(parts), project, tenant_id=tenant, spec_id=sid,
                              catalog=catalog, texts=texts)
            sections += parts + ([tb] if tb else [])
        # Fix C: the request's business acceptance rules (code + domain practice + request),
        # written by acompose before this first plan; must rules bind the plan (BR-n ids, plan_gate checks).
        from v2.business_rules import io as _bri  # noqa: PLC0415
        br = _bri.for_planner(session, req, project)
        sections += [br] if br else []
        # Fix #5a: the feature's domain map from CODE, never clipped; last, so the
        # protected cap trims it before the request / contracts. It overrides REASONING.md where they disagree.
        # sq-external: the services outside the workspace the code talks to (Orbit ...),
        # what they are, base-URL setting, auth, API paths - before the domain map so the cap trims the map first.
        from v2.external_services import registry as _xreg  # noqa: PLC0415
        xs = _xreg.for_planner(session, req, project)
        sections += [xs] if xs else []
        from v2.orchestration import feature_domain_io as _fdi  # noqa: PLC0415
        dm = _fdi.for_planner(session, req, project)
        sections += [dm] if dm else []
        if not sections:
            return ctx
        return OPEN + "\n\n".join(sections) + CLOSE + ctx + END
    except Exception as e:  # noqa: BLE001
        _log.warning("planner_protected_compose_failed", error=str(e)[:160])
        return str(planner_context or "")


async def rules_ready(planner_context: str, session: Any = None, user_message: str = "",
                      project: Optional[dict] = None) -> str:
    """Fix C: make sure the spec's business acceptance rules exist before compose() reads them (generated once per
    spec in a thread, off the event loop; never asks at planning time). Returns the context unchanged; never raises."""
    try:
        from v2.business_rules import io as _bri  # noqa: PLC0415
        await _bri.aensure(session, str(user_message or ""), project)
    except Exception as e:  # noqa: BLE001
        _log.warning("planner_protected_rules_failed", error=str(e)[:160])
    return planner_context


async def acompose(planner_context: str, **kw: Any) -> str:
    """rules_ready() + compose()."""
    ctx = await rules_ready(planner_context, kw.get("session"), str(kw.get("user_message") or ""), kw.get("project"))
    return compose(ctx, **kw)


def split(context: Any) -> tuple:
    """(protected, clippable, tail) of a composed context; ('', context, '') when not composed."""
    ctx = context if isinstance(context, str) else str(context or "")
    if not ctx.startswith(OPEN) or CLOSE not in ctx:
        return "", ctx, ""
    prot, rest = ctx[len(OPEN):].split(CLOSE, 1)
    clip, _sep, tail = rest.partition(END)
    return prot, clip, tail


def project_context(context: Any, cap: int) -> str:
    """What unified.run_unified_analysis appends: identical to the legacy clip without markers."""
    ctx = context if isinstance(context, str) else str(context or "")
    try:
        prot, clip, tail = split(ctx)
        if not prot:
            return f"\n## Project Context\n\n{ctx[:cap]}\n" if ctx else ""
        pcap = protected_cap()
        out = f"\n## Project Context\n\n{clip[:cap]}\n" if clip.strip() else ""
        out += ("\n## Protected context (never clipped - binding; obey it over anything above)\n\n"
                + prot[:pcap] + ("\n[protected context truncated]" if len(prot) > pcap else "") + "\n")
        if tail.strip():
            out += "\n## Directive for THIS planning pass (binding)\n" + tail.strip()[:_TAIL_CAP] + "\n"
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("planner_protected_render_failed", error=str(e)[:160])
        return f"\n## Project Context\n\n{ctx[:cap]}\n" if ctx else ""


def measure(context: Any) -> dict:
    """Telemetry fields for planner_clip_telemetry: protected chars / blocks / what is in it."""
    prot, _clip, tail = split(context)
    if not prot:
        return {"protected_chars": 0}
    tags = [ln[3:43].strip() for ln in prot.splitlines() if ln.startswith("## ")][:12]
    return {"protected_chars": len(prot), "protected_kept_chars": min(len(prot), protected_cap()),
            "protected_blocks": len(tags), "protected_tags": tags,
            "protected_request": REQUEST_HDR.strip() in prot,
            "protected_contracts": sum(1 for h in CONTRACT_HDRS if h in prot),
            "protected_targets": "## CONTRACT TARGET SERVICES" in prot, "pass_tail_chars": len(tail)}


__all__ = ["CLOSE", "END", "OPEN", "acompose", "compose", "rules_ready", "contracts_of", "measure",
           "project_context", "split", "take_contract_parts", "target_block"]
