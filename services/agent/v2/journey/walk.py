"""v2/journey/walk.py — executes journey specs (spec.py) against a running local stack.

The API half runs here (stdlib HTTP through the front's same-origin proxy, with a
locally minted owner token); the browser half (rendered-control probe for #3 and the
logged-out visitor walk) is delegated to browser(req) — the browser service's
/journey-flow in prod, a local Playwright for replays (services/browser/journey_flow.py
is the one implementation of both).

#3 — every body field listed under ui.fields is sent ONLY when the owner page renders
a control for it. When a server rule then rejects the request naming a field (or a
rule) that has no rendered control on the journey's pages, the row fails with
"needs a direct DB/API write the UI can't do: <field>".

Row result: {"journey", "actor", "key", "label", "ok", "failed_step", "reason",
             "steps": [{"id", "ok", "detail"}], "ui_missing": [...], "vars": {...}}
Never raises (an exception becomes a failed row with the error as its reason).
"""
from __future__ import annotations

import json
import re
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Optional

from observability.logging import get_logger
from v2.journey import rule_ui as _rule_ui
from v2.journey import spec as js

log = get_logger("squadcode.journey")


MAX_ROWS = 12


def http_call(base: str, method: str, path: str, body: Any = None, token: str = "",
              timeout: float = 120) -> tuple:
    """(status, parsed json | text). The caller passes the local stack URL only."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base.rstrip("/") + path, data=data, method=method.upper())
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:   # noqa: S310 — local stack URL
            return r.status, _parse(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        log.debug("journey.ignored", at="walk.py:44", error=type(e).__name__)
        return e.code, _parse(e.read().decode("utf-8", "replace"))
    except (urllib.error.URLError, OSError) as e:
        log.debug("journey.ignored", at="walk.py:46", error=type(e).__name__)
        return 0, f"{type(e).__name__}: {str(e)[:200]}"


def _parse(raw: str) -> Any:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        return json.loads(s)
    except ValueError:
        log.debug("journey.ignored", at="walk.py:56", error=sys.exc_info()[0].__name__)
        return s[:2000]


def _short(v: Any, n: int = 240) -> str:
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
    return s[:n]


# ── server-rule errors → fields ─────────────────────────────────────────────
_FIELD_KEYS = ("field", "property", "propertyName", "param", "path", "name", "key", "member", "memberNames")
_RULE_KEYS = ("rule", "code", "errorCode", "type", "kind", "id")
_MSG_KEYS = ("message", "msg", "detail", "description", "errorMessage", "title")


def rule_errors(doc: Any, path: str = "") -> list:
    """PURE. [{field, rule, message[, step]}] from a 4xx body: the spec's rules path
    first, then the usual shapes (errors list, ASP.NET ProblemDetails map, message)."""
    cands = []
    if path:
        cands.append(js.jpath(doc, path))
    if isinstance(doc, dict):
        for k in ("errors", "Errors", "validationErrors", "issues", "details", "problems"):
            if k in doc:
                cands.append(doc[k])
    out: list = []
    for c in cands:
        if isinstance(c, dict):        # ProblemDetails: {"Field": ["msg", …]}
            for f, msgs in c.items():
                for m in (msgs if isinstance(msgs, list) else [msgs]):
                    out.append({"field": str(f), "rule": "", "message": _short(m, 200)})
        elif isinstance(c, list):
            for e in c:
                if isinstance(e, dict):
                    f = next((e.get(k) for k in _FIELD_KEYS if e.get(k)), "")
                    row = {"field": str(f[0] if isinstance(f, list) and f else f or ""),
                           "rule": str(next((e.get(k) for k in _RULE_KEYS if e.get(k)), "") or ""),
                           "message": _short(next((e.get(k) for k in _MSG_KEYS if e.get(k)), ""), 200)}
                    if e.get("stepName") or e.get("step"):
                        row["step"] = str(e.get("stepName") or e.get("step"))[:60]
                    out.append(row)
                elif e:
                    out.append({"field": "", "rule": "", "message": _short(e, 200)})
        if out:
            break
    if not out and isinstance(doc, dict):
        m = next((doc.get(k) for k in _MSG_KEYS if doc.get(k)), "")
        if m:
            out.append({"field": "", "rule": str(doc.get("error") or doc.get("code") or ""), "message": _short(m, 200)})
    return out[:20]


def _norm(s: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def unsettable(errors: list, ui_fields: dict, found: dict) -> list:
    """PURE (#3). Fields a server rule demanded that no rendered control can set:
    the rule / field / message of each error matched against the journey's ui fields
    whose control was not found."""
    out = []
    for e in errors:
        hay = " ".join(_norm(e.get(k)) for k in ("field", "rule", "message"))
        for f in ui_fields:
            core = _norm(re.sub(r"(?i)(id|url|at)$", "", f)) or _norm(f)
            if len(core) >= 4 and core in hay and not found.get(f) and f not in out:
                out.append(f)
    return out


# ── executor ────────────────────────────────────────────────────────────────
class Ctx:
    """What a run needs: stack URLs, the owner token, the seed, the browser client.
    sq-journey-reach-actors: services = {name: own local URL} (a step with "app" calls / opens
    that service), actors = {"member": {"token", "storage"}} (a member journey's login)."""

    def __init__(self, *, api_url: str, front_url: str = "", token: str = "", seed: Optional[dict] = None,
                 storage: Optional[Any] = None, browser: Optional[Callable] = None,
                 http: Optional[Callable] = None, sleep: Callable = time.sleep, clock: Callable = time.time,
                 poll_every: float = 2.0, services: Optional[dict] = None, actors: Optional[dict] = None):
        self.api_url, self.front_url, self.token = api_url, front_url or api_url, token
        self.seed = seed or {}
        self.storage = storage
        self.browser = browser
        self.services = dict(services or {})
        self.actors = dict(actors or {})
        self._custom_http = http is not None
        self.http = http or self._default_http
        self.sleep, self.clock, self.poll_every = sleep, clock, poll_every
        self._controls: dict = {}
        self.preview_pages: dict = {}    # sq-e2e r10: visitor page → the owner-preview address it was checked on
        self.guarded_pages: dict = {}    # sq-e2e r10: visitor page → why it could not be opened (first-step guard)
        self.back_log = ""               # sq-draft r3: the back's own log (a 5xx names its inner exception)

    def _default_http(self, m, p, b=None, auth=True, app: str = "", actor: str = "owner"):
        base = self.services.get(app) or self.api_url if app else self.api_url
        return http_call(base, m, p, b, self.token_for(actor) if auth else "")

    def token_for(self, actor: str) -> str:
        if actor == "member":
            return str((self.actors.get("member") or {}).get("token") or "")
        return self.token

    def storage_for(self, actor: str) -> Any:
        if actor == "member":
            return (self.actors.get("member") or {}).get("storage") or []
        return self.storage

    def request(self, m, p, b=None, auth=True, *, app: str = "", actor: str = "owner"):
        """One API call as the journey's actor (on the step's service when it names one)."""
        if app and app not in self.services:
            return 0, f"the service {app} is not part of the local stack"
        if actor == "member" and auth and not self.token_for("member"):
            return 0, "no member login: the seed has no member / end-user for this project"
        if self._custom_http and not app and actor == "owner":
            return self.http(m, p, b, auth)
        return self.http(m, p, b, auth, app=app, actor=actor)

    def url_of(self, app: str = "") -> str:
        return self.services.get(app, "") if app else self.front_url

    def controls(self, page: str, fields: dict, *, logged_in: bool = True, app: str = "", actor: str = "owner",
                 firsts: Optional[set] = None) -> dict:
        """{field: {"ok": bool, "how": str}} (+ "_error") — cached per resolved page.
        logged_in=False (a visitor journey's page): checked WITHOUT the owner login — a login /
        signup page sends a logged-in user away (sq-journey-complete real-PR proof, sso#53).
        app: the page is one the service serves itself (opened on its own URL); actor: whose login."""
        key = app + "|" + page + "|" + ",".join(sorted(fields)) + ("" if logged_in else "|guest") + "|" + actor
        if key in self._controls:
            return self._controls[key]
        base = self.url_of(app)
        bf, fold = browser_fields(fields), True
        if self.browser is None:
            res = {f: {"ok": False, "how": "no browser available"} for f in fields}
            res["_error"] = "no browser"
        elif not base:
            res = {f: {"ok": False, "how": "service not in the stack"} for f in fields}
            res["_error"] = f"the service {app} is not part of the local stack"
        else:
            try:
                r = self.browser({"op": "controls", "front_url": base, "page": page, "fields": bf, "fold": fold,
                                  "storage": self.storage_for(actor) if logged_in else [],
                                  **({"explain_denied": True} if logged_in and login_object_on() else {})}) or {}
                if logged_in and r.get("redirected") and r.get("error"):
                    # a login / signup page sends a SIGNED-IN user away: it is a guest page — check it
                    # as a guest (sq-journey-reach-actors real-PR proof: the member's login-page step)
                    g = self.browser({"op": "controls", "front_url": base, "page": page, "fields": bf,
                                      "fold": fold, "storage": []}) or {}
                    if not g.get("error"):
                        r = {**g, "guest": True}
                landed = str(r.get("redirected") or "") if not logged_in else ""
                canon = canonical_redirect(page, landed, firsts=firsts) if landed else ""
                guard = first_step_redirect(page, landed) if landed and not canon and step_guard_on() else ""
                pv = ""
                if canon:   # sq-e2e r8: /f/slug/0 → /f/slug is the page's own public address, not a login wall
                    r = {**r, "error": ""}
                elif guard:
                    # sq-e2e r10 (#135 f24): the front sends a NEW visitor from a later step back to the record's
                    # first step (a step-progression guard) — check the step in the owner's preview instead
                    pv = preview_address(page)
                    r2 = self.browser({"op": "controls", "front_url": base, "page": pv, "fields": bf,
                                       "fold": fold, "storage": self.storage_for("owner")}) or {}
                    if not r2.get("redirected") and not r2.get("error"):
                        r = r2
                        self.preview_pages[page] = pv
                    else:
                        pv = ""
                home = root_home(page, r) if logged_in else ""
                if home:    # sq-draft r5: "/" sends a signed-in user to the app's start page — the page itself
                    r = {**r, "error": ""}
                res = {f: (r.get("found") or {}).get(f) or {"ok": False, "how": "no control"} for f in fields}
                unserved = unserved_api_calls(list(r.get("blocked") or []) + [
                    u for u in (r.get("unserved") or []) if u not in (r.get("blocked") or [])])
                if unserved:
                    res["_unserved"] = unserved
                if home:
                    res["_note"] = f"opened as {home} (the front's start page for a signed-in user)"
                    res["_page"] = home
                if canon:
                    res["_note"] = f"opened as {canon} (the page's own address for this record)"
                elif guard and pv:
                    res["_note"] = (f"the front sends new visitors to the first step ({guard}); a visitor reaches this "
                                    f"step only after finishing the earlier ones, so it was checked in the owner's "
                                    f"preview {pv}")
                    res["_page"] = pv
                elif guard:
                    why = (f"the front sends new visitors to the first step ({guard}) — a product behaviour, not a "
                           f"failure by itself; this step could not be opened in the owner's preview "
                           f"{preview_address(page)} either")
                    self.guarded_pages[page] = why
                    res["_guard"] = why
                    r = {**r, "error": why}
                if r.get("error"):
                    err = str(r["error"])
                    if not logged_in and r.get("redirected") and not res.get("_guard"):
                        err = f"the page redirected a logged-out visitor to {str(r['redirected'])[:120]}"
                    res["_error"] = err[:200]
            except Exception as e:  # noqa: BLE001
                log.debug("journey.ignored", at="walk.py:158", error=type(e).__name__)
                res = {f: {"ok": False, "how": "browser error"} for f in fields}
                res["_error"] = f"{type(e).__name__}: {str(e)[:160]}"
        self._controls[key] = res
        return res


_LOGIN_SEG = re.compile(r"(?i)(?:^|/)(?:log-?in|sign-?in|sign-?up|register|auth\w*|account|otp|sso|oauth\w*)(?:/|$)")


def _segs(u: str) -> list:
    return [s for s in re.sub(r"^[a-z]+://[^/]+", "", str(u or "")).split("?")[0].split("#")[0].split("/") if s]


def _shorter(page: str, landed: str) -> tuple:
    """PURE. (segments asked for, segments landed on) when the landed address only drops trailing segments of the
    page and is no login / auth page; ([], []) otherwise."""
    want, got = _segs(page), _segs(landed)
    if not got or len(got) >= len(want) or want[:len(got)] != got or _LOGIN_SEG.search("/" + "/".join(got)):
        return [], []
    return want, got


_GENERIC_HINT = re.compile(r"(?i)^\s*(?:the\s+)?(?:button|btn|link|cta|click|icon|control|a|زر|الزر|رابط|الرابط)\s*$")


def login_object_on() -> bool:
    """journey-login-object (default on; sq-draft r3): a page that sends a signed-in actor to /login after the
    app's own API refused it (401 / 403) says so, instead of "local login not accepted"."""
    try:
        return True
    except Exception:  # noqa: BLE001 — flag store absent (CodeBuild) -> default on
        log.debug("journey.ignored", at="walk.py:login_object_on", error=sys.exc_info()[0].__name__)
        return True


def browser_fields(fields: dict) -> dict:
    """PURE. The fields map the browser's control check gets (sq-e2e r13, acmeapp#135 f27): a ui step names a
    control the change adds by its VISIBLE label — {"رجوع للأكاديمية": ["back to academy", "button"]} — and the check
    searched the hints only (English words on an Arabic page, and the generic word "button"), never the key itself, so
    a rendered «رجوع للأكاديمية» <button> was "no control". A key that reads as a label (a space or a non-ASCII letter;
    a body field name like "email" / "backToAcademy" does not) is searched first; generic words ("button", "link",
    «زر») are dropped — they would match any control. Keys are kept as they are (the result is reported per key)."""
    out: dict = {}
    for f, hints in (fields or {}).items():
        hs = [h for h in (hints if isinstance(hints, list) else [hints] if hints else [])
              if isinstance(h, str) and h.strip() and not _GENERIC_HINT.match(h)]
        key = str(f)
        if (re.search(r"\s", key.strip()) or re.search(r"[^\x00-\x7f]", key)) and key not in hs:
            hs = [key.strip()] + hs
        out[f] = hs
    return out


def step_guard_on() -> bool:
    """journey-step-guard (default on): a shorter-address redirect is the page's own address only when the dropped
    segment is the record's FIRST step value; any other one is the front's step guard (owner preview check)."""
    try:
        return True
    except Exception:  # noqa: BLE001 — flag store absent (CodeBuild) -> default on
        log.debug("journey.ignored", at="walk.py:step_guard_on", error=sys.exc_info()[0].__name__)
        return True


_LOGIN_PATH = re.compile(r"(?i)log_?in|sign_?in|sign-in|auth|register|sign_?up|sign-up|unauthori[sz]ed|forbidden|denied|"
                         r"otp|verify|welcome|landing")


def root_home(page: str, r: dict) -> str:
    """PURE (+ flag). journey-root-home (default on; sq-draft r5, spec_22aec792 «page / could not be checked: the
    owner page redirected to /home (local login not accepted)»): the front's root "/" sends a SIGNED-IN user to its
    own start page (/home, /dashboard …). When the landed path is not a login / denied page and the app's API
    refused nothing, that start page IS the page asked for — its controls were read there. → the landed path or ""."""
    if str(page or "").strip("/") or not r.get("redirected") or r.get("denied") or r.get("guest"):
        return ""
    from urllib.parse import urlsplit  # noqa: PLC0415
    to = urlsplit(str(r["redirected"])).path or ""
    if not to.strip("/") or _LOGIN_PATH.search(to):
        return ""
    return to


def canonical_redirect(page: str, landed: str, firsts: Optional[set] = None) -> str:
    """PURE. The landed path when a logged-out visitor's redirect only drops trailing segments of the page asked for
    (sq-e2e r8, acmeapp#135 f19: /f/academy-thanks-test/0 → /f/academy-thanks-test — the funnel's first step has
    no order in its public address) and is no login / auth page; '' otherwise (a real redirect away). Never raises.
    journey-step-guard (sq-e2e r10, #135 f24): only when ONE segment is dropped and it is the record's first-step
    value (firsts: from first_values(); default {"0"}) — /f/slug/1 → /f/slug is the front sending a new visitor
    back to the first step, not "the same page at a shorter address"."""
    want, got = _shorter(page, landed)
    if not got:
        return ""
    if step_guard_on():
        dropped = want[len(got):]
        if len(dropped) != 1 or dropped[0] not in {str(x) for x in (firsts or {"0"})}:
            return ""
    return "/" + "/".join(got)


def first_step_redirect(page: str, landed: str) -> str:
    """PURE. The landed path when a visitor's redirect drops trailing segments of the page (and is no login page) but
    is NOT the page's own address — the front sends a new visitor back to the record's first step. '' otherwise."""
    _want, got = _shorter(page, landed)
    return "/" + "/".join(got) if got else ""


PREVIEW_QUERY = "preview=1"


def preview_address(page: str) -> str:
    """PURE. The owner's preview link of a public page: '/f/s/1' → '/f/s/1?preview=1' (kept when already there)."""
    p = str(page or "")
    if re.search(r"[?&]preview=", p):
        return p
    return p + ("&" if "?" in p else "?") + PREVIEW_QUERY


def shot_addresses(visited: list) -> list:
    """PURE. Visited front paths for the visual check, query dropped — except a step the walk could only check in the
    owner's preview (sq-e2e r10, #135 f24: the front sends a new visitor back to the first step): that address keeps
    its ?preview=1, or the screenshot would show the first step instead."""
    raw = [str(v).split("#")[0] for v in visited or []]
    keep = step_guard_on()
    pv = {v.split("?")[0]: v for v in raw if keep and re.search(r"[?&]preview=1(?:&|$)", v)}
    return [pv.get(v.split("?")[0], v.split("?")[0]) for v in raw]


_NOT_A_WALK = ("no browser", "browser error", "the service ")


def later_step_page(start: str, later: list, env: dict) -> str:
    """PURE. The first later ui / walk page of the same journey that is a DEEPER step address of a walk's start
    ('/f/s' -> '/f/s/1': the record's later step) - a visitor reaches it only by finishing the steps before it.
    '' when there is none (or its address still has an unfilled {value})."""
    for s in later or []:
        if not isinstance(s, dict) or str(s.get("kind") or "") not in ("ui", "walk"):
            continue
        p = str(js.interpolate(str(s.get("page") or s.get("start") or ""), env) or "").split("?")[0]
        if p and "{" not in p and _shorter(p, start)[1]:
            return p
    return ""


def earlier_steps_walk(r: dict, step: dict, later: list, env: dict) -> Optional[dict]:
    """sq-e2e r12: a visitor walk from a record's first step ('/f/s') that got
    stuck, when a later step of the same journey opens the record's later step directly ('/f/s/1' - checked in
    the owner's preview when the front guards it): the walk went through the earlier steps (a checkout the local
    copy cannot pay, a form it cannot finish) - said plainly and not counted (unreachable); the later step is the
    check. None when it does not apply (a real failure stays a failure). PURE but for the flag read."""
    if r.get("ok") or not step_guard_on():
        return None
    start = str(js.interpolate(step.get("start") or "/", env) or "/")
    detail = str(r.get("detail") or "")
    if "?" in start or detail.startswith(_NOT_A_WALK):
        return None
    deeper = later_step_page(start, later, env)
    if not deeper:
        return None
    why = (f"walk from {start} not counted: a visitor reaches {deeper} only by finishing the steps before it, which "
           f"the local copy could not complete ({detail[:260]}); {deeper} itself is checked by the next step")
    return {"id": r.get("id"), "ok": True, "unreachable": True, "detail": why[:600], "shots": r.get("shots") or []}


async def preview_retry(runner: Any, req: dict, res: dict) -> dict:
    """sq-e2e r12 (#135 f25: visual 'not checked: /f/academy-back-btn/1 (the page redirected to /f/academy-back-btn)',
    journey-step-guard): a public page shot logged out that the front sent back to the record's FIRST step (a
    shorter address that is not the page's own one) is shot once more in the owner's preview (?preview=1, owner
    login) - the screenshot then shows that step. Its shots keep the page's path (+ "preview": the address).
    Pages that redirect there too stay as they were. Never raises."""
    try:
        redir = {}
        for s in res.get("shots") or []:
            p, to = str(s.get("path") or ""), str(s.get("redirected") or "")
            if to and "?" not in p and not canonical_redirect(p, to) and first_step_redirect(p, to):
                redir[p] = preview_address(p)
        pages = [{**p, "path": redir[p["path"]], "auth": True} for p in req.get("pages") or []
                 if p.get("path") in redir]
        if not pages or not req.get("storage") or not step_guard_on():
            return res
        import asyncio  # noqa: PLC0415
        r2 = await asyncio.to_thread(runner.browser, {**req, "pages": pages}) or {}
        back = {v: k for k, v in redir.items()}
        again = [{**s, "path": back[str(s.get("path"))], "preview": str(s.get("path"))} for s in r2.get("shots") or []
                 if str(s.get("path")) in back and not s.get("redirected")]
        fixed = {s["path"] for s in again}
        if not fixed:
            return res
        log.info("journey.preview_shots", pages=len(fixed))
        return {**res, "shots": [s for s in res.get("shots") or [] if s.get("path") not in fixed] + again}
    except Exception as e:  # noqa: BLE001 - the redirected shots stay (not checked)
        log.warning("journey.preview_retry_failed", error=type(e).__name__)
        return res


_WORDS = re.compile(r"[A-Za-z][a-z0-9]*")


def _last_word(name: str) -> str:
    w = _WORDS.findall(str(name or "").split(".")[-1])
    return w[-1].lower() if w else str(name or "").lower()


def first_values(template: str, env: dict) -> Optional[set]:
    """PURE. The first-step value(s) of the variable in the LAST segment of a page template, from the values the
    journey saved for the same kind of variable ('/f/{slug}/{thanksOrder}' with checkoutOrder=0, thanksOrder=1 →
    {"0"}). Fewer than two such saved values (or non-numbers) → {"0"}; a literal last segment → None (= {"0"})."""
    segs = [s for s in str(template or "").split("?")[0].split("/") if s]
    m = re.fullmatch(r"\{\s*([^{}]+?)\s*\}", segs[-1]) if segs else None
    if not m:
        return None
    word = _last_word(m.group(1))
    fam = [v for k, v in (env or {}).items() if k not in ("seed", "t") and isinstance(v, (int, str))
           and not isinstance(v, bool) and _last_word(k) == word]
    nums = [int(str(v).strip()) for v in fam if re.fullmatch(r"-?\d+", str(v).strip())]
    if len(fam) >= 2 and len(nums) == len(fam):
        return {str(min(nums))}
    return {"0"}


def _expect_status(step: dict, st: int) -> bool:
    exp = (step.get("expect") or {}).get("status")
    if exp:
        want = [int(x) for x in (exp if isinstance(exp, list) else [exp])]
        return st in want or no_content_ok(step, want, st)
    return 200 <= st < 300


def no_content_ok(step: dict, want: list, st: int) -> bool:
    """PURE (bar the flag). 204 answers a bare «200» step: no answer conditions, nothing saved, 204 not excluded."""
    if st != 204 or 200 not in want or any(w >= 300 for w in want):
        return False
    conds = [k for k in (step.get("expect") or {}) if k != "status"]
    return not conds and not step.get("save") and True


# sq-pr159-behaviour (acmeapp#156, 2026-11-25): /admin/dashboard/reports loads its sales table from the
# Python back end (v2), which the journey's local copy does not build; the browser blocked that call, the card showed
# «تعذر تحميل مبيعات المنتجات» before AND after the change, and the «hide test / show test only» filter inside it was
# reported missing — a false «no control». journey-unserved-api (default on; "off" = counted as missing again).
_ASSET = re.compile(r"\.(?:js|mjs|css|map|png|jpe?g|gif|svg|webp|ico|woff2?|ttf|otf|eot|mp4|webm|json)(?:[?#]|$)", re.I)
_TRACKER = re.compile(r"(?i)google-analytics|googletagmanager|doubleclick|facebook\.|fbcdn|hotjar|clarity\.ms|sentry|"
                      r"segment\.(?:io|com)|mixpanel|intercom|crisp\.chat|tawk\.to|fonts\.(?:googleapis|gstatic)|"
                      r"cdn\.|cdnjs|unpkg|jsdelivr|stripe\.com|paypal|recaptcha|gstatic")
_API_PATH = re.compile(r"(?i)/(?:api|v\d+|graphql|odata)(?:/|$|\?)")


def unserved_api_calls(blocked: Any) -> list:
    """PURE. The blocked requests that are the app's own API calls (an /api/ or /v1/ path; no asset, tracker, CDN
    or payment script): the page asked a back end the local copy does not run."""
    out = []
    for u in blocked if isinstance(blocked, list) else []:
        s = str(u or "")
        path = re.sub(r"^[a-z]+://[^/]+", "", s)
        if not s or _TRACKER.search(s) or _ASSET.search(path) or not _API_PATH.search(path):
            continue
        out.append(s[:160])
    return out[:5]


def unserved_detail(page: str, missing: list, calls: list) -> str:
    hosts = sorted({re.sub(r"^([a-z]+://[^/]+).*$", r"\1", c) for c in calls})
    return (f"page {page} could not load its data on the local copy — it calls {', '.join(hosts)[:200]}, a back end "
            f"this test copy does not run ({calls[0][:120]}); {', '.join(missing)} not checkable here")


def _want(step: dict) -> list:
    exp = (step.get("expect") or {}).get("status")
    try:
        return [int(x) for x in (exp if isinstance(exp, list) else [exp])] if exp else []
    except (TypeError, ValueError) as e:
        log.debug("journey.ignored", at="walk.py:_want", error=type(e).__name__)
        return []


def _present(v: Any) -> bool:
    return v is not None


def _flag(name: str) -> bool:
    try:
        from flags.service import env_or_flag  # noqa: PLC0415
        return str(env_or_flag(name, "on") or "on").strip().lower() not in ("0", "off", "false", "no")
    except Exception:  # noqa: BLE001 — flag store absent (CodeBuild) -> default on
        log.debug("journey.ignored", at="walk.py:_flag", error=sys.exc_info()[0].__name__)
        return True


def _num(x: Any) -> Optional[float]:
    if isinstance(x, bool) or x is None:
        return None
    try:
        return float(str(x).strip())
    except (TypeError, ValueError) as e:
        log.debug("journey.ignored", at="walk.py:_num", error=type(e).__name__)
        return None


def _same(v: Any, x: Any, numeric: bool) -> bool:
    """PURE. One expected value: text (case-insensitive), or — numeric — the same number
    (49 == 49.0 == "49.00": a price saved from one answer and read back from the next)."""
    if str(v).lower() == str(x).lower():
        return True
    if numeric:
        a, b = _num(v), _num(x)
        return a is not None and b is not None and abs(a - b) < 1e-9
    return False


def expect_conds(step: dict, env: dict) -> dict:
    """The step's answer conditions (status aside) — sq-draft r6: a value that is
    a variable the journey saved ("$[0].price": ["{extendPrice}"]) is that variable's value, never the literal text."""
    conds = {k: v for k, v in (step.get("expect") or {}).items() if k != "status"}
    if conds:
        return js.interpolate(conds, env)
    return conds


def _match(doc: Any, cond: dict) -> bool:
    for p, vals in (cond or {}).items():
        if p == "status":
            continue
        neg = str(p).startswith("!")        # "!$.message": ["User Suspended"] — the answer must NOT say it
        v = js.jpath(doc, p[1:] if neg else p)
        if isinstance(vals, list) and not vals:
            # sq-pr159-behaviour: "$.stripe": [] (no allowed value) failed «HTTP 200 but {"$.stripe": true}» —
            # an empty list names the field, like a ui step's {"<label>": []}: the answer HAS it ("!": has not)
            hit = _present(v)
        else:
            hit = any(_same(v, x, True) for x in (vals if isinstance(vals, list) else [vals]))
        if hit == neg:
            return False
    return True


def save_check_on() -> bool:
    try:
        return True
    except Exception:  # noqa: BLE001 — flag store down -> default on
        log.debug("journey.ignored", at="walk.py:save_check_on", error=sys.exc_info()[0].__name__)
        return True


def _fallback(doc: Any, var: str, path: str) -> Any:
    """PURE. sq-e2e r6 (#135 f13): the spec saved funnelId from "$.id" but the answer carried it elsewhere → the
    next call went to "/v1/funnels/None/structure". The same value under the variable's own name (top level or one
    level down), or the path's last field inside the answer's single object member."""
    if not isinstance(doc, dict):
        return None
    low = {str(k).lower(): v for k, v in doc.items()}
    if var.lower() in low and low[var.lower()] not in (None, "", [], {}):
        return low[var.lower()]
    last = str(path).split(".")[-1]
    subs = [v for v in doc.values() if isinstance(v, dict)]
    for sub in subs:
        sl = {str(k).lower(): v for k, v in sub.items()}
        if var.lower() in sl and sl[var.lower()] not in (None, "", [], {}):
            return sl[var.lower()]
    if len(subs) == 1:
        v = js.jpath(subs[0], "$." + last)
        if v not in (None, "", [], {}):
            return v
    return None


def sent_on() -> bool:
    try:
        return True
    except Exception:  # noqa: BLE001 — flag store down -> default on
        log.debug("journey.ignored", at="walk.py:sent_on", error=sys.exc_info()[0].__name__)
        return True


def _sent_value(sent: Optional[dict], var: str, path: str) -> Any:
    """PURE. sq-e2e r7 (#135 f14): the owner sent "slug" in POST /v1/funnels' body and saved it from "$.slug", but
    the answer only carries id, name, type — the value the step ITSELF sent (its body field named like the path's
    last field or like the variable; else the path segment that follows the variable's name) is that value."""
    if not isinstance(sent, dict):
        return None
    body = sent.get("body")
    last = re.sub(r"\[\d+\]", "", str(path)).split(".")[-1].lower()
    if isinstance(body, dict):
        low = {str(k).lower(): v for k, v in body.items()}
        for k in (last, str(var).lower()):
            v = low.get(k)
            if v not in (None, "", [], {}) and not isinstance(v, (dict, list)):
                return v
    return None


def _save(step: dict, doc: Any, env: dict, sent: Optional[dict] = None) -> list:
    """Save the step's values into env. Returns [(var, path)] whose path the answer did not have (journey-save-check:
    a fallback by the variable's name is tried first, then the value the step itself sent)."""
    missing = []
    check = save_check_on()
    for var, p in (step.get("save") or {}).items():
        env[var] = js.jpath(doc, p) if str(p).startswith("$") else p
        if check and str(p).startswith("$") and env[var] in (None, ""):
            fb = _fallback(doc, str(var), str(p))
            if fb is None and sent_on():
                fb = _sent_value(sent, str(var), str(p))
            if fb is not None:
                env[var] = fb
            else:
                missing.append((str(var), str(p)))
    return missing


_VAR_RX = re.compile(r"\{([A-Za-z_]\w*)(?=[.}:\[])")


def used_vars(spec_doc: Optional[dict]) -> set:
    """PURE. The variable names any step of any journey reads as {name} / {name.x} (seed / t excluded)."""
    try:
        return {v for v in _VAR_RX.findall(json.dumps((spec_doc or {}).get("journeys") or [], ensure_ascii=False))
                if v not in ("seed", "t")}
    except (TypeError, ValueError) as e:
        log.debug("journey.ignored", at="walk.py:used_vars", error=type(e).__name__)
        return set()


def _needed(ctx: Any, var: str) -> bool:
    """sq-e2e r7 (#135 f16): the owner's first step saved the academy's "$.domain" — which no later step reads — from
    an answer that had none, and the whole journey failed there. A missing value only fails its step when some step
    uses it."""
    used = getattr(ctx, "used_vars", None)
    if used is None:
        return True
    return var in used


def _keys(doc: Any) -> str:
    if isinstance(doc, dict):
        return ", ".join(list(map(str, doc.keys()))[:12]) or "none"
    if isinstance(doc, list):
        return f"a list of {len(doc)}"
    return type(doc).__name__


def _api(step: dict, sid: str, env: dict, ctx: Ctx, row: dict) -> dict:
    method = str(step.get("method") or "GET").upper()
    path = js.interpolate(step.get("path") or "", env)
    body = js.interpolate(step.get("body"), env) if step.get("body") is not None else None
    ui = step.get("ui") or {}
    ui_fields = ui.get("fields") or {}
    found: dict = {}
    dropped: list = []
    page = js.interpolate(ui.get("page") or "", env) if ui else ""
    unchecked = ""
    actor = str(row.get("actor") or "owner")
    app = str(step.get("app") or "")
    if ui_fields and isinstance(body, dict):
        ctl = ctx.controls(page, ui_fields, logged_in=actor != "visitor", actor=actor)
        found = {f: bool((v or {}).get("ok")) for f, v in ctl.items() if not str(f).startswith("_")}
        if ctl.get("_error"):
            # the page could not be inspected (browser error / the local login was not accepted):
            # never blame the product's UI for that — the fields are sent, the row says why
            unchecked = str(ctl["_error"])[:200]
            row["ui_unchecked"] = f"{page}: {unchecked}"
            found = {f: True for f in ui_fields}
        for f in ui_fields:
            if not found.get(f) and f in body:
                body.pop(f)
                dropped.append(f)
        row["ui_missing"] += [f for f in dropped if f not in row["ui_missing"]]
    st, doc = ctx.request(method, path, body, step.get("auth", True) and actor != "visitor", app=app, actor=actor)
    conds = expect_conds(step, env)
    if _expect_status(step, st) and conds and not _match(doc, conds):
        # sq-journey-reach-actors: the status fits but the answer does not say what the request needs
        # (e.g. a 200 that must carry "User Suspended")
        shown = {p: js.jpath(doc, p.lstrip("!")) for p in conds}
        return {"id": sid, "ok": False, "detail": f"{app + ' ' if app else ''}{method} {path} → HTTP {st} but "
                f"{_short(shown, 200)} (expected {_short(conds, 200)})"}
    if _expect_status(step, st):
        miss = _save(step, doc, env, {"body": body, "path": path})
        unused = [m for m in miss if not _needed(ctx, m[0])]
        miss = [m for m in miss if m not in unused]
        if miss:
            return {"id": sid, "ok": False, "detail": f"{app + ' ' if app else ''}{method} {path} → HTTP {st} but the answer "
                    f"has no {', '.join(p for _v, p in miss)} to save as {', '.join(v for v, _p in miss)} "
                    f"(answer fields: {_keys(doc)})"}
        return {"id": sid, "ok": True, "detail": f"{app + ' ' if app else ''}{method} {path} → HTTP {st}"
                + (" (success with an empty answer)" if st == 204 and 204 not in _want(step) else "")
                + (f" (sent without {', '.join(dropped)}: no control on {page})" if dropped else "")
                + (f" (no {', '.join(p for _v, p in unused)} in the answer — not used by any later step)" if unused else "")
                + (f" (UI not checked: {unchecked})" if unchecked else "")}
    errs = rule_errors(doc, step.get("rules") or "")
    # #3: a field dropped earlier on this journey (no control on its page) counts too
    pool = {**{f: [] for f in row.get("ui_missing") or []}, **ui_fields}
    nope = unsettable(errs, pool, {**{f: False for f in row.get("ui_missing") or []}, **found}) if pool else []
    if nope:
        row["needs_ui"] = sorted(set(row.get("needs_ui", []) + nope))
    # sq-e2e r6: a ProblemDetails field error reads "command: The command field is required." (was the bare
    # field name — #135's cell ended "…body is required.; command")
    why = "; ".join(sorted({(e.get("rule") or (f"{e['field']}: {e['message']}" if e.get("field") and e.get("message")
                                               else e.get("field") or e.get("message")) or "")[:160]
                            + (f"[{e['step']}]" if e.get("step") else "") for e in errs} - {""}))[:400]
    why = why or _server_why(st, doc, ctx)
    d = f"{app + ' ' if app else ''}{method} {path} → HTTP {st}" + (f": {why}" if why else (f": {_short(doc, 200)}" if doc else ""))
    off = _offline(step, st, doc)
    if off:     # sq-e2e r8: the local copy's blocked outbound, not the product — say so and let the journey go on
        return {"id": sid, "ok": True, "unreachable": True, "detail": f"{d} — not checkable on the local copy: {off}"}
    if nope:
        d += f" — needs a direct DB/API write the UI can't do: {', '.join(nope)} (no rendered control on the journey's pages)"
    return {"id": sid, "ok": False, "detail": d, "errors": errs[:8]}


def _server_why(st: Any, doc: Any, ctx: Any) -> str:
    """A 5xx answer → its error + inner message(s), and the back log's innermost exception when the
    answer only names a wrapper; '' = keep the raw text."""
    try:
        if not isinstance(st, int) or st < 500 or not doc:
            return ""
        from v2.journey import unwrap as _uw  # noqa: PLC0415
        return _uw.detail(doc, getattr(ctx, "back_log", "") or "") if _uw.enabled() else ""
    except Exception as e:  # noqa: BLE001
        log.debug("journey.ignored", at="walk.py:_server_why", error=type(e).__name__)
        return ""


def _offline(step: dict, st: Any, doc: Any) -> str:
    """Why a failed call is the local copy's missing outbound network."""
    try:
        from v2.journey import outbound as _ob  # noqa: PLC0415
        return _ob.unreachable_reason(step, st, json.dumps(doc, ensure_ascii=False)[:2000] if doc else "") \
            if _ob.enabled() else ""
    except Exception as e:  # noqa: BLE001
        log.debug("journey.ignored", at="walk.py:_offline", error=type(e).__name__)
        return ""


def _needs(step: dict, lost: dict) -> str:
    """The first variable a step reads that an unreachable step never produced ('' = none)."""
    if not lost:
        return ""
    txt = json.dumps({k: step.get(k) for k in ("path", "body", "start", "page", "ui")}, ensure_ascii=False, default=str)
    for m in js._PH.finditer(txt):
        if m.group(1).split(".")[0] in lost:
            return m.group(1).split(".")[0]
    return ""


def run_step(step: dict, env: dict, ctx: Ctx, row: dict) -> dict:
    k = step.get("kind")
    sid = str(step.get("id") or k)
    if k == "api":
        return _api(step, sid, env, ctx, row)
    if k == "poll":
        path = js.interpolate(step.get("path") or "", env)
        limit = float(step.get("timeout_s") or 300)
        end = ctx.clock() + limit
        actor = str(row.get("actor") or "owner")
        while True:
            st, doc = ctx.request(step.get("method") or "GET", path, None, step.get("auth", True) and actor != "visitor",
                                  app=str(step.get("app") or ""), actor=actor)
            if st and 200 <= st < 300 and _match(doc, step.get("until") or {}):
                break
            if ctx.clock() >= end:
                return {"id": sid, "ok": False, "detail": f"GET {path} did not finish in {int(limit)}s "
                                                          f"(last HTTP {st}: {_short(doc, 160)})"}
            ctx.sleep(ctx.poll_every)
        exp = step.get("expect") or {}
        ok = _match(doc, exp) if exp else True
        _save(step, doc, env)
        shown = {p: js.jpath(doc, p) for p in (exp or step.get("until") or {})}
        return {"id": sid, "ok": ok, "detail": f"HTTP {st} {_short(shown, 200)}"}
    if k == "ui":
        page = js.interpolate(step.get("page") or "", env)
        if step.get("front_not_built"):     # sq-draft r5 reported, never failed
            from v2.journey import prestack as _pre  # noqa: PLC0415
            return {"id": sid, "ok": True, "unreachable": True, "front_not_built": True, "page": page,
                    "detail": _pre.not_built_detail(step, page)}
        fields = step.get("fields") or {}
        empty = _rule_ui.empty_reason(step)
        if empty:       # sq-e2e r14: a rule's ui step that looks for nothing proves nothing — never a pass
            return {"id": sid, "ok": False, "page": page, "detail": empty}
        actor = str(row.get("actor") or "owner")
        firsts = first_values(str(step.get("page") or ""), env) if actor == "visitor" else None
        found = ctx.controls(page, fields, logged_in=actor != "visitor", app=str(step.get("app") or ""), actor=actor,
                             firsts=firsts)
        missing = [f for f in fields if not (found.get(f) or {}).get("ok")]
        if step.get("fields_any") and len(missing) < len(fields):
            missing = []    # labels the change adds (filled from the PR's diff): one rendered is the proof
        if found.get("_guard") and len(missing) == len(fields):
            # sq-e2e r10: the front's first-step guard is product behaviour, not a failed step by itself
            return {"id": sid, "ok": True, "unreachable": True, "page": page,
                    "detail": f"page {page} not checked: {found['_guard']}"}
        if missing and found.get("_unserved"):
            # sq-pr159-behaviour: the page's own data call goes to a service this local copy does not run (the
            # browser blocked it), so the page shows its load-error state and the controls under it never render —
            # «not checkable here», said plainly, never a product failure and never a pass of the rule
            return {"id": sid, "ok": True, "unreachable": True, "page": page,
                    "detail": unserved_detail(page, missing, found["_unserved"])}
        row["ui_missing"] += [f for f in missing if f not in row["ui_missing"]]
        if found.get("_error") and len(missing) == len(fields):
            return {"id": sid, "ok": False, "detail": f"page {page} could not be checked: {found['_error']}"}
        if missing:
            row["needs_ui"] = sorted(set(row.get("needs_ui", []) + missing))
        note = f" ({found['_note']})" if found.get("_note") else ""
        out = {"id": sid, "ok": not missing,
               "detail": (f"no control on {page} for: {', '.join(missing)}" if missing else f"controls found on {page}"
                          + (": " + ", ".join(f"«{f}»" for f in fields if (found.get(f) or {}).get("ok"))
                             if fields and step.get("fields_from") else ""))
               + note}
        if found.get("_page"):
            out["page"] = found["_page"]      # the address checked (owner preview) — the visual check opens it too
        return out
    if k == "walk":
        start = js.interpolate(step.get("start") or "/", env)
        how = ""
        if start in getattr(ctx, "guarded_pages", {}):
            return {"id": sid, "ok": True, "unreachable": True, "detail": f"walk from {start} not run: "
                                                                         f"{ctx.guarded_pages[start]}"}
        if start in getattr(ctx, "preview_pages", {}):
            start, how = ctx.preview_pages[start], "in the owner's preview: "   # sq-e2e r10: same step as the ui check
        if ctx.browser is None:
            return {"id": sid, "ok": False, "detail": "no browser available for the visitor walk"}
        base = ctx.url_of(str(step.get("app") or ""))
        if not base:
            return {"id": sid, "ok": False, "detail": f"the service {step.get('app')} is not part of the local stack"}
        try:
            r = ctx.browser({"op": "walk", "front_url": base, "start": start,
                             "goal": step.get("goal") or [], "max_pages": int(step.get("max_pages") or 12)}) or {}
        except Exception as e:  # noqa: BLE001
            log.debug("journey.ignored", at="walk.py:264", error=type(e).__name__)
            return {"id": sid, "ok": False, "detail": f"browser error {type(e).__name__}: {str(e)[:160]}"}
        trail = " → ".join(str(x) for x in (r.get("log") or [])[:14])
        ok = bool(r.get("reached"))
        head = f"reached {r.get('goal_hit')}: " if ok else f"{r.get('result') or 'stuck'}: "
        out = {"id": sid, "ok": ok, "detail": (how + head + (trail or str(r.get("error") or "")))[:600],
               "shots": (r.get("shots") or [])[:3]}
        if how:
            out["start"] = start
        return out
    return {"id": sid, "ok": False, "detail": f"unknown step kind {k!r}"}


def _row(journey: dict, key: str, label: str) -> dict:
    return {"journey": journey.get("id"), "actor": journey.get("actor"), "title": journey.get("title") or "",
            "key": key, "label": label, "ok": True, "failed_step": "", "reason": "", "steps": [], "ui_missing": [],
            "unreachable": []}


def _creates_before_item(journey: dict) -> bool:
    """PURE. sq-draft r7 (spec_22aec792): the journey itself creates the thing its for_each walks — a POST / PUT
    step comes before the first step that reads {t.…} (the advisor's POST /api/advisor/messages opens the session
    GET /api/advisor/sessions then lists). An empty list before that step is the fresh copy, not a failure."""
    for st in journey.get("steps") or []:
        if "{t." in json.dumps(st, ensure_ascii=False):
            return False
        if str(st.get("method") or "").upper() in ("POST", "PUT") or str(st.get("kind") or "") == "form":
            return True
    return False


def _create_prefix(journey: dict) -> list:
    """PURE. The journey's own steps before its first {t.…} step, when one of them creates (else [])."""
    out: list = []
    for st in journey.get("steps") or []:
        if "{t." in json.dumps(st, ensure_ascii=False):
            break
        out.append(st)
    return out if _creates_before_item(journey) else []


def borrowed_create(journey: dict, journeys: list) -> tuple:
    """PURE. sq-draft r8 (spec_22aec792 owner-advisor-approve-once): a journey that walks a list nothing seeded and
    never creates the item itself borrows the API create steps of the sibling journey (same actor, same list) that
    does — (sibling id, its API steps before its first {t.…} step). Screens are not set-up; ("", []) when none."""
    fe = journey.get("for_each") or {}
    for s in journeys or []:
        if s is journey or s.get("id") == journey.get("id"):
            continue
        if str((s.get("for_each") or {}).get("from") or "") != str(fe.get("from") or "") \
                or str(s.get("actor") or "owner") != str(journey.get("actor") or "owner"):
            continue
        pre = [st for st in _create_prefix(s) if st.get("method")]
        if any(str(st.get("method")).upper() in ("POST", "PUT") for st in pre):
            return str(s.get("id") or ""), pre
    return "", []


def _item_key(it: Any, fe: dict) -> str:
    k = js.lookup(it, fe.get("key") or "", None) if isinstance(it, dict) and fe.get("key") else None
    return json.dumps(it if k in (None, "") else k, sort_keys=True, ensure_ascii=False, default=str)


def _lazy_item(fe: dict, ctx: Ctx, before: Optional[set] = None, via: str = "") -> tuple:
    """(first item of the for_each list now, reason when still empty). The list is read only when a step needs it.
    sq-draft r8: the item the create step just made (not in `before`) is preferred over an older one."""
    m = re.match(r"^GET\s+(\S+)$", str(fe.get("from") or ""))
    st, doc = ctx.http("GET", js.interpolate(m.group(1), {"seed": ctx.seed}) if m else "/", None,
                       bool(fe.get("auth", False)))
    items = js.jpath(doc, fe.get("items") or "$") if st and 200 <= st < 300 else None
    if isinstance(items, list) and items:
        new = [x for x in items if _item_key(x, fe) not in (before or set())]
        return (new or items)[0], ""
    after = via or "the journey's own create step"
    return None, (f"{fe.get('from')} → HTTP {st}: {_server_why(st, doc, ctx) or _short(doc, 160)} "
                  f"(no items to walk, even after {after} ran)")


def _only_unbuilt(row: dict) -> bool:
    """sq-draft r7 (mainapp#7): every step of the row is a screen of a front the local copy does not build — nothing
    in it can be checked here, so the row is "not checkable on the local copy", never a product failure."""
    steps = row.get("steps") or []
    return bool(steps) and all(s.get("unreachable") and s.get("front_not_built") for s in steps) \
        and True


def run_row(journey: dict, item: Any, ctx: Ctx, *, inherited: Optional[dict] = None,
            lost: Optional[dict] = None, lazy: Optional[dict] = None, setup: Optional[list] = None,
            setup_from: str = "", before: Optional[set] = None) -> dict:
    fe = journey.get("for_each") or {}
    if isinstance(item, dict):
        key = str(js.lookup(item, fe.get("key") or "", "") or "")
        label = str(js.lookup(item, fe.get("label") or "", "") or key)
    else:
        key = label = "" if item is None else str(item)
    row = _row(journey, key, label)
    env = {"seed": ctx.seed, "t": item if item is not None else {}, **(inherited or {})}
    lost = dict(lost or {})     # sq-e2e r8: variable → the unreachable step that never produced it
    # sq-draft r8: the create step borrowed from a sibling journey runs first, shown as set-up
    steps = [{**st, "id": f"set-up from {setup_from}: {st.get('id') or st.get('kind')}"} for st in setup or []] \
        + list(journey.get("steps") or [])
    via = f"the create step borrowed from journey {setup_from}" if setup else ""
    for i, step in enumerate(steps):
        sid = str(step.get("id") or step.get("kind"))
        need = _needs(step, lost)
        if lazy and not env["t"] and "{t." in json.dumps(step, ensure_ascii=False):
            env["t"], why = _lazy_item(lazy, ctx, before, via)
            env["t"] = env["t"] if env["t"] is not None else {}
            if why:
                row["steps"].append({"id": sid, "ok": False, "detail": why})
                row.update(ok=False, failed_step="for_each", reason=why)
                break
        if need:
            r = {"id": sid, "ok": True, "unreachable": True,
                 "detail": f"not run: needs {need}, which {lost[need]} could not create on the local copy"}
        else:
            try:
                r = run_step(step, env, ctx, row)
                if not r.get("ok") and str(row.get("actor") or "") == "visitor" and step.get("kind") == "walk":
                    r = earlier_steps_walk(r, step, steps[i + 1:], env) or r     # sq-e2e r12
            except Exception as e:  # noqa: BLE001
                log.debug("journey.ignored", at="walk.py:291", error=type(e).__name__)
                r = {"id": sid, "ok": False, "detail": f"{type(e).__name__}: {str(e)[:200]}"}
        row["steps"].append(r)
        if r.get("unreachable"):
            row["unreachable"].append({"id": r["id"], "detail": r["detail"]})
            for v in (step.get("save") or {}) if isinstance(step.get("save"), dict) else {}:
                if v not in env:
                    lost.setdefault(v, lost.get(need, r["id"]) if need else r["id"])
            continue
        if not r["ok"]:
            row.update(ok=False, failed_step=r["id"], reason=r["detail"])
            break
    if row["ok"] and row["unreachable"] and not any(s.get("ok") and not s.get("unreachable") for s in row["steps"]) \
            and _only_unbuilt(row):
        row["not_checkable"] = row["unreachable"][0]["detail"]
    elif row["ok"] and row["unreachable"] and not any(s.get("ok") and not s.get("unreachable") for s in row["steps"]):
        row.update(ok=False, failed_step=row["unreachable"][0]["id"], reason=row["unreachable"][0]["detail"])
    row["vars"] = {k: v for k, v in env.items() if k not in ("seed", "t") and isinstance(v, (str, int, float, bool))}
    row["lost"] = lost
    return row


def run(spec_doc: dict, ctx: Ctx) -> list:
    """Every journey × item → rows. A visitor journey with after=<owner journey> walks
    each owner row's result (its saved vars); a failed owner row fails the visitor row
    without walking ("not walked: the owner journey failed at <step>")."""
    rows: list = []
    by_journey: dict = {}
    seeded: dict = {}       # sq-draft r8: for_each source → did the seed itself fill it (first read of this run)
    journeys = (spec_doc or {}).get("journeys") or []
    try:
        ctx.used_vars = used_vars(spec_doc)
    except AttributeError:
        log.debug("journey.ignored", at="walk.py:run.used_vars", error="AttributeError")
    for j in (spec_doc or {}).get("journeys") or []:
        out: list = []
        try:
            if j.get("after") and j["after"] in by_journey:
                for prow in by_journey[j["after"]]:
                    if not prow["ok"]:
                        r = _row(j, prow["key"], prow["label"])
                        r.update(ok=False, failed_step="(owner)",
                                 reason=f"not walked: the owner journey failed at {prow['failed_step']}")
                        out.append(r)
                        continue
                    out.append(run_row({**j, "for_each": {"key": "key", "label": "label"}},
                                       {"key": prow["key"], "label": prow["label"]}, ctx, inherited=prow.get("vars"),
                                       lost=prow.get("lost")))
            elif j.get("for_each"):
                fe = j["for_each"]
                m = re.match(r"^GET\s+(\S+)$", str(fe.get("from") or ""))
                st, doc = ctx.http("GET", js.interpolate(m.group(1), {"seed": ctx.seed}) if m else "/", None,
                                   bool(fe.get("auth", False)))
                items = js.jpath(doc, fe.get("items") or "$") if st and 200 <= st < 300 else None
                was_seeded = seeded.setdefault(str(fe.get("from") or ""), bool(isinstance(items, list) and items))
                own = _creates_before_item(j)
                bid, borrowed = ("", []) if own else borrowed_create(j, journeys)
                if isinstance(items, list) and not was_seeded and (own or borrowed):
                    # sq-draft r8: nothing seeded → the journey's (or its sibling's) create step runs first and the
                    # item it made is walked — never one an earlier journey left behind
                    out.append(run_row(j, None, ctx, lazy=fe, setup=borrowed, setup_from=bid,
                                       before={_item_key(x, fe) for x in items}))
                elif isinstance(items, list) and not items and own:
                    out.append(run_row(j, None, ctx, lazy=fe))
                elif not isinstance(items, list) or not items:
                    r = _row(j, "(list)", str(fe.get("from")))
                    r.update(ok=False, failed_step="for_each",
                             reason=f"{fe.get('from')} → HTTP {st}: {_server_why(st, doc, ctx) or _short(doc, 160)} "
                                    "(no items to walk)")
                    out.append(r)
                else:
                    for it in items[: int(fe.get("max") or MAX_ROWS)]:
                        out.append(run_row(j, it, ctx))
            else:
                out.append(run_row(j, None, ctx))
        except Exception as e:  # noqa: BLE001
            log.debug("journey.ignored", at="walk.py:337", error=type(e).__name__)
            r = _row(j, "", "")
            r.update(ok=False, failed_step="runner", reason=f"{type(e).__name__}: {str(e)[:200]}")
            out.append(r)
        by_journey[j.get("id")] = out
        rows += out
    return rows


__all__ = ["http_call", "rule_errors", "unsettable", "Ctx", "run_step", "run_row", "run"]
