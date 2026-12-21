"""THE contract checker - one decision, one reason taxonomy (contract-engine P2).

Before P2 four verifiers each decided on their own (per-todo commit gate,
finalize diff-vs-diff `verify_spec_finalize`, STEP-C treaty
`verify_endpoints_against_treaty`, cross-spec consumer audit) with their own
reason names (audit 2026-10-21 section 1). They still EXTRACT evidence, but
every row they emit is now judged here:

  * REASON_OF_CHECK  - every finalize-gate check name -> the ONE taxonomy in
                       `verdict.py` (DRIFT_REASONS -> RED, UNKNOWN_REASONS -> neutral);
  * decide()         - the single spec-level verdict over enforce residual +
                       audit catches + finalize-gate catches. contract_status.
                       contract_verdict / contracts_ok / receipt_ok are thin
                       wrappers over it;
  * shape_findings() - the P2 checks that need BOTH code sides resolved:
                       envelope_mismatch, request_body_mismatch, wrong_service,
                       and the three-way stale_contract (code agrees with
                       code, the contract is the stale party);
  * full-file fallback (FULLFILE) and the explicit relock event (THREEWAY)
    that replaces the silent finalize self-heal.

Pure, never raises: a crash in a P2 check is logged and yields no finding
(UNKNOWN), never a RED.
"""
from __future__ import annotations

import time

from observability.logging import get_logger

from . import shape_model as sm
from . import verdict as v3

_log = get_logger("squadcode.contracts.checker")

# Finalize-gate check name -> taxonomy reason (one table; verifier_failures_as_catches reads it).
REASON_OF_CHECK = {
    "producer_party_resolved": "no_producer_impl",
    "producer_no_diff": "no_producer_impl",
    "producer_no_route": "no_producer_impl",
    "producer_routes_unavailable": "producer_unverifiable",
    "endpoint_url_consistent": "finalize_divergence",
    "endpoint_method_consistent": "finalize_divergence",
    "consumer_double_prefix": "finalize_divergence",
    "envelope_mismatch": "envelope_mismatch",
    "request_body_mismatch": "request_body_mismatch",
    "wrong_service": "wrong_service",
    "stale_contract": "stale_contract",
}
P2_CHECKS = ("envelope_mismatch", "request_body_mismatch", "wrong_service", "stale_contract")


def reason_of_check(check: str) -> str:
    return REASON_OF_CHECK.get(str(check or ""), "")


def decide(er: dict | None, audit_catches: list | None, finalize_diverged: bool) -> str:
    """'violated' only on a reason in DRIFT_REASONS; any other negative signal
    (can't-see, checker error, unknown reason) is 'unverified'; else 'holds'.
    A finalize-gate divergence counts as proof unless EVERY finalize-gate catch
    it produced is a can't-see reason."""
    er = er if isinstance(er, dict) else {}
    catches = [c for c in (audit_catches or []) if isinstance(c, dict)]
    residual = [r for r in (er.get("residual") or []) if isinstance(r, dict)]
    reasons = {c.get("reason") for c in catches} | {r.get("reason") for r in residual}
    proven = {r for r in reasons if r in v3.DRIFT_REASONS}
    if finalize_diverged:
        fg = [c for c in catches if c.get("source") == "finalize_gate"]
        if not fg or any(c.get("reason") in v3.DRIFT_REASONS for c in fg):
            proven.add("finalize_divergence")
    if proven:
        return "violated"
    if residual or er.get("resolved") is False or any(r for r in reasons):
        return "unverified"
    return "holds"


_STALE_COMPANIONS = {"no_producer_impl", "finalize_divergence", "wrong_endpoint"}


def normalize(catches: list, enforce_result: dict | None = None) -> list:
    """Drop the side-effect rows of a stale contract (the declared route is
    'not built' / 'diverges' BECAUSE both code sides moved together): the one
    true reason is stale_contract, and it must not read as a code defect."""
    rows = [c for c in (catches or []) if isinstance(c, dict)]
    if not v3.threeway_on():
        return list(catches or [])
    res = [r for r in ((enforce_result or {}).get("residual") or []) if isinstance(r, dict)]
    stale = {r.get("contract_id") for r in rows + res if r.get("reason") == "stale_contract"}
    if not stale:
        return list(catches or [])
    return [c for c in rows if not (c.get("contract_id") in stale
                                    and c.get("reason") in _STALE_COMPANIONS)]


# -- helpers --------------------------------------------------------------------------

def _agree(m1, p1, m2, p2) -> bool:
    from .resolve import routes_agree  # noqa: PLC0415
    return bool(routes_agree(str(m1 or "").upper(), str(p1 or ""), str(m2 or "").upper(), str(p2 or "")))


def _ext(f) -> str:
    p = str(getattr(f, "file_path", "") or "").lower()
    return p.rsplit(".", 1)[-1] if "." in p else ""


def _producer_shapes(facts, texts):
    from . import shape_cs_ts, shape_py  # noqa: PLC0415
    mods = None
    for f in facts:
        e = _ext(f)
        if e == "py":
            mods = mods if mods is not None else shape_py.parse_all(texts)
            resp, req = shape_py.producer_response(mods, f), shape_py.producer_request(mods, f)
        elif e == "cs":
            resp, req = shape_cs_ts.cs_producer(texts, f)
        elif e in ("ts", "tsx", "js", "jsx", "mjs", "cjs"):
            resp, req = shape_cs_ts.js_producer(texts, f)
        else:
            continue
        if resp is not None or req is not None:
            return resp, req
    return None, None


def _consumer_views(facts, texts):
    """[(fact, expected_response, payload, base_label)] per consumer call."""
    from . import shape_cs_ts, shape_py  # noqa: PLC0415
    out, mods = [], None
    for f in facts:
        e = _ext(f)
        if e == "py":
            mods = mods if mods is not None else shape_py.parse_all(texts)
            out.append((f, shape_py.consumer_expectation(mods, f), shape_py.consumer_payload(mods, f),
                        shape_py.consumer_base(mods, f)))
        elif e in ("ts", "tsx", "js", "jsx", "mjs", "cjs"):
            out.append((f, *shape_cs_ts.ts_consumer(texts, f)))
    return out


def _finding(contract, check: str, detail: str, **evidence) -> dict:
    ep = f"{contract.endpoint.method.upper()} {contract.endpoint.path}"
    return {"contract_id": contract.id, "role": "cross_todo", "check": check, "passed": False,
            "detail": f"{check} {ep}: {detail}"[:400], "evidence": evidence}


def make_project_routes(todo_diffs: dict, todo_projects: dict, lookup):
    """project -> [(method, path)] it serves (this spec's diffs + atlas), or
    None when nothing is known (empty atlas proves nothing)."""
    def _routes(project: dict):
        from .registry import producer_facts_for_diff  # noqa: PLC0415
        pid = (project or {}).get("id")
        out: list = []
        for key, proj in (todo_projects or {}).items():
            if isinstance(proj, dict) and proj.get("id") == pid and (todo_diffs or {}).get(key):
                out += [(f.method, f.url) for f in producer_facts_for_diff(todo_diffs[key], proj)]
        if lookup is not None:
            try:
                got = lookup(project)
                if getattr(got, "partial", False):
                    return None               # truncated atlas: absence unprovable (atlas_trust)
                for r in (got or []):
                    if isinstance(r, dict):
                        out.append((r.get("method") or "", r.get("path") or ""))
                    elif isinstance(r, (list, tuple)) and len(r) > 1:
                        out.append((r[0] or "", r[1] or ""))
            except Exception as e:  # noqa: BLE001
                _log.warning("checker_project_routes_lookup_failed", error=str(e)[:160])
        return out or None
    return _routes


def _service_finding(contract, f, label, texts, prod_project, cons_project, catalog,
                     project_routes, prod_match, preferred=None):
    from .service_bind import bind  # noqa: PLC0415
    proj, why = bind(label, catalog, texts, cons_project, preferred)
    if proj is None:
        return None
    pid = proj.get("id")
    if pid in ((prod_project or {}).get("id"), (cons_project or {}).get("id")):
        return None
    served = project_routes(proj) if project_routes is not None else None
    if not served:
        return None                       # the bound service's routes are unknown -> can't prove
    m, u = (f.method or "").upper(), f.url or ""
    if any(_agree(m, u, sm_, sp_) for sm_, sp_ in served):
        return None
    pf = prod_match[0]
    return _finding(contract, "wrong_service",
                    f"client calls {m} {u} on base '{label}' ({why}) = {proj.get('name') or pid}, "
                    f"which does not serve it; it is served by {(prod_project or {}).get('name') or 'the producer'} "
                    f"({pf.file_path}:{pf.line_no}) - call at {f.file_path}:{f.line_no}",
                    bound_project=pid, base=label)


def shape_findings(contract, *, prod_facts, cons_facts, prod_diff, cons_diff, prod_full=None,
                   cons_full=None, prod_project=None, cons_project=None, catalog=None,
                   project_routes=None, route=None, spec_projects=None) -> list:
    """P2 proofs for ONE contract x ONE consumer. Each needs both code sides
    resolved; anything unresolved is silently UNKNOWN (no row)."""
    out: list = []
    try:
        m, p = route or (contract.endpoint.method.upper(), contract.endpoint.path)
        pm = [f for f in (prod_facts or []) if _agree(m, p, f.method, f.url)]
        cm = [f for f in (cons_facts or []) if _agree(m, p, f.method, f.url)
              or _agree(f.method, f.url, m, p)]
        if not cm:
            return out
        ct = sm.file_texts(cons_diff, cons_full)
        views = _consumer_views(cm, ct)
        if pm:
            pt = sm.file_texts(prod_diff, prod_full)
            presp, preq = _producer_shapes(pm, pt)
            cexp = next((x[1] for x in views if x[1] is not None), None)
            cpay = next((x[2] for x in views if x[2] is not None), None)
            three = v3.threeway_on()
            if v3.envelope_on():
                msg = sm.envelope_mismatch(presp, cexp)
                stale = "" if msg or not three else sm.contract_envelope_stale(
                    sm.contract_response(_shape_dict(contract, "response_body")), presp, cexp)
                if msg:
                    out.append(_finding(contract, "envelope_mismatch", msg))
                elif stale:
                    out.append(_finding(contract, "stale_contract", "response " + stale, part="response"))
            if v3.req_body_on() and m in ("POST", "PUT", "PATCH"):
                msg = sm.request_mismatch(preq, cpay)
                stale = "" if msg or not three else sm.request_contract_stale(
                    sm.contract_request(_shape_dict(contract, "request_body")), preq, cpay)
                if msg:
                    out.append(_finding(contract, "request_body_mismatch", msg))
                elif stale:
                    out.append(_finding(contract, "stale_contract", "request " + stale, part="request"))
            if v3.service_bind_on():
                for f, _e, _p, label in views:
                    fd = _service_finding(contract, f, label, ct, prod_project, cons_project,
                                          catalog, project_routes, pm,
                                          {p.get("id") for p in (spec_projects or [])}) if label else None
                    if fd:
                        out.append(fd)
                        break
    except Exception as e:  # noqa: BLE001
        _log.warning("checker_shape_findings_failed", contract=str(getattr(contract, "id", ""))[:60],
                     error=f"{type(e).__name__}: {e}"[:200])
    return out


def _shape_dict(contract, attr: str):
    sh = getattr(contract, attr, None)
    try:
        return sh.to_dict() if sh is not None and hasattr(sh, "to_dict") else (sh if isinstance(sh, dict) else None)
    except Exception as e:  # noqa: BLE001
        _log.warning("checker_shape_dict_failed", error=str(e)[:120])
        return None


# -- FULLFILE: routes outside the changed hunk ------------------------------------------

def _context_diff(path: str, diff: str, full: str) -> str:
    from .diff_walk import diff_lines  # noqa: PLC0415
    added = {no for k, _t, no in diff_lines(diff or "") if k == "+"}
    lines = (full or "").splitlines()
    body = "".join(("+" if i + 1 in added else " ") + ln + "\n" for i, ln in enumerate(lines))
    return (f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
            f"@@ -1,{len(lines)} +1,{len(lines)} @@\n" + body)


def with_full_file_facts(facts: list, diff_files: dict, full_files: dict, project, weak) -> list:
    """Producer facts re-extracted from the party's FULL current files when the
    hunk alone yields no route or only weak ones (class-level [Route] /
    include() prefix outside the hunk). Every route in the current file is
    served, so this only ever adds truth. Unchanged when nothing is better."""
    if not v3.fullfile_on() or not full_files or not diff_files:
        return facts
    if facts and not all(weak(getattr(f, "url", "") or "") for f in facts):
        return facts
    try:
        from .registry import producer_facts_for_diff  # noqa: PLC0415
        ctx = {}
        for p, d in diff_files.items():
            body = full_files.get(p)
            ctx[p] = _context_diff(str(p), d, body) if isinstance(body, str) and body else d
        for p, body in full_files.items():
            if str(p).startswith(sm.CTX) and isinstance(body, str):
                ctx.setdefault(p, _context_diff(sm.real(p), "", body))
        full = [f for f in producer_facts_for_diff(ctx, project) if not weak(getattr(f, "url", "") or "")]
        if full:
            _log.info("contract_fullfile_fallback", routes=[f"{f.method} {f.url}" for f in full][:6])
            return full
    except Exception as e:  # noqa: BLE001
        _log.warning("contract_fullfile_fallback_failed", error=str(e)[:160])
    return facts


# -- THREEWAY: explicit relock instead of a silent self-heal -------------------------------

def relock_event(contract_id: str, frm: tuple, to: tuple, *, reason: str, applied: bool,
                 version_from: int, evidence: str = "") -> dict:
    return {"contract_id": contract_id, "kind": "contract_relock",
            "status": "applied" if applied else "proposed",
            "from": {"method": frm[0], "path": frm[1]}, "to": {"method": to[0], "path": to[1]},
            "reason": reason, "version_from": version_from,
            "version_to": version_from + 1 if applied else version_from,
            "evidence": evidence[:300], "at": int(time.time())}


def contract_version(c_raw: dict) -> int:
    v = str((c_raw or {}).get("version") or "1").strip()
    return int(v) if v.isdigit() else 1


def apply_relock(c_raw: dict, to: tuple, reason: str) -> dict:
    """Explicitly re-pin a contract endpoint: version+1, status locked, and an
    auditable relock_history entry (never a silent in-place edit)."""
    ep = c_raw.get("endpoint") if isinstance(c_raw.get("endpoint"), dict) else {}
    frm = (str(ep.get("method") or ""), str(ep.get("path") or ""))
    ver = contract_version(c_raw)
    ev = relock_event(str(c_raw.get("id") or ""), frm, to, reason=reason, applied=True, version_from=ver)
    ep["method"], ep["path"] = to[0], to[1]
    c_raw["endpoint"] = ep
    c_raw["version"], c_raw["status"] = ver + 1, "locked"
    c_raw.setdefault("relock_history", []).append({k: ev[k] for k in ("from", "to", "reason",
                                                                        "version_from", "version_to", "at")})
    return ev


__all__ = ["P2_CHECKS", "REASON_OF_CHECK", "apply_relock", "contract_version", "decide", "make_project_routes", "normalize",
           "reason_of_check", "relock_event", "shape_findings", "with_full_file_facts"]
