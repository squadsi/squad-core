"""Plan gate: a contract party's plan may not drop the contract or call it on the wrong service (F2, 2026-11-09).

plan-gate-contract-ac (default on). S-AKXQ8J: the step 8 planner wrote "GET /v1/funnels/{funnel_id}/structure
is not referenced; it is out of scope" and the step 9 planner wrote "${environment.API}/v1/funnel-ai/guide-step"
(environment.API = Backend V1; the route is served by the AI service). Both plans passed the plan gate because
it only compares the echoed contract_bindings, which were autofilled. The contract is an acceptance criterion
of the todo, so:

  * CONTRACT_OUT_OF_SCOPE  - the plan text mentions the contract route (or id) next to an out-of-scope /
                             not-needed phrase;
  * CONTRACT_WRONG_SERVICE - a CONSUMER plan builds the contract route on a base expression that binds to
                             another service than the producer - the same binder the finalize checker uses.

Each is returned in plan_gate's violation shape; plan_gate.enforce turns them into ONE re-plan directive.
Pure apart from the contract load + a few small config-file reads. Never raises.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.contracts.plan_scope_gate")

_OUT = re.compile(r"out[ -]of[ -]scope|not in scope|outside (?:the |this )?scope|not referenced|is not needed|"
                  r"not required (?:here|for this)|no need to (?:call|use|touch)|(?:will not|won't|does not|"
                  r"doesn't|do not|don't) (?:call|use|need|consume)|not part of this (?:todo|step|task)", re.I)
_WINDOW = 220
_MAX_TEXT = 200_000


def enabled(tenant_id: str = "") -> bool:
    return True


def plan_text(plan_obj: Any) -> str:
    """Every string in the plan (brief, summary, machine_plan) joined - the planner's own words."""
    out: list = []

    def walk(v: Any, depth: int = 0) -> None:
        if depth > 8 or sum(len(x) for x in out) > _MAX_TEXT:
            return
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, dict):
            for k, x in v.items():
                if k != "contract_bindings":
                    walk(x, depth + 1)
        elif isinstance(v, (list, tuple)):
            for x in v:
                walk(x, depth + 1)
    walk(plan_obj)
    return "\n".join(out)[:_MAX_TEXT]


def route_regex(path: str) -> Optional[re.Pattern]:
    """The contract path with any {param} / :param / ${expr} segment accepted."""
    segs = [s for s in str(path or "").strip("/").split("/") if s]
    if not segs:
        return None
    parts = [r"[^/\s'\"\x60)]+" if (s.startswith(("{", ":")) or "$" in s) else re.escape(s) for s in segs]
    return re.compile(r"/" + r"/".join(parts) + r"(?![\w-])", re.I)


_BASE_BEFORE = re.compile(r"(?:\$\{\s*([A-Za-z_$][\w$.]*)\s*\}|([A-Za-z_$][\w$.]*)\s*\+\s*['\"\x60])\s*$")


def _base_before(text: str, start: int) -> str:
    m = _BASE_BEFORE.search(text[max(0, start - 120):start])
    return (m.group(1) or m.group(2) or "") if m else ""


def _party(c: dict, pid: str, tidx, tid: str) -> str:
    from v2.contracts import route_lock as _rl  # noqa: PLC0415
    from v2.contracts.feedforward import _party_matches  # noqa: PLC0415
    if _rl._is_producer(c, pid, tidx, tid):
        return "producer"
    if any(_party_matches(x, pid, tidx, tid) for x in (c.get("consumers") or [])):
        return "consumer"
    return ""


def check(contracts: list, plan_obj: Any, *, project: dict, todo_idx=None, todo_id: str = "",
          catalog: Optional[list] = None, texts: Optional[dict] = None, tenant_id: str = "") -> list:
    """[{contract_id, kind, expected, got}] for this todo's plan. Pure given catalog/texts."""
    out: list = []
    pid = str((project or {}).get("id") or "")
    text = plan_text(plan_obj)
    if not text or not pid:
        return out
    for c in contracts or []:
        try:
            if not isinstance(c, dict):
                continue
            role = _party(c, pid, todo_idx, todo_id)
            ep = c.get("endpoint") or {}
            method, path = str(ep.get("method") or "").upper(), str(ep.get("path") or "")
            rx = route_regex(path)
            if not role or rx is None:
                continue
            cid = str(c.get("id") or "")
            hits = [m.start() for m in rx.finditer(text)]
            hits += [m.start() for m in re.finditer(re.escape(cid), text)] if len(cid) >= 6 else []
            oos = next((text[max(0, h - _WINDOW):h + _WINDOW] for h in hits
                        if _OUT.search(text[max(0, h - _WINDOW):h + _WINDOW])), "")
            if oos:
                out.append({"contract_id": cid, "kind": "CONTRACT_OUT_OF_SCOPE",
                            "expected": (f"this todo is the contract's {role}: plan {method} {path} "
                                         f"({'expose it' if role == 'producer' else 'call it'}; if a sibling step in "
                                         f"the same repo already adds the call, reuse that client method)"),
                            "got": "plan says: " + " ".join(_OUT.search(oos).group(0).split())})
            if role == "consumer":
                ws = _wrong_service(c, text, rx, project, catalog, texts, tenant_id)
                if ws:
                    out.append(ws)
        except Exception as e:  # noqa: BLE001
            _log.warning("plan_scope_gate_contract_failed", error=str(e)[:160])
    return out


def _wrong_service(c: dict, text: str, rx: re.Pattern, project: dict, catalog, texts, tenant_id: str):
    from v2.contracts import target_service as _ts  # noqa: PLC0415
    from v2.contracts.service_bind import bind  # noqa: PLC0415
    cat = catalog if catalog is not None else _ts.tenant_catalog(tenant_id or str(project.get("tenant_id") or ""))
    if texts is None:
        texts = _ts.base_texts(_ts.roots_for_project(str(project.get("id") or "")))
    tgt = _ts.resolve(c, project, cat, texts)
    prod = tgt.get("producer_id")
    for m in rx.finditer(text):
        base = _base_before(text, m.start())
        if not base or base.startswith("this.") or (tgt.get("expr") and base == tgt["expr"]):
            continue
        proj, _why = bind(base.rsplit(".", 1)[-1], cat, texts, project, {prod} if prod else None)
        if proj is not None and prod and proj.get("id") != prod:
            want = tgt.get("expr") or f"the base URL of {tgt.get('producer_name') or 'the producer'}"
            ep = c.get("endpoint") or {}
            return {"contract_id": str(c.get("id") or ""), "kind": "CONTRACT_WRONG_SERVICE",
                    "expected": (f"{str(ep.get('method') or '').upper()} {ep.get('path')} on "
                                 f"{tgt.get('producer_name') or prod} ({want})"),
                    "got": f"{base} = {proj.get('name') or proj.get('id')}"}
    return None


def violations(*, session: dict, spec: Optional[dict], plan_obj: dict, project_id: str, todo_idx=None,
               todo_id: str = "", tenant_id: str = "", project: Optional[dict] = None) -> list:
    """The plan_gate hook: contract acceptance-criterion violations of this plan. [] when off / on error."""
    try:
        if not enabled(tenant_id):
            return []
        from v2.contracts import route_lock as _rl  # noqa: PLC0415
        from v2.contracts.schema import binding_contracts as _bc  # noqa: PLC0415
        contracts, _loc = _rl.load_contracts_durable(session, spec)
        contracts = _bc(contracts)
        if not contracts:
            return []
        proj = dict(project or {}) if isinstance(project, dict) else {}
        proj.setdefault("id", project_id)
        proj.setdefault("tenant_id", tenant_id)
        got = check(contracts, plan_obj, project=proj, todo_idx=todo_idx, todo_id=todo_id, tenant_id=tenant_id)
        if got:
            _log.info("plan_contract_ac_reject", project_id=str(project_id)[:20], todo_idx=todo_idx,
                      kinds=[v["kind"] for v in got], contract_ids=[v["contract_id"] for v in got][:6])
        return got
    except Exception as e:  # noqa: BLE001
        _log.warning("plan_scope_gate_failed", error=str(e)[:160])
        return []


__all__ = ["check", "enabled", "plan_text", "route_regex", "violations"]
