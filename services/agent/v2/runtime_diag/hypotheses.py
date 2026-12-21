"""v2/runtime_diag/hypotheses.py — observation → hypotheses → confirmation (Phase 9).

PURE: no I/O. Input is what the sandboxed run observed (network, DOM timeline,
framework state probes, the forced-refresh probe, bisection variants) plus the
static facts of the route chain. Output is a ranked list of hypotheses, each
with the evidence for/against it, and AT MOST ONE confirmed class.

A class is CONFIRMED only by a runtime discriminator, never by a static smell:
  view_not_refreshed   state already updated + DOM stale + a forced check of
                       that one view renders it (and/or the bisection variant
                       with framework-default ancestors renders it)
  async_never_settles  response arrived, the instance's loading state never
                       changed, forcing a check changes nothing
  data_empty           response body is empty and DOM == state == response
  binding_mismatch     response + state hold data, not loading, DOM shows none
                       of it, forcing a check changes nothing
  request_failed / request_never_sent / route_param_mismatch / js_error
                       straight from the network log / console
  not_reproduced       the page renders the data → ask for evidence
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from typing import Optional

from observability.logging import get_logger  # noqa: E402

_log = get_logger("squadcode.runtime_diag.hypotheses")

CLASSES = ("template_scope_missing", "view_not_refreshed", "async_never_settles", "data_empty", "binding_mismatch",
           "route_param_mismatch", "request_failed", "request_never_sent", "js_error", "not_reproduced")
FIXABLE = ("template_scope_missing", "view_not_refreshed", "async_never_settles", "binding_mismatch",
           "route_param_mismatch", "js_error")
FRONT_DEFECT = FIXABLE + ("request_never_sent",)
MASKING = ("template_scope_missing",)        # fix first, then observe again
_LOAD_FLAG = re.compile(r"load|busy|pending|fetch|wait|progress|spinner", re.I)
_LOAD_WORDS = re.compile(r"تحميل|يتم\s+التحميل|انتظر|loading|please wait|spinner|\.\.\.$", re.I)


@dataclass
class Hypothesis:
    cls: str
    status: str = "candidate"          # confirmed | supported | ruled_out | candidate
    score: float = 0.0
    evidence: list = field(default_factory=list)
    against: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


# ── template facts ──────────────────────────────────────────────────────────

def loading_markers(template: str) -> list:
    """[(flag_expression, text)] — texts the template shows only while a
    loading-like flag is set (*ngIf / v-if / {flag && …})."""
    out = []
    for m in re.finditer(r"<(\w[\w-]*)[^>]*?(?:\*ngIf|v-if|v-show|\[hidden\])\s*=\s*\"([^\"]+)\"[^>]*>(.*?)</\1>",
                         template or "", re.S):
        expr, inner = m.group(2), re.sub(r"<[^>]+>", " ", m.group(3))
        txt = re.sub(r"\s+", " ", inner).strip()
        first = re.match(r"\s*(!?)\s*(?:this\.)?([A-Za-z_$][\w$]*)", expr)
        if first and not first.group(1) and _LOAD_FLAG.search(first.group(2)) and txt \
                and len(txt) <= 80 and "{{" not in txt:
            out.append((expr.strip(), txt))
    for m in re.finditer(r"\{\s*(!?[\w.]+)\s*&&\s*\(?\s*<(\w+)[^>]*>([^<{]{2,80})<", template or ""):
        if _LOAD_FLAG.search(m.group(1)):
            out.append((m.group(1), m.group(3).strip()))
    return out


def _flag_value(state: dict, expr: str) -> Optional[bool]:
    """Evaluate a simple flag expression ('loading', '!ready', 'a && b' → first
    identifier) against the probed state. None when unknown."""
    m = re.match(r"\s*(!?)\s*(?:this\.)?([A-Za-z_$][\w$]*)", expr or "")
    if not m or not isinstance(state, dict) or m.group(2) not in state:
        return None
    v = state[m.group(2)]
    if not isinstance(v, bool):
        v = bool(v) if isinstance(v, (int, float, str)) else (v is not None)
    return (not v) if m.group(1) else v


# ── response facts ─────────────────────────────────────────────────────────

def _json(text: str):
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        _log.debug("runtime_diag.swallowed", where="hypotheses.py:87")
        return None


def body_is_empty(body) -> bool:
    if body in (None, "", [], {}):
        return True
    if isinstance(body, list):
        return all(body_is_empty(x) for x in body)
    if isinstance(body, dict):
        return all(body_is_empty(v) or v in (0, 0.0, False) for v in body.values())
    return False


def _pattern_rx(path: str):
    segs = [s for s in (path or "").split("?")[0].strip("/").split("/") if s]
    parts = ["[^/]+" if (s.startswith("{") or s.startswith(":")) else re.escape(s) for s in segs]
    return re.compile(r"/" + "/".join(parts) + r"/?(?:\?.*)?$", re.I)


def match_target(requests: list, calls: list) -> list:
    """Requests that correspond to the leaf component's declared calls."""
    out = []
    for r in requests or []:
        if r.get("type") not in ("xhr", "fetch"):
            continue
        path = re.sub(r"^https?://[^/]+", "", r.get("url") or "")
        for c in calls or []:
            if r.get("method") == c.get("method") and _pattern_rx(c.get("path")).search(path):
                out.append({**r, "call": c})
                break
    return out


def _bad_id(url: str) -> bool:
    return bool(re.search(r"/(NaN|undefined|null|%7B\w+%7D|\{\w+\})(/|$|\?)", url or ""))


# ── the classifier ─────────────────────────────────────────────────────────

def _leaf(snapshot: dict, leaf_name: str) -> dict:
    for c in ((snapshot or {}).get("probe") or {}).get("components") or []:
        if c.get("name") == leaf_name:
            return c
    return {}


def classify(obs: dict) -> dict:
    """obs = {flow, calls, leaf: {name, template}, route_params, variants:{name: flow}}
    → {hypotheses:[…], confirmed: cls|None, summary:{…}}"""
    flow = obs.get("flow") or {}
    leaf_name = (obs.get("leaf") or {}).get("name") or ""
    markers = loading_markers((obs.get("leaf") or {}).get("template") or "")
    timeline = flow.get("timeline") or []
    reqs = flow.get("requests") or []
    targets = match_target(reqs, obs.get("calls") or [])
    errors = flow.get("page_errors") or []
    cons_err = [c for c in flow.get("console") or [] if c.get("type") == "error"]
    H = {c: Hypothesis(c) for c in CLASSES}
    summ: dict = {"targets": [{"url": t.get("url"), "status": t.get("status"), "t_end": t.get("t_end"),
                               "bytes": t.get("bytes"), "failure": t.get("failure")} for t in targets],
                  "markers": markers, "probe_available": False}
    final = timeline[-1] if timeline else {}
    leaf_final = _leaf(final, leaf_name)
    leaf_text = (leaf_final.get("text") if leaf_final else None)
    if leaf_text is None:
        leaf_text = final.get("text") or ""
    summ["leaf_found"] = bool(leaf_final.get("found"))
    summ["leaf_text_final"] = leaf_text[:400]
    probe_ok = bool(((final.get("probe") or {}).get("available")))
    summ["probe_available"] = probe_ok
    state = leaf_final.get("state") if isinstance(leaf_final.get("state"), dict) else {}
    summ["leaf_state_final"] = state

    # 1. request level
    if not targets:
        bad = [r for r in reqs if r.get("type") in ("xhr", "fetch") and _bad_id(r.get("url"))]
        if bad:
            H["route_param_mismatch"].status = "confirmed"
            H["route_param_mismatch"].score = 0.9
            H["route_param_mismatch"].evidence.append(f"request sent with an unresolved id: {bad[0].get('url')}")
        else:
            H["request_never_sent"].status = "supported" if timeline else "candidate"
            H["request_never_sent"].score = 0.6
            H["request_never_sent"].evidence.append(
                "no request matching the component's declared call(s) "
                + ", ".join(f"{c.get('method')} {c.get('path')}" for c in obs.get("calls") or []))
        return _finish(H, summ)
    t0 = targets[-1]
    if t0.get("failure") or (t0.get("status") or 0) >= 400:
        H["request_failed"].status = "confirmed"
        H["request_failed"].score = 0.9
        H["request_failed"].evidence.append(f"{t0.get('method')} {t0.get('url')} → "
                                            f"{t0.get('status') or t0.get('failure')}")
        return _finish(H, summ)
    if _bad_id(t0.get("url")):
        H["route_param_mismatch"].status = "confirmed"
        H["route_param_mismatch"].score = 0.85
        H["route_param_mismatch"].evidence.append(f"id in request: {t0.get('url')}")
    body = _json(t0.get("body_excerpt") or "")
    empty = body_is_empty(body) if body is not None else (int(t0.get("bytes") or 0) <= 2)
    summ["response_empty"] = empty
    resp_end = int(t0.get("t_end") or 0)
    after = [s for s in timeline if int(s.get("t") or 0) >= resp_end + 300]
    before = [s for s in timeline if int(s.get("t") or 0) < resp_end]

    def ltext(s):
        lf = _leaf(s, leaf_name)
        return (lf.get("text") if lf.get("found") else s.get("text")) or ""
    shows_loading = [s for s in after if _shows_loading(ltext(s), markers)]
    stale = bool(after) and len(shows_loading) == len(after)
    unchanged = bool(after) and bool(before) and ltext(after[-1]).strip() == ltext(before[-1]).strip()
    summ.update(dom_stuck_on_loading=stale, dom_unchanged_after_response=unchanged,
                samples_after_response=len(after))
    if errors:
        H["js_error"].status = "supported"
        H["js_error"].score = 0.5
        H["js_error"].evidence += [f"uncaught: {e.get('error', '')[:200]}" for e in errors[:3]]
    elif cons_err:
        H["js_error"].evidence += [f"console error: {c.get('text', '')[:200]}" for c in cons_err[:3]]

    # 2. state vs DOM
    flag_vals = {expr: _flag_value(state, expr) for expr, _t in markers}
    summ["loading_flags_in_state"] = flag_vals
    state_loading = any(v is True for v in flag_vals.values())
    state_settled = bool(flag_vals) and all(v is False for v in flag_vals.values())
    data_in_state = _data_in_state(state, body)
    summ["data_in_state"] = data_in_state
    ref = flow.get("refresh") or {}
    ref_applied = bool(ref.get("applied"))
    ref_text = ""
    if ref_applied:
        ref_text = (_leaf({"probe": ref.get("probe_after")}, leaf_name).get("text")
                    or ref.get("text_after") or "")
    ref_changed = ref_applied and ref_text.strip() != (leaf_text or "").strip()
    ref_clears_loading = ref_changed and not _shows_loading(ref_text, markers)
    summ.update(forced_refresh_applied=ref_applied, forced_refresh_changed_dom=ref_changed,
                forced_refresh_text=ref_text[:400])
    variants = obs.get("variants") or {}
    vres = {}
    for name, vf in variants.items():
        vt = (vf or {}).get("timeline") or []
        vlast = vt[-1] if vt else {}
        vtxt = ltext(vlast) if vlast else ""
        vres[name] = {"leaf_text_final": vtxt[:300], "stuck": _shows_loading(vtxt, markers) if vt else None}
    summ["variants"] = vres

    # an error thrown during a framework check aborts the rest of that check → it
    # can freeze OTHER views too; only a bisection that renders without it can
    # separate "the view is skipped" from "the check crashed"
    tick_errors = [c.get("text", "")[:160] for c in cons_err
                   if int(c.get("t") or 0) >= resp_end - 50 and re.match(r"\s*ERROR\b", c.get("text") or "")]
    summ["errors_during_checks_after_response"] = tick_errors[:4]
    variant_ok = any(v.get("stuck") is False for v in vres.values())

    # the leaf's template compiled WITHOUT its directives (dev-mode framework
    # warning names the component): conditionals/loops never render, so every
    # other symptom is downstream of it — fix this first, then look again
    scope_msgs = [c.get("text", "")[:220] for c in flow.get("console") or []
                  if leaf_name and ("'%s'" % leaf_name) in (c.get("text") or "")
                  and re.search(r"NG0303|NG0304|isn't a known property|is not a known element", c.get("text") or "")]
    ms = obs.get("module_scope") or {}
    summ["leaf_template_scope_errors"] = scope_msgs[:3]
    summ["leaf_module_scope"] = {k: ms.get(k) for k in ("declared_in", "declared_in_loaded")} if ms else None
    if scope_msgs:
        h = H["template_scope_missing"]
        h.status, h.score = "confirmed", 0.97
        h.evidence.append("framework (dev mode) while rendering the leaf: " + scope_msgs[0].split("\n")[0])
        if ms:
            dec = [d.get("module") for d in ms.get("declared_in") or []]
            h.evidence.append(f"{leaf_name} is declared in {dec or 'no NgModule'}; loaded among them: "
                              f"{ms.get('declared_in_loaded') or 'none'}")
        h.evidence.append("DOM of the leaf shows only its static text: " + (leaf_text or "")[:120].replace("\n", " "))
        for c in ("view_not_refreshed", "async_never_settles", "binding_mismatch"):
            H[c].against.append("masked: the leaf's conditional blocks cannot render until its template scope is fixed")
        return _finish(H, summ)
    if stale or unchanged:
        if (state_settled or data_in_state) and ref_clears_loading:
            h = H["view_not_refreshed"]
            confirmed = variant_ok or not tick_errors
            h.status, h.score = ("confirmed", 0.95) if confirmed else ("supported", 0.6)
            if tick_errors:
                h.against.append("errors were thrown during checks after the response: " + tick_errors[0])
                H["js_error"].status = "supported" if not variant_ok else H["js_error"].status
                H["js_error"].evidence.append("error during a framework check after the response: " + tick_errors[0])
            h.evidence += [
                f"response {t0.get('status')} at {resp_end} ms; DOM still shows the loading state "
                f"{len(after)} sample(s) later",
                f"component instance: loading flag(s) {flag_vals} / data present: {data_in_state}",
                "forced check of that one view (ng.applyChanges) → DOM renders: "
                + ref_text[:160].replace("\n", " ")]
            for name, v in vres.items():
                if v.get("stuck") is False:
                    h.evidence.append(f"bisection variant '{name}' renders the data (not stuck)")
                elif v.get("stuck") is True:
                    h.evidence.append(f"bisection variant '{name}' still stuck")
            H["async_never_settles"].status = "ruled_out"
            H["async_never_settles"].against.append("the instance's loading state already flipped")
        elif state_loading and probe_ok and not ref_clears_loading:
            h = H["async_never_settles"]
            h.status, h.score = "confirmed", 0.9
            h.evidence += [f"response {t0.get('status')} at {resp_end} ms but the instance still has "
                           f"loading flag(s) {flag_vals}",
                           "forced check changes nothing" if ref_applied else "no forced check possible"]
            if data_in_state:
                h.evidence.append("the data itself was assigned — only the completion-based reset never ran")
            H["view_not_refreshed"].status = "ruled_out"
            H["view_not_refreshed"].against.append("instance state is still loading — the view is right")
        elif not probe_ok:
            for c in ("view_not_refreshed", "async_never_settles"):
                H[c].status = "candidate"
                H[c].score = 0.3
                H[c].evidence.append("DOM stuck after a successful response; framework probe unavailable")
            for name, v in vres.items():
                if v.get("stuck") is False:
                    H["view_not_refreshed"].status = "supported"
                    H["view_not_refreshed"].score = 0.7
                    H["view_not_refreshed"].evidence.append(f"bisection variant '{name}' renders the data")
    if empty and not (stale and state_loading):
        h = H["data_empty"]
        consistent = not ref_changed
        h.status = "confirmed" if consistent else "supported"
        h.score = 0.9 if consistent else 0.5
        h.evidence += [f"response {t0.get('status')} with an empty payload: "
                       f"{(t0.get('body_excerpt') or '')[:160]}",
                       "DOM consistent with state (forced check changes nothing)" if consistent
                       else "forced check changed the DOM"]
        if consistent:
            for c in ("view_not_refreshed", "async_never_settles", "binding_mismatch"):
                if H[c].status != "confirmed":
                    H[c].status = "ruled_out"
                    H[c].against.append("the API returned no data; the page shows exactly that")
    elif not stale and not unchanged and not empty:
        if data_in_state and state_settled is not False and not ref_changed and _no_values(leaf_text, body):
            h = H["binding_mismatch"]
            h.status, h.score = "supported", 0.6
            h.evidence.append("state holds the response but none of its values appear in the DOM")
        else:
            H["not_reproduced"].status = "confirmed"
            H["not_reproduced"].score = 0.8
            H["not_reproduced"].evidence.append("the page left the loading state and rendered after the response")
    return _finish(H, summ)


def _shows_loading(text: str, markers: list) -> bool:
    t = (text or "").strip()
    if markers:
        return any(m[1] and m[1] in t for m in markers)
    return bool(_LOAD_WORDS.search(t))


def _data_in_state(state: dict, body) -> bool:
    if not isinstance(state, dict) or body is None:
        return False
    bkeys = set(body.keys()) if isinstance(body, dict) else set()
    for k, v in state.items():
        if isinstance(v, dict) and v and (bkeys & set(v.keys()) or v.get("_array")):
            return True
        if isinstance(v, dict) and v.get("_array"):
            return True
    return False


def _no_values(text: str, body) -> bool:
    vals = []

    def walk(x):
        if isinstance(x, dict):
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x[:5]:
                walk(v)
        elif isinstance(x, (int, float)) and x not in (0, 1):
            vals.append(str(x))
        elif isinstance(x, str) and 2 < len(x) < 40:
            vals.append(x)
    walk(body)
    return bool(vals) and not any(v in (text or "") for v in vals)


def _finish(H: dict, summ: dict) -> dict:
    hs = sorted(H.values(), key=lambda h: (-{"confirmed": 3, "supported": 2, "candidate": 1,
                                              "ruled_out": 0}[h.status], -h.score))
    confirmed = next((h.cls for h in hs if h.status == "confirmed"), None)
    return {"hypotheses": [h.to_dict() for h in hs if h.evidence or h.against or h.status != "candidate"],
            "confirmed": confirmed, "summary": summ}


__all__ = ["classify", "CLASSES", "FIXABLE", "FRONT_DEFECT", "loading_markers", "match_target",
           "body_is_empty", "Hypothesis"]
