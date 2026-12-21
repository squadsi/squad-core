"""v2/journey/spec.py — journey specs: the model, validation against the code, and
derivation from the request's goals (owner actor + logged-out visitor actor).

A journey is what a real user does to reach the request's goal, end to end:
  {"id", "actor": "owner"|"member"|"visitor", "title",          # member: the seeded end-user (sq-journey-reach-actors)
   "for_each": {"from": "GET /path", "auth": false, "items": "$" | "$.items", "key": "templateKey",
                "label": "displayName", "max": 12},            # optional: one row per item
   "after": "<journey id>",                                     # visitor walks what the owner built
   "steps": [ …step… ]}
Steps (any step may carry "app": "<service>" — a route / page another service of the stack serves itself):
  {"kind": "api", "id", "method", "path", "body": {…}, "auth": true,
   "ui": {"page": "/front/route/{t.key}", "fields": {"bodyField": ["label hint", …]}},
   "expect": {"status": [200, 201]}, "save": {"var": "$.json.path"},
   "rules": "$.errors"}            # server-rule errors (field / rule) live here on a 4xx
  {"kind": "poll", "id", "method": "GET", "path", "until": {"$.status": ["Completed", "Failed"]},
   "expect": {"$.status": ["Completed"]}, "timeout_s": 300}
  {"kind": "ui", "id", "page": "/route/{var}", "fields": {"field": ["hint"]}}     # owner page check
  {"kind": "walk", "id", "start": "/f/{slug}", "goal": ["checkout"], "max_pages": 12}  # visitor browser walk
Placeholders: {seed.tenant_id} {seed.user_id} {seed.product_ids.0} {t.<field>} {<saved var>}.

#3 (UI-settable): every body field listed under ui.fields is sent ONLY when the walk
finds a rendered control for it on ui.page — the journey does exactly what the UI lets
the owner do. A field a server-side rule then demands (4xx naming it) with no control
anywhere on the journey's pages fails the journey ("needs a direct DB/API write the UI
can't do").
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, Optional

KINDS = ("api", "poll", "ui", "walk")
ACTORS = ("owner", "member", "visitor")     # sq-journey-reach-actors: + the seeded member / end-user
_PH = re.compile(r"\{([A-Za-z_][\w.]*)\}")


def interpolate(v: Any, env: dict) -> Any:
    """Replace {a.b.0} placeholders (whole-string placeholders keep the value's type)."""
    if isinstance(v, dict):
        return {k: interpolate(x, env) for k, x in v.items()}
    if isinstance(v, list):
        return [interpolate(x, env) for x in v]
    if not isinstance(v, str):
        return v
    m = _PH.fullmatch(v)
    if m:
        return lookup(env, m.group(1), v)
    return _PH.sub(lambda mm: str(lookup(env, mm.group(1), mm.group(0))), v)


def lookup(env: Any, dotted: str, default: Any = None) -> Any:
    cur = env
    for part in dotted.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return default
    return cur


def jpath(doc: Any, path: str) -> Any:
    """Tiny JSONPath: '$', '$.a.b', '$.a.0.b', '$.items'."""
    if path in ("$", "", None):
        return doc
    path = re.sub(r"\[(\d+)\]", r".\1", str(path)).replace("$..", "$.")    # "$.steps[2].order" → "$.steps.2.order"
    if path.startswith("$["):
        path = "$." + path[2:]
    return lookup(doc, path[2:] if path.startswith("$.") else path, None)


def _route_rx(path: str) -> re.Pattern:
    segs = [s for s in path.split("?")[0].strip("/").split("/") if s]
    return re.compile("^/" + "/".join("[^/]+" if (s.startswith("{") or s.startswith(":")) else re.escape(s.lower())
                                        for s in segs) + "/?$")


def route_exists(method: str, path: str, routes: list) -> bool:
    p = "/" + _PH.sub("1", path.split("?")[0]).strip("/").lower()
    for r in routes or []:
        if str(r.get("method") or "").upper() in (method.upper(), "ANY") and _route_rx(str(r.get("path") or "")).match(p):
            return True
    return False


def page_exists(page: str, front_routes: list) -> bool:
    p = _PH.sub("x", page.split("?")[0]).strip("/")
    for r in front_routes or []:
        rx = "^" + "/".join("[^/]+" if s.startswith(":") else re.escape(s) for s in str(r).strip("/").split("/")) + "(/.*)?$"
        if re.match(rx, p):
            return True
    return not front_routes


def _svc_page_ok(page: str, pages: list) -> bool:
    p = "/" + _PH.sub("x", page.split("?")[0]).strip("/").lower()
    for r in pages or []:
        rx = "^/" + "/".join("[^/]+" if s.startswith("{") else re.escape(s.lower())
                             for s in str(r).strip("/").split("/") if s) + "/?$"
        if re.match(rx, p):
            return True
    return False


def route_record(method: str, path: str, routes: list) -> Optional[dict]:
    """The route entry (with its body / responses hints) a step's METHOD + path hits, else None."""
    p = "/" + _PH.sub("1", str(path or "").split("?")[0]).strip("/").lower()
    for r in routes or []:
        if str(r.get("method") or "").upper() in (str(method or "GET").upper(), "ANY") \
                and _route_rx(str(r.get("path") or "")).match(p):
            return r
    return None


_VERBS = ("GET", "POST", "PUT", "PATCH", "DELETE", "ANY")
OFF_CHANGE = "is not a route of this change"
UI_PAGE_MISMATCH = "no such page sends"
WEAK_EXPECT = "answers the same status for different outcomes"
# sq-e2e-followalong r3 (acmeapp#135, reruns f6/f7): when the change touched only the pages a visitor
# sees, the owner journey is SETUP. f6 built the funnel through the AI generator (no model reachable on the
# local copy → status "Failed"); f7 "created" it with a ui step that only looked for a product picker on an
# untouched admin page, then read $[0] of a funnel list the seed never filled. Setup is plain API data,
# created before it is read; UI controls are checked only on the pages this change touched.
UNSEEDED = "reads an item of a list nothing created"
AI_SETUP = "asks an AI / outside service the local copy cannot reach"
_AI_SEG = re.compile(r"(?i)(?:^|/)(?:ai|llm|gpt|openai|generate[\w-]*|generation[\w-]*)(?:/|$)")
_FIRST_ITEM = re.compile(r"^\$(?:\.[A-Za-z_]\w*)*(?:\[\d+\]|\.\d+(?:\.|$))")
_SEEDED_NOUNS = ("product", "user", "member", "tenant", "academ", "role", "countr", "currenc", "lang", "setting")
_WRITE = ("POST", "PUT", "PATCH")
# sq-e2e r6 (acmeapp#135 rerun f11): the owner's "add a step" call POST /v1/funnels/{funnelId}/steps went out
# with NO body although its action reads one ([FromBody] AddStepCommand command) → HTTP 400 "A non-empty request
# body is required." A write step on a route whose code reads a body ("body" field names, or "body_required" when
# the body type is known but its fields are not) must send one — otherwise the spec goes back for repair.
NO_BODY = "sends no body but the route reads one"


def _empty_body(b: Any) -> bool:
    return b is None or (isinstance(b, (dict, list, str)) and not b)


def body_problem(step: dict, rec: Optional[dict]) -> str:
    """PURE. Why a write step without a body cannot work ('' = fine): the route's code reads a request body."""
    if str(step.get("method") or "GET").upper() not in _WRITE or not _empty_body(step.get("body")) or not rec:
        return ""
    fields = [str(f) for f in rec.get("body") or []]
    if not fields and not rec.get("body_required"):
        return ""
    ty = str(rec.get("body_type") or "")
    what = (f"the fields {', '.join(fields[:12])}" if fields else
            (f"a {ty} object" if ty else "a JSON object"))
    return (f"{NO_BODY} ({(ty + ' ') if ty and fields else ''}{what}) — the server answers 400 without it; send "
            f"\"body\" with {what} (values from body_types, saved ids as {{name}})")


# sq-e2e r7 (acmeapp#135 f13/f14): the owner saved "$.id" / "$.slug" from create calls whose answers carry
# neither ({"id","name","type"} / a bare id), so the next call went to ".../None/..." or the step failed. A route's
# code-derived "answer" (its success answer's fields, or a bare value) bounds what a step can save; a value the step
# sends itself is kept by the walker. Several create routes for one record (POST /v1/funnels,
# /academy-scoped, /from-template) made the owner's setup differ run to run: setup uses the "preferred_create" one.
# Both are repair hints only — a journey is never dropped for them (the walk fails such a step with its reason).
SAVE_NOT_ANSWERED = "saves a field its answer does not carry"
ALT_CREATE = "creates the record through an alternative route"
# sq-e2e r8 (acmeapp#135 f17): POST /v1/funnels/{id}/steps without pageId → its handler generated the step's page
# with an AI model the local copy cannot reach → HTTP 500. A route whose handler calls an AI / outside service lists
# "outbound" and the body field that skips it ("outbound_skip"); a step that does not send that field goes back for
# repair (soft — never dropped; the walker reports such a 5xx as not checkable on the local copy).
OUTBOUND_UNSKIPPED = "reaches an AI / outside service the local copy cannot call"
SOFT = (SAVE_NOT_ANSWERED, ALT_CREATE, OUTBOUND_UNSKIPPED)


def outbound_problem(step: dict, rec: Optional[dict]) -> str:
    """PURE. A call whose handler reaches an AI / outside service (rec["outbound"]) without the body field that skips
    it (rec["outbound_skip"]) ('' = fine / no such field)."""
    skip = str((rec or {}).get("outbound_skip") or "")
    if not (rec or {}).get("outbound") or not skip:
        return ""
    body = step.get("body") if isinstance(step.get("body"), dict) else {}
    if {str(k).lower(): v for k, v in body.items()}.get(skip.lower()) not in (None, "", 0):
        return ""
    via = [str(v) for v in (rec or {}).get("outbound_via") or []]
    return (f"{OUTBOUND_UNSKIPPED} ({rec['outbound']}) — send \"{skip}\" in \"body\" so the handler skips that call"
            + (f"; create that record first with {' or '.join(via)} and save its id from that answer" if via else ""))


def mark_outbound(spec: dict, routes: Optional[list]) -> dict:
    """The api steps whose route reaches an AI / outside service without the skip field carry "outbound" (+
    "outbound_skip") for the walker. Returns spec (changed in place)."""
    for j in (spec or {}).get("journeys") or []:
        for s in j.get("steps") or []:
            if s.get("kind") != "api" or s.get("app"):
                continue
            rec = route_record(str(s.get("method") or "GET"), str(s.get("path") or ""), routes or [])
            if rec and rec.get("outbound") and (outbound_problem(s, rec) or not rec.get("outbound_skip")):
                s["outbound"] = str(rec["outbound"])
                if rec.get("outbound_skip"):
                    s["outbound_skip"] = str(rec["outbound_skip"])
    return spec


def save_problem(step: dict, rec: Optional[dict]) -> str:
    """PURE. Why a step's "save" reads a field the route's answer (rec["answer"], from its code) does not carry and the
    step does not send itself ('' = fine / unknown)."""
    ans = (rec or {}).get("answer")
    if not ans or not isinstance(step.get("save"), dict):
        return ""
    body = step.get("body") if isinstance(step.get("body"), dict) else {}
    sent = {str(k).lower() for k in body}
    bad = []
    for var, pth in step["save"].items():
        p = str(pth or "")
        if not p.startswith("$"):
            continue
        first = re.sub(r"\[\d+\]", "", p[2:] if p.startswith("$.") else "").split(".")[0]
        last = re.sub(r"\[\d+\]", "", p).split(".")[-1]
        if isinstance(ans, str):            # a bare value (e.g. the new id as a number)
            if p != "$" and last.lower() not in sent and str(var).lower() not in sent:
                bad.append(f"{var} from {p}")
        elif isinstance(ans, list) and first and first not in ans and not first.isdigit() \
                and last.lower() not in sent and str(var).lower() not in sent:
            bad.append(f"{var} from {p}")
    if not bad:
        return ""
    shape = (f"answers {ans} — save it with \"$\"" if isinstance(ans, str)
             else f"answers only {', '.join(ans[:15])}")
    return (f"{SAVE_NOT_ANSWERED} ({'; '.join(bad)}): the route {shape}. Save a field it answers, or send the value "
            f"yourself in \"body\" (the walker keeps what you sent), or read it back with a GET whose answer lists it")


def alt_create_problem(step: dict, rec: Optional[dict], changed: Optional[list] = None) -> str:
    """PURE. An owner setup call that creates the record through an alternative create route while a preferred one
    exists (rec["create_alternative_of"]) — unless the change itself touches that route ('' = fine)."""
    alt = str((rec or {}).get("create_alternative_of") or "")
    if not alt:
        return ""
    me = f"{str((rec or {}).get('method') or '').upper()} {(rec or {}).get('path')}"
    if any(str(c).endswith(me) for c in changed or []):
        return ""
    return f"{ALT_CREATE} ({me}) — set the record up with {alt}, the one fixed way to create it (\"preferred_create\")"


def _page_changed(page: str, app: str, changed_pages: list) -> bool:
    key = f"{app}:{page}" if app else page
    pats = [re.sub(r"/:(\w+)", r"/{\1}", str(p)) for p in changed_pages]
    if app:
        pats = [p.split(":", 1)[1] for p in pats if p.startswith(app + ":")]
        key = page
    else:
        pats = [p for p in pats if p.startswith("/")]
    return _svc_page_ok(key, pats)


UNSAVED = "is never saved by an earlier step"
# sq-e2e r5 (acmeapp#135 rerun f9): the model copied the server's route template
# "/v1/funnels/{funnelId:int}/structure" into a step; {funnelId:int} is no {name} placeholder, so the saved
# funnelId was never filled in and the step called the literal braces → 404. Route-template syntax
# ({id:int}, {id:guid}, {id?}, {*rest}, {id=5}) in a step's path / page becomes the plain {id} placeholder.
_ROUTE_PARAM = re.compile(r"\{\*{0,2}([A-Za-z_]\w*)(?::[^{}/]*)?\??(?:=[^{}/]*)?\}")


# sq-e2e r6 (#135 f12): a page written in the front router's syntax ("/f/:slug") is the same placeholder — the
# owner's create step named ui.page "/f/:slug" with the very slug it was about to create; as "{slug}" the
# never-saved-before check sends it back for repair.
_COLON_PARAM = re.compile(r"(?<=/):([A-Za-z_]\w*)\??")


def _plain_params(v: Any, page: bool = False) -> Any:
    if not isinstance(v, str):
        return v
    v = _ROUTE_PARAM.sub(r"{\1}", v)
    return _COLON_PARAM.sub(r"{\1}", v) if page else v


def route_params(spec: dict) -> dict:
    """PURE. Rewrite route-template params ({id:int}, {id?}, {*path}) in every step's path / page / start /
    ui.page and a journey's for_each.from to the plain {id} placeholder the runner fills in."""
    if not isinstance((spec or {}).get("journeys"), list):
        return spec
    js = []
    for j in spec["journeys"]:
        if not isinstance(j, dict):
            js.append(j)
            continue
        steps = []
        for s in j.get("steps") or []:
            if isinstance(s, dict):
                s = {**s, **{k: _plain_params(s[k], page=k != "path") for k in ("path", "page", "start") if k in s}}
                if isinstance(s.get("ui"), dict) and "page" in s["ui"]:
                    s["ui"] = {**s["ui"], "page": _plain_params(s["ui"]["page"], page=True)}
            steps.append(s)
        j = {**j, "steps": steps}
        if isinstance(j.get("for_each"), dict) and "from" in j["for_each"]:
            j["for_each"] = {**j["for_each"], "from": _plain_params(j["for_each"]["from"])}
        js.append(j)
    return {**spec, "journeys": js}


# sq-e2e r9 (acmeapp#135 f22): the owner sent "type": 1 and expected "$.type": [1] back — the server answers the
# enum by name ("CourseOffer"), so a correct create failed. An expectation that only echoes a value the step sends
# itself proves nothing the status does not, and its form (number / name) is the serializer's choice: it is dropped
def drop_echo_expect(spec: dict) -> dict:
    """PURE. Without the "$.<field>": [<the value the body sends in field>] expectations of api steps."""
    if not isinstance((spec or {}).get("journeys"), list):
        return spec
    js = []
    for j in spec["journeys"]:
        steps = []
        for s in (j.get("steps") or []) if isinstance(j, dict) else []:
            body, exp = s.get("body"), s.get("expect")
            if isinstance(s, dict) and isinstance(body, dict) and isinstance(exp, dict):
                low = {str(k).lower(): v for k, v in body.items()}
                keep = {}
                for k, v in exp.items():
                    f = str(k)[2:].lower() if str(k).startswith("$.") else ""
                    vals = v if isinstance(v, list) else [v]
                    if f and "." not in f and f in low and vals and all(str(x) == str(low[f]) for x in vals):
                        continue
                    keep[k] = v
                if len(keep) != len(exp):
                    s = {**s, "expect": keep}
            steps.append(s)
        js.append({**j, "steps": steps} if isinstance(j, dict) else j)
    return {**spec, "journeys": js}


def unsaved_problems(spec: dict) -> list:
    """PURE. A {name} placeholder a step uses must be {seed.…}, {t.…} or a value an earlier step of the
    journey (or of the journey it runs "after") saved — #135 f8: the visitor opened
    "/f/{funnelSlug}/{thankYouOrder}" with the braces still in the URL because the owner never saved them."""
    errs: list = []
    saved: dict = {}
    for j in (spec or {}).get("journeys") or []:
        jid = str(j.get("id") or "")
        have = {"seed", "t"} | set(saved.get(str(j.get("after") or ""), set()))
        for s in j.get("steps") or []:
            used = [s.get(k) for k in ("path", "page", "start", "body")] + [(s.get("ui") or {}).get("page")
                                                                          if isinstance(s.get("ui"), dict) else None]
            names = {m.group(1) for u in used if u for m in _PH.finditer(json.dumps(u, ensure_ascii=False))}
            for n in sorted(names):
                if n.split(".")[0] not in have:
                    errs.append(f"{jid}/{s.get('id')}: {{{n}}} {UNSAVED} — save it from the answer that returns it "
                                f"(e.g. \"save\": {{\"{n.split('.')[0]}\": \"$.<field>\"}}; an item of a list is \"$.0.<field>\")")
            have |= set((s.get("save") or {}).keys())
        saved[jid] = have
    return errs


def setup_as_api(spec: dict, changed_pages: Optional[list]) -> dict:
    """PURE. With the pages this change touched known: an owner API step whose ui.page the change did not
    touch is sent as plain API setup (its body as written, no UI-control check), and a ui step with
    "fields" on an untouched page is dropped (it can only fail for reasons the change has nothing to do
    with). Unknown changed pages → the spec unchanged."""
    if not changed_pages or not isinstance((spec or {}).get("journeys"), list):
        return spec
    js = []
    for j in spec["journeys"]:
        steps = []
        for s in j.get("steps") or []:
            k, app = s.get("kind"), str(s.get("app") or "")
            if k == "ui" and s.get("fields") and not _page_changed(str(s.get("page") or ""), app, changed_pages):
                continue
            if k == "api" and isinstance(s.get("ui"), dict) and s["ui"].get("page") \
                    and not _page_changed(str(s["ui"]["page"]), app, changed_pages):
                s = {kk: vv for kk, vv in s.items() if kk != "ui"}
            steps.append(s)
        js.append({**j, "steps": steps})
    return {**spec, "journeys": js}
API_ONLY_RULE = ("- \"ui_scope\": \"api_only\" means THIS CHANGE TOUCHES NO PAGE OR SCREEN (a back-end / agent-only "
                 "change): every journey is API-only — \"api\" and \"poll\" steps only, never a \"ui\" or \"walk\" step "
                 "and no \"ui\" block on an api step. Prove each goal and RULE with the API answer (\"status\" plus "
                 "\"$.<field>\" it carries).\n"
                 "- \"ui_pages_allowed\" lists the ONLY pages a \"ui\" step / an api step's \"ui.page\" may use (pages this "
                 "change touches, or pages whose code calls a changed route) — anything else is proven by its API call.\n")


def ui_scope(spec: dict, allowed: Optional[list], *, walks: Optional[bool] = None) -> dict:
    """PURE. allowed = the pages a ui step may open (None = unknown → the spec unchanged; [] = API-only).
    A ui step on any other page is dropped, an api step's ui block on another page is dropped (the call is kept as
    plain API), a walk step is dropped when walks is False (default: walks only when some page is allowed), and a
    journey left with no step is dropped."""
    if allowed is None or not isinstance((spec or {}).get("journeys"), list):
        return spec
    allowed = [str(p) for p in allowed]
    walks = bool(allowed) if walks is None else walks

    def ok(page: str, app: str) -> bool:
        return bool(allowed) and _page_changed(page, app, allowed)
    js = []
    for j in spec["journeys"]:
        if not isinstance(j, dict):
            continue
        steps = []
        for s in j.get("steps") or []:
            if not isinstance(s, dict):
                continue
            k, app = s.get("kind"), str(s.get("app") or "")
            if k == "ui" and not ok(str(s.get("page") or ""), app):
                continue
            if k == "walk" and not walks:
                continue
            if k == "api" and isinstance(s.get("ui"), dict) and not ok(str(s["ui"].get("page") or ""), app):
                s = {kk: vv for kk, vv in s.items() if kk != "ui"}
            steps.append(s)
        if steps:
            js.append({**j, "steps": steps})
    return {**spec, "journeys": js}


def setup_problems(spec: dict, changed_routes: Optional[list] = None) -> list:
    """PURE. Setup that cannot work on a local copy seeded with only a tenant, its owner / member and
    products: reading an item of another list before any write created one, and a step on an AI /
    generation route the change is not about (outbound is blocked)."""
    errs: list = []
    ch = [p for _, ps in _changed_by_app(changed_routes).items() for _, p in ps]
    wrote = False
    for j in (spec or {}).get("journeys") or []:
        jid = str(j.get("id") or "")
        for s in j.get("steps") or []:
            if s.get("kind") not in ("api", "poll"):
                continue
            meth, path = str(s.get("method") or "GET").upper(), str(s.get("path") or "")
            if _AI_SEG.search(path.split("?")[0]) and not any(
                    route_exists(meth, path, [{"method": "ANY", "path": p}]) for p in ch):
                errs.append(f"{jid}/{s.get('id')}: {meth} {path} {AI_SETUP} (outbound is blocked) — create the "
                            f"data with the plain create / add routes the owner's pages send")
            if meth in _WRITE:
                wrote = True
                continue
            low = path.lower()
            if not wrote and not any(n in low for n in _SEEDED_NOUNS) and any(
                    _FIRST_ITEM.match(str(v)) for v in (s.get("save") or {}).values()):
                errs.append(f"{jid}/{s.get('id')}: GET {path} {UNSEEDED} — the seed holds only the tenant, its "
                            f"owner / member and products; create the record first (the write route) and save "
                            f"its id from that answer")
    return errs


def _changed_by_app(changed_routes: Optional[list]) -> dict:
    """{"" (the back) | service: [(METHOD, path)]} from changed_routes strings."""
    out: dict = {}
    for x in changed_routes or []:
        parts = str(x).split()
        if len(parts) >= 2 and parts[0].upper() in _VERBS:
            out.setdefault("", []).append((parts[0].upper(), parts[1]))
        elif len(parts) >= 3 and parts[1].upper() in _VERBS:
            out.setdefault(parts[0], []).append((parts[1].upper(), parts[2]))
    return out


def _is_setup(steps: list, i: int) -> bool:
    """A setup call: a read (GET), or a call whose saved value a later step of the journey uses."""
    s = steps[i]
    if str(s.get("method") or "GET").upper() == "GET":
        return True
    later = json.dumps(steps[i + 1:], ensure_ascii=False)
    return any("{" + str(v) + "}" in later or "{" + str(v) + "." in later for v in (s.get("save") or {}))


def weak_expect(step: dict, rec: Optional[dict]) -> str:
    """PURE. Why the step's expectation cannot tell the intended branch apart ('' = fine): the route's
    code answers the expected status for 2+ different outcomes and the step checks only the status."""
    resp = (rec or {}).get("responses") or []
    if not resp:
        return ""
    exp = step.get("expect") or {}
    if any(str(k).lstrip("!").startswith("$") for k in exp):
        return ""
    sts = exp.get("status")
    sts = [int(x) for x in (sts if isinstance(sts, list) else [sts]) if str(x).isdigit()] if sts else \
        sorted({int(r.get("status") or 0) for r in resp if 200 <= int(r.get("status") or 0) < 300})
    for st in sts:
        rows = [r for r in resp if int(r.get("status") or 0) == st]
        outcomes = {str(r.get("says") or "") for r in rows}
        if len(rows) >= 2 and len(outcomes) >= 2:
            fields = [str(r.get("field")) for r in rows if r.get("field")]
            f = max(set(fields), key=fields.count) if fields else "message"
            says = [o for o in outcomes if o][:4]
            return (f"{WEAK_EXPECT}: HTTP {st} = " + " / ".join(repr(o) if o else "(another answer)" for o in sorted(outcomes))
                    + f" — add \"$.{f}\": [\"<the text of the branch you test>\"] to expect (or \"!$.{f}\": "
                    + json.dumps(says, ensure_ascii=False) + " for the branch that says none of them)")
    return ""


def validate(spec: dict, *, routes: Optional[list] = None, front_routes: Optional[list] = None,
             services: Optional[dict] = None, actors: tuple = ACTORS, changed_routes: Optional[list] = None,
             strict: bool = True, body_rule: bool = True) -> list:
    """PURE. Problems with a journey spec (empty = runnable). API paths must exist on the
    back's current routes; pages must be front routes. A step with "app": "<service>" is checked
    against THAT service's routes / own pages (services = {name: {"routes", "pages"}}).
    sq-e2e-followalong (run-to-run variance): a call on a SERVICE route that changed_routes does not
    list for that service is rejected unless it is a setup call (a GET, or its saved value is used
    later); an API step whose route's code answers the expected status for different outcomes must
    also check the answer ("$.<field>"). With body_rule: a POST / PUT / PATCH step
    with no body on a route whose code reads one is rejected (NO_BODY)."""
    errs: list = []
    ch = _changed_by_app(changed_routes) if strict else {}
    js = (spec or {}).get("journeys")
    if not isinstance(js, list) or not js:
        return ["no journeys"]
    ids = set()
    for j in js:
        jid = str(j.get("id") or "")
        if not jid or jid in ids:
            errs.append(f"journey id missing or duplicate: {jid!r}")
        ids.add(jid)
        if j.get("actor") not in actors:
            errs.append(f"{jid}: actor must be {'|'.join(actors)}")
        fe = j.get("for_each")
        if fe:
            m = re.match(r"^(GET)\s+(\S+)$", str(fe.get("from") or ""))
            if not m:
                errs.append(f"{jid}: for_each.from must be 'GET /path'")
            elif routes is not None and not route_exists("GET", m.group(2), routes):
                errs.append(f"{jid}: for_each source GET {m.group(2)} is not a route of the back")
        steps = j.get("steps") or []
        for si, s in enumerate(steps):
            k = s.get("kind")
            if k not in KINDS:
                errs.append(f"{jid}/{s.get('id')}: unknown step kind {k!r}")
                continue
            app = str(s.get("app") or "")
            if app:
                sv = (services or {}).get(app)
                if sv is None:
                    errs.append(f"{jid}/{s.get('id')}: app {app!r} is not a service of the local stack")
                    continue
                if k in ("api", "poll") and not route_exists(str(s.get("method") or "GET"), str(s.get("path") or ""),
                                                             sv.get("routes") or []):
                    errs.append(f"{jid}/{s.get('id')}: {s.get('method')} {s.get('path')} is not a route of {app}")
                if k in ("ui", "walk"):
                    page = str(s.get("page") or s.get("start") or "")
                    if not _svc_page_ok(page, sv.get("pages") or []):
                        errs.append(f"{jid}/{s.get('id')}: page {page} is not a page {app} serves itself")
                if k == "api" and s.get("ui"):
                    errs.append(f"{jid}/{s.get('id')}: ui.fields on a service call — use a separate ui step")
                if k == "api" and ch.get(app) and not _is_setup(steps, si) and not any(
                        str(s.get("method") or "GET").upper() in (m, "ANY") and route_exists(m, str(s.get("path") or ""), [{"method": m, "path": p}])
                        for m, p in ch[app]):
                    errs.append(f"{jid}/{s.get('id')}: {app} {s.get('method')} {s.get('path')} {OFF_CHANGE} "
                                f"(changed_routes for {app}: {', '.join(m + ' ' + p for m, p in ch[app][:6])}) — drop the step "
                                f"or call one of those")
                if k == "api" and strict:
                    srec = route_record(str(s.get("method") or "GET"), str(s.get("path") or ""), sv.get("routes") or [])
                    w = weak_expect(s, srec)
                    if w:
                        errs.append(f"{jid}/{s.get('id')}: {app} {s.get('method')} {s.get('path')} {w}")
                    b = body_problem(s, srec) if body_rule else ""
                    if b:
                        errs.append(f"{jid}/{s.get('id')}: {app} {s.get('method')} {s.get('path')} {b}")
                    for b in (save_problem(s, srec), alt_create_problem(s, srec, changed_routes), outbound_problem(s, srec)):
                        if b:
                            errs.append(f"{jid}/{s.get('id')}: {app} {s.get('method')} {s.get('path')} {b}")
                continue
            if k in ("api", "poll"):
                if routes is not None and not route_exists(str(s.get("method") or "GET"), str(s.get("path") or ""), routes):
                    errs.append(f"{jid}/{s.get('id')}: {s.get('method')} {s.get('path')} is not a route of the back")
                elif k == "api" and routes is not None and strict:
                    rec = route_record(str(s.get("method") or "GET"), str(s.get("path") or ""), routes)
                    w = weak_expect(s, rec)
                    if w:
                        errs.append(f"{jid}/{s.get('id')}: {s.get('method')} {s.get('path')} {w}")
                    b = body_problem(s, rec) if body_rule else ""
                    if b:
                        errs.append(f"{jid}/{s.get('id')}: {s.get('method')} {s.get('path')} {b}")
                    for b in (save_problem(s, rec), alt_create_problem(s, rec, changed_routes), outbound_problem(s, rec)):
                        if b:
                            errs.append(f"{jid}/{s.get('id')}: {s.get('method')} {s.get('path')} {b}")
                    up = (s.get("ui") or {}).get("page") if isinstance(s.get("ui"), dict) else None
                    if up and rec is not None and isinstance(rec.get("ui_pages"), list) \
                            and not any(_svc_page_ok(str(up), [re.sub(r"/:(\w+)", r"/{\1}", str(pg))]) for pg in rec["ui_pages"]):
                        errs.append(f"{jid}/{s.get('id')}: {UI_PAGE_MISMATCH} {s.get('method')} {s.get('path')} from "
                                    f"{up} — " + (f"the pages that do: {', '.join(rec['ui_pages'][:6])}" if rec["ui_pages"]
                                                  else "no page of the front sends it; use the route the owner's page "
                                                       "really calls (a route that lists ui_pages)"))
            if k == "ui" or (k == "api" and s.get("ui")):
                page = (s.get("ui") or {}).get("page") if k == "api" else s.get("page")
                if k == "ui" and s.get("front_not_built"):
                    continue        # sq-draft r5: a screen of an app the local copy does not build
                if page and front_routes is not None and not page_exists(page, front_routes):
                    errs.append(f"{jid}/{s.get('id')}: page {page} is not a route of the front")
            if k == "walk" and not s.get("start"):
                errs.append(f"{jid}/{s.get('id')}: walk needs a start page")
        if j.get("after") and j["after"] not in ids:
            errs.append(f"{jid}: after={j['after']} must name an earlier journey")
    return errs


# ── derivation from the request's goals ─────────────────────────────────────
SYSTEM = """You turn a software request into END-TO-END USER JOURNEYS that prove the requested outcome works for real users on a local copy of the product (synthetic data, no production).

Pick the ACTOR each journey's request implies: the OWNER (logged in as the seeded tenant owner, using the admin UI), a MEMBER (when "member" is given: logged in as the seeded end-user of the tenant — e.g. a student / trainee / customer — for anything only such a user can do or see) and a logged-out VISITOR (public pages, login / signup pages, what the owner's work produces publicly). Never make the owner do an end-user-only action. Each journey goes all the way to the goal the request names (e.g. built, published, visible publicly, a lead captured, checkout reached) — never stop at "the API returned 200".

Rules:
- Use ONLY the API routes and front pages listed (exact method + path). Placeholders: {seed.tenant_id}, {seed.user_id} (the owner), {seed.member_user_id} (the member), {seed.product_ids.0}, {seed.product_ids.1}, {t.<field>} (current for_each item), and variables you saved earlier with "save".
- OTHER SERVICES of the stack ("services": {name: {"api_routes", "pages"}}) serve their own API and pages (an SSO / identity service, a server-rendered back-end page …). A step that calls such a route or opens such a page carries "app": "<service name>" and uses that service's own paths. "changed_pages" lists the pages THIS change touched (service pages as "<service>:/path") — prove the request on those pages. "changed_routes" lists the API routes THIS change is about (named in the request, or served from the changed files; a service's as "<service> METHOD /path") — the API steps that prove the request call THESE routes (with "app" for a service), never a neighbouring route of another flow.
- When the request concerns a catalogue/list (templates, plans, types…), iterate it with for_each over its GET route so EVERY item gets its own row.
- Model owner actions as the API calls the UI makes. For every body field the owner must choose in the UI (product, dates, links, files…) list it under ui.fields with 1-3 visible label hints (copy them from ui_labels — the texts the UI really shows — plus an English word) and ui.page = the front page where the owner does it. The runner sends a field only if that page renders a control for it.
- A "ui" step only sees a page as it first renders (it does not type or submit): a state that appears only AFTER a submit (an OTP / code field, an error or "sent" message) is proven by the API call that submit makes (from changed_routes, with "app" for a service) — expect its status and, when the request names the message, "$.<field>": ["<text>"] in "expect" (e.g. {"status": [200], "$.message": ["User Suspended"]}).
- An API route may list "body": the request body's field names exactly as the server reads them (from its code) — send those names, never invented ones (e.g. "loginName", not "email", when that is what is listed). A POST / PUT / PATCH route that lists "body" or "body_required": true ALWAYS gets a "body" (the server answers 400 "A non-empty request body is required" without one) — fill the fields the step needs (e.g. the step's type and order for an "add step" call).
- A route may list "query": the query-string parameters its code reads (e.g. "courseId") — ALWAYS send each one in the path (e.g. "GET /v1/extend-prices?courseId={seed.product_ids.0}"), with a seeded or saved value; without it the route answers for nothing (an empty list).
- The seed may list "owner_access": the access gates the seeded owner PASSES (its company is in the allow-list, it holds the permissions). Prove the allowed path with the owner; prove a refusal with the member (or a visitor) — never expect the seeded owner to be refused by a gate "owner_access" says it passes.
- The seed may list "linked": priced records already linked to a seeded product (e.g. an extension package of product 501) — a journey about such records reads them for THAT product id.
- A route may list "body_types": the VALUE each body field takes, from the code (e.g. "type": "enum FunnelType — send the number: CourseOffer=1, LeadMagnet=2", "productType": "integer") — send exactly such a value (the number for an enum that says "send the number"), never a made-up string like "course_offer".
- A write route may list "ui_pages": the front pages whose code really sends that call. An owner action uses a route the owner's page really calls, with ui.page = one of its ui_pages; a route with "ui_pages": [] is not sent by any page — never model an owner action with it.
- A route may list "answer": the fields its success answer carries (from its code), or "a bare <type>" when it answers just a value (e.g. the new record's id). "save" ONLY what the answer carries ("$.id"; "$" for a bare value). A value the answer does not carry but you send yourself (e.g. a "slug" you choose for the record) — send it in "body" and save it from "$.<that field>": the walker keeps the value you sent. Anything else: read it back with a GET whose "answer" lists it.
- A route may list "requires": the conditions its code enforces (the messages it throws, e.g. "siteId is required when pageId is not provided.") — make the body satisfy each one (send siteId, from {seed.site_id} when the seed lists such a row).
- A route may list "outbound": its code calls an AI / outside service the local copy cannot reach (no outbound network), and "outbound_skip": the body field that makes it skip that call (e.g. "pageId" — link an existing page instead of generating one). ALWAYS send that field with a real value: create the record first with a route from "outbound_via" (plain create, e.g. POST /websites/webpage with {seed.site_id}) and save its id from that answer. A route with "outbound" and no "outbound_skip" cannot work on the local copy — use it only when the request is about it.
- Write every journey "title" in the reader's language as product text: Modern Standard Arabic (فصحى) when ui_language is "ar" — never a dialect or a transliterated English word.
- When several POST routes create the same kind of record, one is marked "preferred_create": true and the others "create_alternative_of": "<that route>". Owner SETUP creates such a record ONLY through the preferred route (one fixed way, every run); use an alternative only when the request is about that route itself.
- A route may list "tenant_field": always send {seed.tenant_id} in it (the server finds the tenant / its membership from it).
- A route may list "responses": the statuses and messages its CODE returns (e.g. {"status": 404, "says": "Not Found", "field": "message"}, {"status": 200, "says": "User Suspended", "field": "message"}) — expect exactly those for the case you test; a text the UI shows (a translation of the answer) is never in the API answer. When the code answers the SAME status for different outcomes (e.g. 200 "User Suspended" and 200 for the OTP step), "status" alone proves nothing: also expect the answer of the branch you test ("$.<field>": ["<says>"]), or "!$.<field>": [<the other branches' texts>] for a branch whose answer carries none of them.
- Call a service route ONLY when changed_routes lists it for that service, or as a setup read (GET) / a call whose saved value a later step uses — never a route of a neighbouring flow (e.g. another login / OTP flow of the same service).
- After a 4xx, server-rule errors usually live in a list (e.g. "$.errors"); set "rules" to that JSON path on publish/validate steps.
- The visitor journey uses a "walk" step from the public URL the owner journey produced, with goal markers like "checkout", "thank-you", "lead".
- A page the local copy can reach only AFTER something it cannot complete (a real payment, an e-mail link, an external login) is checked by opening it DIRECTLY with a "ui" step on the front route that renders it (e.g. "/f/{slug}/{order}" for a later step of a funnel, with the saved slug and the step's order), its "fields" = the control the request adds with its visible label — never by walking through the payment.
- Goals that start with "RULE BR-n" are BUSINESS RULES the result must obey. Prove each one with at least one step whose id starts with that rule id (e.g. "BR-2-reject-pricier-downsell"): for a rule that must REFUSE something, set the data up through the owner's API so it breaks the rule and expect the 4xx the product must answer (e.g. {"status": [400, 409, 422]}) — or, when the rule's decision is to warn, expect success and a warning in the response; for a rule that must ALLOW something, expect success. Use a separate owner journey for rule checks when they would spoil the main journey's data. A rule's "ui" step ALWAYS lists in "fields" the control(s) the rule is about, keyed by the visible label the change adds ("added_labels", e.g. {"<label>": []}) — a ui step with no fields proves nothing.
- The seed holds ONLY what "seed" lists (tenant, owner, member, products, and the tenant's website / settings rows when "satellites" is listed). Anything else a journey needs (a funnel, a page, a course…) the owner journey CREATES first with the write routes and saves its id from that answer — never read item [0] of a list the seed never filled.
- The local copy has no outbound network (no AI model, payment, e-mail provider): build data with the plain create / add routes, never with an AI / "generate" route, unless the request is about that route.
- A route may list "publishes": true — it publishes its record (with "publish_query" to add to its path, e.g. "?publish=true", or "publish_body" to send). When a visitor journey opens a record's public page (e.g. "/f/{slug}"), the owner journey ALWAYS calls that record's publish route after the record is complete (its steps / parts added) — an unpublished record shows the visitor only a "not published" notice. Its "publish_requires" lists the rules the code checks before it publishes ("<record types>: <rule>"; a type not named has only the general rules) — set the record up so it meets every rule for its type: pick the record type whose rules the journey can meet, and add the parts they demand.
- A value a public page address reads from the record (a step's order, a page's id …) is NEVER guessed or written as a fixed number: save it in the owner journey from the answer of the call that made it (e.g. "save": {"order": "$.order"} on the add-step call, or the value it sent in "body") and use the saved {name} in the visitor's page.
- When "changed_pages" are only pages a visitor sees, the owner's steps are setup: plain API calls; prove the request with "ui" steps on the changed pages (their "fields" = the controls the change adds).
- Max 5 journeys, max 12 steps each. JSON only.

Return {"journeys": [ ... ]} using exactly this step vocabulary:
{"kind":"api","id","method","path","body","auth":true,"ui":{"page","fields":{"field":["hint"]}},"expect":{"status":[200],"$.field":["value"]},"save":{"var":"$.path"},"rules":"$.errors"}
{"kind":"poll","id","method":"GET","path","until":{"$.status":["Done","Failed"]},"expect":{"$.status":["Done"]},"timeout_s":300}
{"kind":"ui","id","page","fields":{"field":["hint"]}}
{"kind":"walk","id","start":"/public/{slug}","goal":["checkout"],"max_pages":12}
Any step may carry "app":"<service name>" (a route / page of that service, not of the main front / back).
Journey: {"id","actor":"owner|member|visitor","title","for_each":{"from":"GET /path","auth":false,"items":"$","key":"<id field>","label":"<name field>","max":12},"after":"<owner journey id, for the visitor>","steps":[...]}"""


def _keywords(text: str) -> set:
    words = {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z]{3,}", text or "")}
    return {w.rstrip("s") for w in words} - {"that", "with", "this", "from", "have", "should", "when", "each",
                                              "every", "page", "user", "able", "will", "into", "also", "they"}


def relevant_routes(routes: list, goals_text: str, touched_paths: Optional[list] = None, limit: int = 120,
                    keep: tuple = ()) -> list:
    kw = _keywords(goals_text) | {w for p in touched_paths or [] for w in _keywords(p)}

    def score(r):
        segs = {s.lower().rstrip("s") for s in re.split(r"[/\-_{}]", str(r.get("path") or "")) if len(s) > 2}
        return len(segs & kw) + sum(1 for k in kw if k in str(r.get("path") or "").lower()) * 0.3
    ranked = sorted((r for r in routes or [] if score(r) > 0), key=lambda r: (-score(r), str(r.get("path"))))
    return [{"method": r.get("method"), "path": r.get("path"),
             **{k: r[k] for k in ("body", "body_required", "body_type", "body_types", "tenant_field", "responses", "ui_pages", "query",
                                    "answer", "preferred_create", "create_alternative_of", "requires", "outbound",
                                    "outbound_skip", "outbound_via", "publishes", "publish_query", "publish_body",
                                    "publish_requires")
                + tuple(keep) if r.get(k)}} for r in ranked[:limit]]


def with_via(rr: list, routes: list) -> list:
    """PURE. rr + the "outbound_via" create routes it names that the keyword ranking left out (sq-e2e r8)."""
    have = {f"{str(r.get('method') or '').upper()} {r.get('path')}" for r in rr}
    for v in [v for r in rr for v in r.get("outbound_via") or []]:
        if v in have:
            continue
        rec = next((r for r in routes or [] if f"{str(r.get('method') or '').upper()} {r.get('path')}" == v), None)
        if rec:
            rr = rr + [{"method": rec.get("method"), "path": rec.get("path"),
                        **{k: rec[k] for k in ("body", "body_required", "body_type", "body_types", "tenant_field",
                                               "answer", "requires") if rec.get(k)}}]
            have.add(v)
    return rr


def relevant_pages(front_routes: list, goals_text: str, limit: int = 60) -> list:
    kw = _keywords(goals_text)
    hits = [p for p in front_routes or [] if any(k in str(p).lower() for k in kw)]
    return (hits + [p for p in front_routes or [] if p in ("", "f/:slug")])[:limit]


def derive(goals: list, request_text: str, recipe: dict, routes: list, *, touched_paths: Optional[list] = None,
           seed_summary: Optional[dict] = None, call: Optional[Callable] = None, llm: Optional[Callable] = None,
           labels: Optional[dict] = None, services: Optional[dict] = None, changed_pages: Optional[list] = None,
           member: Optional[dict] = None, changed_routes: Optional[list] = None, strict: bool = True,
           setup_rules: bool = True, plain_params: bool = True, body_rule: bool = True,
           publish_rule: Optional[bool] = None, added_labels: Optional[list] = None,
           unbuilt_fronts: Optional[list] = None, ui_pages: Optional[list] = None,
           failures: Optional[list] = None) -> dict:
    """failures: the calls a previous walk of Squad's own journeys failed on because the
    test setup was incomplete — the model is told to build what the code's rule needs first.
    ui_pages: the pages a ui step may open — [] = the change touches no page (API-only, no
    visitor walk); None = unknown (as before).
    LLM proposes the journeys from the request's goals; validate() keeps only what
    exists in the code; one repair round with the problems. Returns {"journeys", "problems",
    "source": "llm"}; {"journeys": [], "problems": [...]} when nothing valid came back."""
    text = request_text + "\n" + "\n".join(str(g) for g in goals or [])
    rr = with_via(relevant_routes(routes, text, touched_paths), routes)
    pages = relevant_pages(((recipe.get("front") or {}).get("routes") or []), text)
    svc_view = {n: {"api_routes": relevant_routes(sv.get("routes") or [], text, touched_paths, limit=40)
                    or [{"method": r.get("method"), "path": r.get("path"),
                         **{k: r[k] for k in ("body", "body_required", "body_type", "body_types", "tenant_field",
                                              "responses", "ui_pages", "answer", "preferred_create",
                                              "create_alternative_of", "requires") if r.get(k)}}
                        for r in (sv.get("routes") or [])[:40]],
                    "pages": [str(p) for p in (sv.get("pages") or [])][:30]}
                for n, sv in (services or {}).items()}
    actors = ACTORS if member is not None else ("owner", "visitor")
    extra = {k: v for k, v in (("services", svc_view), ("changed_pages", [str(p) for p in changed_pages or []][:12]),
                                 ("changed_routes", [str(p) for p in changed_routes or []][:20]),
                                 ("member", member),
                                 ("added_labels", [f"{x.get('lang')}: {x.get('text')}" for x in added_labels or []][:16]),
                                 ("unbuilt_fronts", [f"{u.get('repo')} ({u.get('kind')})" for u in unbuilt_fronts or []][:4]))
             if v}
    if ui_pages is not None:
        extra["ui_scope"] = "api_only" if not ui_pages else "listed_pages_only"
        if ui_pages:
            extra["ui_pages_allowed"] = [str(p) for p in ui_pages][:16]
    user = json.dumps({"request": request_text[:4000], "goals": [str(g)[:400] for g in goals or []][:28],
                       "api_routes": rr, "front_pages": ["/" + p for p in pages], **extra,
                       "seed": seed_summary or {"tenant_id": 7, "user_id": 11, "product_ids": [501, 502],
                                                "products": "two products with paid prices (49, 199)"},
                       "ui_labels": dict(list((labels or {}).items())[:160]),
                       "ui_language": "ar"}, ensure_ascii=False)
    if failures:
        user += ("\n\nA previous walk of these journeys failed on Squad's OWN test setup — the record did not meet a "
                 "rule the code checks before that call (it is not a bug of the change). Write the journeys again and "
                 "build, BEFORE that call, everything the rule needs (e.g. add the record's part with its create route "
                 "and the saved id):\n" + "\n".join(f"- {str(f)[:300]}" for f in failures[:6]))
    if llm is None:
        from initiatives import plan as pl  # noqa: PLC0415

        def llm(system, u):
            return pl.llm_json(system, u, call=call) or {}
    from v2.journey import publish as _pub  # noqa: PLC0415 — sq-e2e r9: publish before the visit, no guessed order
    pub = True if publish_rule is None else bool(publish_rule)
    preq = pub and True
    fronts = (recipe.get("front") or {}).get("routes")
    from v2.journey import route_scope as _rscope  # noqa: PLC0415 — journey-changed-scope
    from v2.journey import rule_ui as _rui  # noqa: PLC0415 — sq-e2e r14: a rule's ui step names a control
    rui = _rui.enabled()

    system = SYSTEM
    if unbuilt_fronts or (isinstance(seed_summary, dict) and seed_summary.get("member_records")):
        from v2.journey import prestack as _pre  # noqa: PLC0415 — sq-draft r5
        system = SYSTEM.replace("- Max 5 journeys", _pre.RULE + "- Max 5 journeys", 1)
    if ui_pages is not None:
        system = system.replace("- Max 5 journeys", API_ONLY_RULE + "- Max 5 journeys", 1)

    def _norm(o: dict) -> dict:
        if unbuilt_fronts:
            from v2.journey import prestack as _pre  # noqa: PLC0415 — sq-draft r5: member screens of an unbuilt app
            o = _pre.mark_unbuilt(o, unbuilt_fronts)
        o = route_params(o) if plain_params else o
        o = drop_echo_expect(o)
        o = _rui.fill(o, added_labels or [], goals, page_ok=(lambda pg, ap: _page_changed(pg, ap, changed_pages))
                      if changed_pages else None) if rui else o
        o = setup_as_api(o, changed_pages) if setup_rules else o
        return ui_scope(o, ui_pages) if ui_pages is not None else o

    def _check(o: dict) -> list:
        return validate(o, routes=routes, front_routes=fronts, services=services,
                        actors=actors, changed_routes=changed_routes, strict=strict, body_rule=body_rule) \
            + (setup_problems(o, changed_routes) + unsaved_problems(o) if setup_rules and o.get("journeys") else []) \
            + (_pub.problems(o, routes) + _pub.guessed(o, fronts) if pub and o.get("journeys") else []) \
            + (_pub.prereq_problems(o, routes) if preq and o.get("journeys") else []) \
            + (_rui.problems(o, added_labels) if rui and o.get("journeys") else []) \
            + (_rscope.derive_problems(o, changed_routes) if strict and o.get("journeys") else [])   # changed scope

    out = _norm(llm(system, user) or {})
    probs = _check(out)
    if probs and out.get("journeys"):
        out = llm(system, user + "\n\nYour previous answer had these problems — fix them and answer again:\n"
                  + "\n".join(probs[:20]) + "\nPrevious answer:\n" + json.dumps(out, ensure_ascii=False)[:6000]) or {}
        out = _norm(out)
        probs = _check(out)
    js = out.get("journeys") if isinstance(out.get("journeys"), list) else []
    if probs and any(OFF_CHANGE in p for p in probs):
        # still a neighbouring-flow call after the repair round: drop THAT step, keep the journey
        off = {tuple(p.split(":")[0].split("/", 1)) for p in probs if OFF_CHANGE in p}
        js = [{**j, "steps": [s for s in j.get("steps") or [] if (str(j.get("id")), str(s.get("id"))) not in off]}
              for j in js]
        out = {**out, "journeys": js}
        probs = _check(out)
    if probs and any(UI_PAGE_MISMATCH in p for p in probs):
        # still an owner action on a page that does not send that call after the repair round: keep the call
        # as a plain API step (its body is sent as written) instead of dropping the whole journey
        noui = {tuple(p.split(":")[0].split("/", 1)) for p in probs if UI_PAGE_MISMATCH in p}
        js = [{**j, "steps": [({k: v for k, v in s.items() if k != "ui"} if (str(j.get("id")), str(s.get("id"))) in noui
                               else s) for s in j.get("steps") or []]} for j in js]
        out = {**out, "journeys": js}
        probs = _check(out)
    if setup_rules and probs and any(UNSAVED in p for p in probs):
        # sq-e2e r6 (#135 f12): still a not-yet-saved placeholder after the repair round — when it sits in an owner
        # call's ui.page (the form page named after the record the call creates), the call is kept as plain API
        bad_ui = {tuple(p.split(":")[0].split("/", 1)) for p in probs if UNSAVED in p}
        js = [{**j, "steps": [({k: v for k, v in s.items() if k != "ui"}
                               if (str(j.get("id")), str(s.get("id"))) in bad_ui and s.get("kind") == "api"
                               and isinstance(s.get("ui"), dict) else s) for s in j.get("steps") or []]} for j in js]
        out = {**out, "journeys": js}
        probs = _check(out)
    if pub and probs and any(_pub.NOT_PUBLISHED in p or _pub.GUESSED in p or (preq and _pub.PREREQ in p)
                             for p in probs):
        # sq-e2e r9 (#135 f20): still no publish call / a guessed record value after the repair round — append the
        # publish call (record id saved) and use the owner's saved value (saved from the answer that carries it)
        out = _pub.repair({**out, "journeys": js}, routes, fronts, route_record)
        js = out.get("journeys") or []
        probs = _check(out)
    if probs:
        bad = {p.split(":")[0].split("/")[0] for p in probs
               if not any(x in p for x in SOFT + (_pub.NOT_PUBLISHED, _pub.GUESSED, _rui.EMPTY, _pub.PREREQ))}
        js = [j for j in js if str(j.get("id")) not in bad]
    if ui_pages is not None:      # sq-card-1121b: nothing a repair round added escapes the page scope
        js = ui_scope({"journeys": js}, ui_pages).get("journeys") or []
    mark_outbound({"journeys": js}, routes)
    return {"journeys": js, "problems": probs, "source": "llm"}


__all__ = ["interpolate", "lookup", "jpath", "validate", "derive", "route_exists", "page_exists",
           "relevant_routes", "relevant_pages", "SYSTEM", "ACTORS"]
