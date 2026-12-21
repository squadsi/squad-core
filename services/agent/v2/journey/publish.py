"""v2/journey/publish — the route that publishes a record, and the visitor journeys that need it called first.

sq-e2e-followalong r9 (acmeapp#135 rerun f20, owner approved 2026-11-18): the owner journey created a funnel
and added its thank-you step but never published it; the visitor then opened /f/<slug> and saw only «هذا العرض لم
يُنشر بعد» (not published yet) — f19's owner journey had happened to call PATCH /v1/funnels/{id}/status, f20's did
not. A record a logged-out visitor opens by its public address must be published by the owner journey before the
visit, every run.

From the code, a write route on a record (".../{id}/<word>") is marked
  "publishes": true                 — its action / command / last path word says publish / activate / go live / launch
  "publish_query": "publish=true"   — a [FromQuery] bool the action reads that turns publishing on
  "publish_body": {"status": 1}     — a body field that does (a bool named like publish / an enum member Published)
spec.derive sends a spec back for repair when a visitor page uses a
value the owner journey saved from that record's calls and the owner journey calls none of its publish routes; still
missing after the repair round, the publish call is appended to the owner journey (when the record's id was saved).
The same rule keeps the visitor's record values honest: a page that puts a fixed value ("/f/{slug}/1") where the front
route reads a record value (":order") goes back for repair — the value is saved from the owner call that made it
(its answer, or what it sent), never guessed. PURE helpers; never raise.
"""
from __future__ import annotations

import json
import re
from typing import Callable, Optional

from observability.logging import get_logger

log = get_logger("squadcode.journey.publish")

_OFF = ("0", "off", "false", "no")
NOT_PUBLISHED = "opens the public page of a record its owner journey never publishes"
GUESSED = "puts a fixed value where the page reads a record's own value"
_PH = re.compile(r"\{([A-Za-z_][\w.]*)\}")
_WRITE = ("POST", "PUT", "PATCH")
_PUB_WORD = re.compile(r"(?i)(?:publish|activate|go-?live|go_live|launch|make-?live)")
_UNPUB = re.compile(r"(?i)(?:un|de)publish|deactivate")
_PUB_FIELD = re.compile(r"(?i)^(?:is)?(?:publish(?:ed)?|active|live|visible)$")


def _segs(path: str) -> list:
    return [s for s in str(path or "").split("?")[0].strip("/").split("/") if s]


def _is_param(seg: str) -> bool:
    return seg.startswith("{") or seg.startswith(":")


def record_of(path: str) -> str:
    """PURE. The record collection a ".../{id}/..." route acts on: "/v1/funnels/{funnelId}/status" → "/v1/funnels"
    ('' when the path names no record id)."""
    segs = _segs(path)
    for i, s in enumerate(segs):
        if _is_param(s) and i > 0:
            return "/" + "/".join(segs[:i]).lower()
    return ""


def norm(path: str) -> str:
    """PURE. A route / step path with every placeholder as {} and lower case (no query)."""
    return "/" + "/".join("{}" if _is_param(s) else s.lower() for s in _segs(path))


def _action_after(text: str, start: int) -> tuple:
    """(action name, its parameter list) of the first C# method after offset start."""
    m = re.search(r"\b(?:public|internal|protected)\b[^(;{=]*?\b(\w+)\s*\(([^)]*)\)", text[start:start + 2500])
    return (m.group(1), m.group(2)) if m else ("", "")


def cs_publish(text: str, method: str, path: str, texts: Optional[dict] = None) -> dict:
    """PURE. {"publishes": True, "publish_query"?: "x=true"} when the C# action serving METHOD path publishes its
    record ({} otherwise)."""
    verb = str(method or "").capitalize()
    p = norm(path)
    ms = list(re.finditer(r"\[Http" + verb + r'(?:\(\s*"([^"]*)"[^)]*\))?\s*\]', text or ""))
    named = [m for m in ms if (m.group(1) or "").strip("/") and p.endswith(norm(m.group(1)))]
    for m in named or [m for m in ms if not (m.group(1) or "").strip("/")]:
        name, params = _action_after(text, m.end())
        if not name:
            continue
        nxt = re.search(r"\[Http(?:Get|Post|Put|Patch|Delete)\b", text[m.end():])
        own = text[m.end():m.end() + (nxt.start() if nxt else 2500)][:2500]      # this action only
        cmd = re.findall(r"\bnew\s+(\w+)\s*(?:\(|\{|\n)", own)
        cmd = cmd[0] if cmd else ""
        if _UNPUB.search(name) or _UNPUB.search(cmd):
            return {}
        if not (_PUB_WORD.search(name) or _PUB_WORD.search(cmd)):
            return {}
        out: dict = {"publishes": True}
        rules = handler_rules(texts or {}, cmd) if texts else []
        if rules:
            out["publish_requires"] = rules
        for prm in params.split(","):
            q = re.match(r"\s*\[FromQuery[^\]]*\]\s*bool\??\s+(\w+)", prm)
            if q and _PUB_FIELD.match(q.group(1)):
                out["publish_query"] = f"{q.group(1)}=true"
                break
        return out
    return {}


# sq-e2e r9 (#135 f21): the owner journey published, but chose a LeadMagnet funnel → HTTP 422 "lead_magnet_file_required;
# optin_step_required". The publish route lists the rules its code checks first ("publish_requires"): the messages of
# the validators its handler calls (FunnelPublishValidator.Validate), each with the record types ("case FunnelType.X:")
# it applies to — so setup builds a record that can be published.
_MSG = re.compile(r'(?:\bmessage\s*=\s*\$?"([^"{}]{4,160})"|\bthrow\s+new\s+\w*Exception\(\s*\$?"([^"{}]{4,160})")')
_CASE = re.compile(r"\bcase\s+(?:[\w.]+\.)?(\w+)\s*:")
_STATIC_M = re.compile(r"\b(?:private|public|internal|protected)\s+static\s+[\w<>\[\],.?\s]+?\s+(\w+)\s*\(")
_VALIDATOR = re.compile(r"\b([A-Z]\w*(?:Validator|Rules|Policy|Checker))\.(\w+)\s*\(")
# the rule CODE next to its message ({ rule = "steps_required", message = "…" }) — the 422
# answer names the code, so the rule list carries both («steps_required — Add at least one step before publishing»).
_RULE_CODE = re.compile(r'\brule\s*=\s*"([a-z][a-z0-9_]{2,60})"')


def _class_text(texts: dict, name: str) -> str:
    rx = re.compile(r"\bclass\s+" + re.escape(name) + r"\b")
    for t in (texts or {}).values():
        if name in t:
            m = rx.search(t)
            if m:
                nxt = re.search(r"\n\s*(?:public|internal)\s+(?:static\s+|sealed\s+|partial\s+)*class\s", t[m.end():])
                return t[m.start():m.end() + (nxt.start() if nxt else 60000)]
    return ""


def _labels(body: str, pos: int) -> list:
    """The case labels a position of a switch body sits under (since the last break / return / switch)."""
    stop = max(body.rfind("break;", 0, pos), body.rfind("switch", 0, pos), body.rfind("return", 0, pos))
    return [m.group(1) for m in _CASE.finditer(body, stop if stop >= 0 else 0, pos)]


def validator_rules(texts: dict, cls: str, method: str, limit: int = 16) -> list:
    """PURE. "<types>: <message>" / "<message>" for the messages a static validator method (and the helpers of its
    class it calls) adds, the record types from the switch case it sits under."""
    ct = _class_text(texts, cls)
    if not ct:
        return []
    ms = list(_STATIC_M.finditer(ct))
    bodies = {m.group(1): ct[m.start():(ms[i + 1].start() if i + 1 < len(ms) else len(ct))] for i, m in enumerate(ms)}
    main = bodies.get(method) or ""
    out: list = []

    def put(lbl: list, msg: str):
        x = (f"{'/'.join(dict.fromkeys(lbl))}: " if lbl else "") + msg
        if x not in out:
            out.append(x)
    codes = True
    for m in _MSG.finditer(main):
        put(_labels(main, m.start()), _with_code(main, m, codes))
    for name, body in bodies.items():
        if name == method:
            continue
        calls = [c.start() for c in re.finditer(r"\b" + re.escape(name) + r"\s*\(", main)]
        if not calls:
            continue
        lbl = [x for c in calls for x in _labels(main, c)]
        for m in _MSG.finditer(body):
            put(lbl if all(_labels(main, c) for c in calls) else [], _with_code(body, m, codes))
    return out[:limit]


def _with_code(text: str, m: "re.Match", codes: bool) -> str:
    """The rule message, prefixed by the rule code written in the same initializer (when there is one)."""
    msg = m.group(1) or m.group(2)
    if not codes:
        return msg
    lo = max(text.rfind("{", 0, m.start()), text.rfind("(", 0, m.start()), 0)
    hi = text.find("}", m.end())
    c = _RULE_CODE.search(text[lo:hi if hi > 0 else m.end() + 200])
    return f"{c.group(1)} — {msg}" if c else msg


def handler_rules(texts: dict, command: str) -> list:
    """PURE. The publish rules of a command's handler: the validators it calls (X.Validate(…)). [] = unknown."""
    if not command:
        return []
    for t in (texts or {}).values():
        if f"IRequestHandler<{command}" in t:
            seen, out = set(), []
            for m in _VALIDATOR.finditer(t):
                if (m.group(1), m.group(2)) in seen:
                    continue
                seen.add((m.group(1), m.group(2)))
                out += [r for r in validator_rules(texts, m.group(1), m.group(2)) if r not in out]
            return out[:16]
    return []


def path_publish(method: str, path: str) -> dict:
    """PURE. Node / Python / unknown code: the last literal word of a record route says publish / activate."""
    segs = _segs(path)
    if str(method or "").upper() not in _WRITE or not record_of(path) or not segs or _is_param(segs[-1]):
        return {}
    last = segs[-1]
    if _UNPUB.search(last) or not _PUB_WORD.search(last):
        return {}
    return {"publishes": True}


def body_publish(rec: dict) -> dict:
    """PURE. A body value that turns publishing on, from the route's body / body_types hints ({} = none needed)."""
    bt = rec.get("body_types") if isinstance(rec.get("body_types"), dict) else {}
    for f in rec.get("body") or []:
        if _PUB_FIELD.match(str(f)):
            return {str(f): True}
    for f, h in bt.items():
        mm = re.search(r"(?i)\b(?:Published|Active|Live|Public)\s*=\s*(\d+)", str(h))
        if mm and re.match(r"(?i)^(?:status|state|visibility)$", str(f)):
            return {str(f): int(mm.group(1))}
    return {}


def annotate(routes: list, texts: Optional[dict] = None) -> int:
    """Mark the publish routes (see the module doc). Returns how many. Never raises."""
    n = 0
    try:
        for r in routes or []:
            m = str(r.get("method") or "").upper()
            if m not in _WRITE or not record_of(str(r.get("path") or "")):
                continue
            f = str(r.get("file") or "").replace("\\", "/")
            t = (texts or {}).get(f) if f.endswith(".cs") else None
            hit = cs_publish(t, m, str(r.get("path") or ""), texts) if t else path_publish(m, str(r.get("path") or ""))
            if not hit:
                continue
            body = body_publish(r)
            if body:
                hit["publish_body"] = body
            r.update(hit)
            n += 1
    except Exception as e:  # noqa: BLE001 — hints are optional
        log.debug("journey.ignored", at="publish.py:annotate", error=type(e).__name__)
    return n


def publish_routes(routes: list, record: str) -> list:
    return [r for r in routes or [] if r.get("publishes") and record and record_of(str(r.get("path") or "")) == record]


def _call(r: dict) -> str:
    q = f"?{r['publish_query']}" if r.get("publish_query") else ""
    b = f" with body {json.dumps(r['publish_body'])}" if r.get("publish_body") else ""
    return f"{str(r.get('method') or '').upper()} {r.get('path')}{q}{b}"


def _pages(j: dict) -> list:
    return [(s, str(s.get("page") or s.get("start") or "")) for s in j.get("steps") or []
            if isinstance(s, dict) and s.get("kind") in ("ui", "walk") and not s.get("app")]


def _names(v: dict) -> set:
    return {m.group(1).split(".")[0] for _s, p in _pages(v) for m in _PH.finditer(p)} - {"seed", "t"}


def _owners(spec: dict, v: dict) -> list:
    js = [j for j in (spec or {}).get("journeys") or [] if isinstance(j, dict)]
    if v.get("after"):
        return [j for j in js if str(j.get("id")) == str(v["after"])]
    return [j for j in js if j.get("actor") in ("owner", "member")]


def _calls(owner: dict, rr: list) -> list:
    """The owner's steps that call one of the routes rr (method + path shape)."""
    want = {(str(r.get("method") or "").upper(), norm(str(r.get("path") or ""))) for r in rr}
    return [s for s in owner.get("steps") or [] if isinstance(s, dict) and s.get("kind") == "api" and not s.get("app")
            and (str(s.get("method") or "GET").upper(), norm(str(s.get("path") or ""))) in want]


def _records_for(owner: dict, names: set, routes: list) -> list:
    """[(record, publish routes)] for the records whose calls in the owner journey saved one of names: the call's own
    collection, then its parents ("/v1/funnels/{id}/steps" → "/v1/funnels")."""
    out, seen = [], set()
    for s in owner.get("steps") or []:
        if not isinstance(s, dict) or s.get("kind") != "api" or s.get("app") or not isinstance(s.get("save"), dict):
            continue
        if not set(s["save"]) & names:
            continue
        segs = _segs(str(s.get("path") or ""))
        for k in range(len(segs), 0, -1):
            if _is_param(segs[k - 1]):
                continue
            rec = record_of("/" + "/".join(segs[:k]) + "/{id}")
            pr = publish_routes(routes, rec)
            if pr:
                if rec not in seen:
                    seen.add(rec)
                    out.append((rec, pr))
                break
    return out


def _route_of(pr: list, step: dict) -> dict:
    return next((x for x in pr if norm(str(x.get("path"))) == norm(str(step.get("path")))), pr[0])


def _has_query(step: dict, q: str) -> bool:
    return q.split("=")[0].lower() + "=" in str(step.get("path") or "").lower().split("?", 1)[-1] \
        if "?" in str(step.get("path") or "") else False


def problems(spec: dict, routes: Optional[list]) -> list:
    """PURE. "<owner id>/…: …NOT_PUBLISHED…" for every record a visitor page reads a value of (saved by the owner
    journey) whose publish route the owner journey never calls, or calls without the query value that publishes."""
    errs: list = []
    if not routes or not isinstance((spec or {}).get("journeys"), list):
        return errs
    for v in spec["journeys"]:
        if not isinstance(v, dict) or v.get("actor") != "visitor":
            continue
        names = _names(v)
        if not names:
            continue
        page = next((p for _s, p in _pages(v) if _PH.search(p)), "")
        for o in _owners(spec, v):
            for rec, pr in _records_for(o, names, routes):
                hit = _calls(o, pr)
                if not hit:
                    req = [x for r in pr[:1] for x in r.get("publish_requires") or []][:8]
                    errs.append(f"{o.get('id')}/publish: {v.get('id')} {NOT_PUBLISHED} ({rec} — {page}): a logged-out "
                                f"visitor sees only a not-published notice there. After the record is complete (its "
                                f"steps / parts added), add a step that calls {' or '.join(_call(r) for r in pr[:2])} "
                                f"(\"publishes\", from its code)"
                                + (f"; set the record up so it meets the rules it checks first: {' | '.join(req)}" if req else ""))
                    continue
                for s in hit:
                    q = str(_route_of(pr, s).get("publish_query") or "")
                    if q and not _has_query(s, q):
                        errs.append(f"{o.get('id')}/{s.get('id')}: {NOT_PUBLISHED} ({rec}): it calls {s.get('method')} "
                                    f"{s.get('path')} without \"?{q}\" — the action reads it from the query and "
                                    f"publishes nothing without it")
    return errs


def _front_match(page: str, front_routes: list) -> Optional[list]:
    """The front route pattern (segments) best matching a page: same length, literal segments equal."""
    ps = _segs(page)
    best, score = None, -1
    for fr in front_routes or []:
        fs = _segs(str(fr))
        if len(fs) != len(ps):
            continue
        ok, sc = True, 0
        for a, b in zip(fs, ps):
            if _is_param(a):
                continue
            if _is_param(b) or a.lower() != b.lower():
                ok = False
                break
            sc += 1
        if ok and sc > score:
            best, score = fs, sc
    return best


def _pname(seg: str) -> str:
    return seg.lstrip(":{").rstrip("?}").split(":")[0]


def guessed(spec: dict, front_routes: Optional[list]) -> list:
    """PURE. A visitor page that reads a saved record value AND puts a fixed literal where its front route reads
    another record value ("/f/{slug}/1" for "f/:slug/:order")."""
    errs: list = []
    for v in (spec or {}).get("journeys") or []:
        if not isinstance(v, dict) or v.get("actor") != "visitor":
            continue
        for s, page in _pages(v):
            fs = _front_match(page, front_routes or []) if _PH.search(page) else None
            for a, b in zip(fs or [], _segs(page)):
                if _is_param(a) and not _is_param(b):
                    x = _pname(a)
                    errs.append(f"{v.get('id')}/{s.get('id')}: page {page} {GUESSED} («{b}» where the front route "
                                f"/{'/'.join(fs)} reads :{x}) — never guess it: save {{{x}}} in the owner journey from "
                                f"the answer of the call that made it (e.g. \"save\": {{\"{x}\": \"$.{x}\"}} on the add "
                                f"call, or the value it sent in \"body\") and use {{{x}}}")
    return errs


def _answers(rec: Optional[dict], field: str) -> bool:
    a = (rec or {}).get("answer")
    return isinstance(a, list) and field.lower() in {str(x).lower() for x in a}


def _saved_like(owners: list, x: str) -> str:
    xl = x.lower()
    for o in owners:
        for s in o.get("steps") or []:
            for var in (s.get("save") or {}) if isinstance(s, dict) and isinstance(s.get("save"), dict) else {}:
                if str(var).lower() == xl or str(var).lower().endswith(xl):
                    return str(var)
    return ""


def _save_from_answer(owners: list, x: str, routes: Optional[list], route_record: Optional[Callable]) -> str:
    """Add {"x": "$.x"} to the LAST owner call whose answer carries x or whose body sends x; returns x ('' = none)."""
    for o in owners:
        for s in reversed(o.get("steps") or []):
            if not isinstance(s, dict) or s.get("kind") != "api" or s.get("app"):
                continue
            body = s.get("body") if isinstance(s.get("body"), dict) else {}
            rec = route_record(str(s.get("method") or "GET"), str(s.get("path") or ""), routes or []) \
                if route_record else None
            if _answers(rec, x) or x.lower() in {str(k).lower() for k in body}:
                if not isinstance(s.get("save"), dict):
                    s["save"] = {}
                s["save"][x] = f"$.{x}"
                return x
    return ""


def _id_var(owner: dict, rec: str, r: Optional[dict]) -> str:
    """The owner's saved variable holding the record's id: the publish route's own param name, else the value saved
    from the record's create call as "$" / "$.id" / "<x>Id"."""
    if not r:
        return ""
    pname = next((_pname(x) for x in _segs(str(r.get("path") or "")) if _is_param(x)), "")
    saved: dict = {}
    for s in owner.get("steps") or []:
        if isinstance(s, dict) and isinstance(s.get("save"), dict):
            for var, p in s["save"].items():
                saved[str(var)] = (s, str(p))
    if pname and pname in saved:
        return pname
    for var, (s, p) in saved.items():
        if str(s.get("method") or "").upper() == "POST" and norm(str(s.get("path") or "")) == norm(rec) \
                and (p in ("$", "$.id") or re.search(r"(?i)id$", var)):
            return var
    return ""


def _fix_guess(spec: dict, routes: Optional[list], front_routes: Optional[list], route_record: Optional[Callable]):
    for v in [j for j in (spec or {}).get("journeys") or [] if isinstance(j, dict) and j.get("actor") == "visitor"]:
        owners = _owners(spec, v)
        for s in v.get("steps") or []:
            key = {"ui": "page", "walk": "start"}.get(str(s.get("kind"))) if isinstance(s, dict) else None
            page = str(s.get(key) or "") if key else ""
            if not key or s.get("app") or not _PH.search(page):
                continue
            fs = _front_match(page, front_routes or [])
            segs = _segs(page)
            changed = False
            for i, (a, b) in enumerate(zip(fs or [], list(segs))):
                if _is_param(a) and not _is_param(b):
                    x = _pname(a)
                    var = _saved_like(owners, x) or _save_from_answer(owners, x, routes, route_record)
                    if var:
                        segs[i], changed = "{" + var + "}", True
            if changed:
                s[key] = "/" + "/".join(segs) + (("?" + page.split("?", 1)[1]) if "?" in page else "")


def _fix_publish(spec: dict, routes: Optional[list]):
    js = [j for j in (spec or {}).get("journeys") or [] if isinstance(j, dict)]
    for v in [j for j in js if j.get("actor") == "visitor"]:
        for o in _owners(spec, v):
            for rec, pr in _records_for(o, _names(v), routes or []):
                hit = _calls(o, pr)
                for st in hit:
                    q = str(_route_of(pr, st).get("publish_query") or "")
                    if q and not _has_query(st, q):
                        p = str(st.get("path") or "")
                        st["path"] = p + ("&" if "?" in p else "?") + q
                if hit:
                    continue
                r = next((x for x in pr if not x.get("body_required") or x.get("publish_body")), None)
                idv = _id_var(o, rec, r)
                segs = _segs(str((r or {}).get("path") or ""))
                k = next((i for i, x in enumerate(segs) if _is_param(x)), -1)
                if not r or not idv or k < 0:
                    continue
                segs[k] = "{" + idv + "}"
                path = "/" + "/".join(segs) + (f"?{r['publish_query']}" if r.get("publish_query") else "")
                step = {"kind": "api", "id": "publish-" + rec.strip("/").split("/")[-1], "method":
                        str(r.get("method") or "PATCH").upper(), "path": path, "auth": True,
                        "expect": {"status": [200, 201, 204]}}
                if r.get("publish_body"):
                    step["body"] = dict(r["publish_body"])
                o.setdefault("steps", []).append(step)
                log.info("journey.publish_added", journey=str(o.get("id"))[:60], call=f"{step['method']} {path}"[:120])


# ── journey-publish-prereq (Alex 2026-11-24, spec_6c22aa7fa587461c) ──────────────────────────────────────────────
# The owner journey created a funnel (POST /v1/funnels) and published it right away: PATCH /v1/funnels/1/status?publish=
# true → 422 «steps_required». The publish route's own code says a funnel needs a step first (FunnelPublishValidator), so
# the ❌ was Squad's test setup, not the change — yet it held both PRs. Now a journey that calls a publish route must
# first create every part its publish rules name (a POST <record>/{id}/<part> route of the same record): derive sends
# the spec back for repair, and after the repair round the part's create call is inserted before the publish call.
PREREQ = "publishes a record before it meets the rules its publish code checks"
_REQ_WORD = re.compile(r"(?i)required|at\s+least|must\s+have|add\s+(?:a|an|one|at)|missing|no\s+\w+\s+(?:yet|found)|empty")


def prereq_on() -> bool:
    return True


def _labelled(rule: str) -> bool:
    """A rule that applies only to some record types («LeadMagnet: …») — the journey can't know which applies."""
    return bool(re.match(r"^[A-Z][\w/]*:\s", str(rule or "")))


def _words(s: str) -> set:
    return {w for w in re.split(r"[^a-z0-9]+", str(s or "").lower()) if w}


def _singular(w: str) -> str:
    return w[:-3] + "y" if w.endswith("ies") else (w[:-1] if w.endswith("s") and not w.endswith("ss") else w)


def part_routes(routes: list, record: str) -> list:
    """PURE. The create routes of a record's parts: POST <record>/{id}/<part> (one literal word, not a publish one)."""
    out = []
    for r in routes or []:
        segs = _segs(str(r.get("path") or ""))
        if str(r.get("method") or "").upper() != "POST" or len(segs) < 2 or r.get("publishes"):
            continue
        if not _is_param(segs[-2]) or _is_param(segs[-1]) or _PUB_WORD.search(segs[-1]):
            continue
        if record_of(str(r.get("path") or "")) == record and "/".join(segs[:-2]).lower() == record.strip("/"):
            out.append(r)
    return out


def needed_parts(rules: list, parts: list) -> list:
    """PURE. [(part route, rule)] for every part a publish rule requires (by its word: «steps_required» → /steps)."""
    out = []
    for r in parts or []:
        word = _segs(str(r.get("path") or ""))[-1].lower()
        want = {_singular(w) for w in _words(word.replace("-", " ").replace("_", " "))}
        for rule in rules or []:
            if _labelled(rule) or not _REQ_WORD.search(str(rule).replace("_", " ")):
                continue
            if want and want <= {_singular(w) for w in _words(rule)}:
                out.append((r, str(rule)))
                break
    return out


def _publish_route(routes: list, step: dict) -> Optional[dict]:
    if not isinstance(step, dict) or step.get("kind") != "api" or step.get("app"):
        return None
    key = (str(step.get("method") or "GET").upper(), norm(str(step.get("path") or "")))
    return next((r for r in routes or [] if r.get("publishes")
                 and (str(r.get("method") or "").upper(), norm(str(r.get("path") or ""))) == key), None)


def _calls_before(steps: list, i: int, r: dict) -> bool:
    key = ("POST", norm(str(r.get("path") or "")))
    return any(isinstance(s, dict) and s.get("kind") == "api" and not s.get("app")
               and (str(s.get("method") or "GET").upper(), norm(str(s.get("path") or ""))) == key for s in steps[:i])


def _missing_parts(spec: dict, routes: list):
    """Yield (journey, publish step index, publish route, [(part route, rule)] not created before it)."""
    for j in (spec or {}).get("journeys") or []:
        if not isinstance(j, dict) or j.get("actor") not in ("owner", "member"):
            continue
        steps = j.get("steps") or []
        for i, s in enumerate(steps):
            pr = _publish_route(routes, s)
            if not pr or not pr.get("publish_requires"):
                continue
            rec = record_of(str(pr.get("path") or ""))
            miss = [(r, rule) for r, rule in needed_parts(pr["publish_requires"], part_routes(routes, rec))
                    if not _calls_before(steps, i, r)]
            if miss:
                yield j, i, pr, miss


def prereq_problems(spec: dict, routes: Optional[list]) -> list:
    """PURE. "<journey>/<step>: …PREREQ…" for every publish call made before the record has the parts its rules need."""
    errs: list = []
    try:
        for j, i, pr, miss in _missing_parts(spec, routes or []):
            s = j["steps"][i]
            errs.append(f"{j.get('id')}/{s.get('id')}: {PREREQ} — " + "; ".join(
                f"«{rule[:120]}»: first add the part with POST {r.get('path')} (the record's saved id; body fields "
                f"{', '.join(str(x) for x in (r.get('body') or [])[:8]) or 'as its code reads them'})" for r, rule in miss))
    except Exception as e:  # noqa: BLE001
        log.debug("journey.ignored", at="publish.py:prereq_problems", error=type(e).__name__)
    return errs


_TENANT_FIELD = re.compile(r"^(?:academy|tenant|company|organi[sz]ation|org|school|workspace|account)_?id$")
_USER_FIELD = re.compile(r"^(?:user|owner|created_?by|author)_?id$")


def _typed_guess(field: str, hint: str, idv: str, record: str):
    """PURE. The value of a part-create body field the route gave NO type for, from its name (None = no guess).
    sq-pr159-behaviour (acmeapp#156 journey, 2026-11-25): POST /v1/funnels/1/steps got «Journey academyId»,
    «Journey funnelId», «Journey isTemplateStep» … and answered 400 «Could not convert string to integer» — Squad's
    own setup call failed, the journey stopped there and every later journey was «not walked»."""
    raw = str(field or "")
    f = raw.lower()
    if str(hint or "").strip():
        return None
    if re.match(r"^(?:is|has|can|should|allow|enable)[A-Z_]", raw) or f.startswith(("is_", "has_")):
        return False
    if _TENANT_FIELD.match(f):
        return "{seed.tenant_id}"
    if _USER_FIELD.match(f):
        return "{seed.user_id}"
    if idv and record and f in (record + "id", record + "_id"):
        return "{" + idv + "}"
    if f.endswith("id") and (raw.endswith("Id") or raw.endswith("ID") or f.endswith("_id")):
        return 1
    if re.search(r"(?:type|kind|status|mode|level|order|index|position|count|number|quantity)$", f):
        return 1
    return None


def _sample(field: str, hint: str, idv: str = "", record: str = "") -> object:
    h, f = str(hint or "").lower(), str(field or "").lower()
    if "bool" in h:
        return False
    g = _typed_guess(field, hint, idv, record)
    if g is not None:
        return g
    m = re.search(r"=\s*(\d+)", h)
    if m:                                   # enum hint «Type: Checkout = 1, Upsell = 2» → its first member
        return int(m.group(1))
    if re.search(r"\b(?:int|long|decimal|double|float|number)\b", h) or re.search(r"(?:order|index|position|price|amount)$", f):
        return 1
    return "Journey " + str(field)


def part_step(r: dict, idv: str, word: str) -> dict:
    """PURE. The part's create call: the record's saved id in the path, the route's body fields with plain values."""
    segs = _segs(str(r.get("path") or ""))
    segs[-2] = "{" + idv + "}"
    bt = r.get("body_types") if isinstance(r.get("body_types"), dict) else {}
    rec = _singular(str(segs[-3] if len(segs) >= 3 else "")).lower()
    body = {str(f): _sample(str(f), str(bt.get(f) or ""), idv, rec) for f in (r.get("body") or [])[:12]}
    step = {"kind": "api", "id": f"add-{_singular(word)}"[:60], "method": "POST", "path": "/" + "/".join(segs),
            "auth": True, "expect": {"status": [200, 201, 204]}, "setup": "publish_prereq"}
    if body:
        step["body"] = body
    return step


def _fix_prereq(spec: dict, routes: Optional[list]) -> int:
    """Insert each missing part's create call right before the publish call (the publish path's id placeholder)."""
    n = 0
    for _ in range(4):                      # indexes move after an insert: recompute until nothing is missing
        hit = next(iter(_missing_parts(spec, routes or [])), None)
        if not hit:
            break
        j, i, _pr, miss = hit
        segs = _segs(str(j["steps"][i].get("path") or ""))
        k = next((x for x, s in enumerate(segs) if _PH.fullmatch(s)), -1)
        if k < 0:
            break
        idv = _PH.fullmatch(segs[k]).group(1)
        for r, _rule in reversed(miss):
            word = _segs(str(r.get("path") or ""))[-1]
            j["steps"].insert(i, part_step(r, idv, word))
            n += 1
            log.info("journey.publish_prereq_added", journey=str(j.get("id"))[:60], call=f"POST {r.get('path')}"[:120])
    return n


def repair(spec: dict, routes: Optional[list], front_routes: Optional[list],
           route_record: Optional[Callable] = None) -> dict:
    """Deterministic fix-ups for what the repair round left (spec changed in place, also returned): a guessed record
    value becomes the owner's saved one (saved from the owner call whose answer carries it or whose body sends it),
    and a missing publish call is appended to the owner journey when the record's id was saved. Never raises."""
    try:
        _fix_guess(spec, routes, front_routes, route_record)
        _fix_publish(spec, routes)
        _fix_prereq(spec, routes)
    except Exception as e:  # noqa: BLE001 — a fix-up never breaks derivation
        log.warning("journey.publish_repair_failed", error=type(e).__name__)
    return spec


__all__ = ["annotate", "problems", "guessed", "repair", "record_of", "norm", "NOT_PUBLISHED", "GUESSED", "PREREQ", "prereq_on", "prereq_problems", "part_routes", "needed_parts", "part_step"]
