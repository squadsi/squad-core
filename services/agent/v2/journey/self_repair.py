"""v2/journey/self_repair.py — Squad repairs its own ❌ before anyone sees it (sq-pr-quality, owner 2026-11-22).

Example Studyportal#259 (spec_a9efab75, 11-22): a FRONT-only template fix (two Angular files) came back 0/4 ✅ and the
PR body told the owner to «review the ❌ rows, then ask Squad to fix them». Every ❌ was Squad's own test, not the PR:
three member steps called GET /api/b2blibrary/quizzofcourse/{id} — an ADMIN route of v1API that needs the
Admin/Courses → CourseManagement permission (isUserPermitted in B2BCourseController) and that the student portal
never calls — so the seeded member got «400 No Permissions» by design; the owner step hit a NullReference in
getQuizzOfaCourse that is already on main (v1API was not changed by the request at all). And the PR's own repo
(Studyportal) was never even cloned: _workspace_repos kept the first 6 projects by name.

Now every ❌ is classified before the result is kept (PURE triage):

* code_bug      — a failure the PR's code can cause (a ui step, or an API step served by a repo the request changed).
                  Squad fixes the PR itself (code_repair: the same bounded, scope-locked fixer as the CI auto-repair —
                  only existing non-test PR files, no new / deleted files, commit + push on the same branch), then
                  walks the journeys again.
* env_auth      — Squad's own test setup: a permission denial for a role the changed code really calls the route
                  with → the step is walked again as the seeded owner (who holds every grant of the seed).
* invalid_step  — Squad's own test was wrong: a member / visitor calling a route that needs a permission (read from
                  the code, e.g. an admin module) that the changed front never calls → the step is dropped.
* pre_existing  — an API step served ONLY by repos the request did not change: the same call fails the same way on
                  main, so it says nothing about this PR → dropped from the verdict, named in the notes.

sq-journey-truth (owner 2026-11-23, spec_a52cb12c acmev1#154 + sso#61): the one ❌ was Squad's own step —
it sent {"refreshToken": …} to POST /Account/twofactor and expected 401 «Invalid token», while sso#61's ONE changed
line deliberately answers a body without email / code with 400 «email and code are required». The loop called it a
code bug, picked the OTHER PR (acmev1#154, the "back" of the recipe, already merged) and stopped after 0 rounds;
the owner got «⚠️ the user journey failed». Measured 11-21…11-23: 1 of 15 requests ended ✅; the biggest class of ❌
was Squad's own expectation, not the product. journey-truth (default on; "off" = before) adds two categories:

* stale_expect  — the answer the step got is written, word for word, in the ADDED lines of this request's own PR
                  (the message / error code the change introduces): the step expected the behaviour the change
                  deliberately replaces → dropped, named under the table. Never "fixed" back into the code.
* guessed_field — the status was the expected one, only an answer field Squad guessed is absent (null) from the
                  answer → the step is walked again judged on its status (the guessed field is not asserted).
and the code repair targets the PR of the repo that SERVED the failing call (sso#61), never another PR.

Bounded: at most SQ_JOURNEY_SELF_REPAIR_MAX (default 2) re-walks and CODE_MAX (2) code repairs per PR. What Squad
did is stored on the record (self_repair) and shown under the table; only what is still red after that holds the
PR. Flags (default on; "off" = before): journey-self-repair, journey-code-repair, journey-pr-repos-first.
Never raises.
"""
from __future__ import annotations

import copy
import os
import re
import shutil
from typing import Any, Callable, Optional

from observability.logging import get_logger

log = get_logger("squadcode.journey.self_repair")

MAX_FLAG = "SQ_JOURNEY_SELF_REPAIR_MAX"
CODE_MAX = 2
ATTEMPTS_KEY = "journey_code_repair"
_OFF = ("0", "off", "false", "no")

CODE, ENV, INVALID, PRE = "code_bug", "env_auth", "invalid_step", "pre_existing"
STALE, GUESSED = "stale_expect", "guessed_field"
UNCONF = "test_config"      # the test copy has no secret of an outside service
OFF = "off_change"          # the step called a route this change does not touch
SETUP = "setup_incomplete"  # Squad's own setup did not build what a code rule needs first
# wrong (no body / no file on a write, a required parameter it never sent, its own login not accepted) says nothing
# about the change. journey-failure-classify (default on; "off" = before): such a step is a probe error — internal
# only: never repaired, never counted, never named to the owner (not even under the PR table).
PROBE = "probe_error"
_PROBE_ST = (400, 411, 413, 415, 422)
_REQ_PARAM_RX = re.compile(
    r"(?:^|[\s'\"`(])([A-Za-z_][\w.\[\]-]{0,60})['\"`)]?\s+(?:is|are|was)\s+(?:required|missing|mandatory)\b"
    r"|\b(?:missing|required)\s+(?:required\s+)?(?:query\s+)?(?:parameter|param|field|argument|value)s?\s*[:=]?\s*['\"`]?"
    r"([A-Za-z_][\w.-]{0,60})", re.I)
_EMPTY_INPUT_RX = re.compile(
    r"\b(?:file|upload|body|payload|content|form|multipart|request)\b[^.;]{0,40}\b(?:is\s+)?(?:empty|missing|required|"
    r"not\s+(?:provided|found|sent)|no\s+content)\b|\bno\s+(?:file|files|body|content)\b|\bnon-empty request body\b|"
    r"\bunsupported media type\b|\bmultipart\b", re.I)
_RULE_CODE_RX = re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)*_(?:required|missing|empty|not_found)\b")
_WRITE_M = ("POST", "PUT", "PATCH")
_SECRET_KEY_RX = re.compile(r"(?i)(secret|api_?key|access_?key|private_?key|token|password|webhook)")
_LOW_ROLES = ("member", "visitor", "anonymous", "guest", "student", "user")

_STEP_RX = re.compile(r"^(?:([\w.-]+) )?(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS) (\S+) → HTTP (\d{3})(?:(?::\s*|\s+)(.*))?$", re.S)
_DENY_RX = re.compile(r"no permissions?\b|not permitted|permission denied|\bforbidden\b|unauthori[sz]ed|"
                      r"access (?:is )?denied|not allowed|insufficient (?:permission|privilege|role)|"
                      r"you do not have (?:the )?(?:permission|access)", re.I)


def _flag(name: str, default: str = "on", tenant_id: str = "") -> str:
    try:
        from flags.service import env_or_flag  # noqa: PLC0415
        return str(env_or_flag(name, default, tenant_id=tenant_id or None) or default).strip().lower()
    except Exception as e:  # noqa: BLE001 — flag store down → default
        log.debug("self_repair.flag_read_failed", flag=name, error=type(e).__name__)
        return str(os.getenv(name, default) or default).strip().lower()


def enabled(tenant_id: str = "") -> bool:
    return True


def truth_on(tenant_id: str = "") -> bool:
    return True


def code_on(tenant_id: str = "") -> bool:
    return True


def classify_on(tenant_id: str = "") -> bool:
    return True


def _sent_names(jstep: dict, path: str) -> set:
    """PURE. Lower-case names the checker really sent: query keys, path segments and body keys (nested too)."""
    out: set = set()
    q = str(path or "").split("?", 1)
    for part in (q[1] if len(q) > 1 else "").split("&"):
        if part:
            out.add(part.split("=", 1)[0].lower())
    out |= {s.lower() for s in str(q[0]).split("/") if s}

    def walk(b: Any) -> None:
        if isinstance(b, dict):
            for k, v in b.items():
                out.add(str(k).lower())
                walk(v)
        elif isinstance(b, list):
            for v in b[:20]:
                walk(v)
    walk((jstep or {}).get("body"))
    return out


def probe_error(p: dict, jstep: Optional[dict], actor: str = "") -> str:
    """PURE. Why a failed API step is the CHECKER's own malformed request ('' = it is not): the change was never
    really exercised. Only 4xx answers that name what the request lacked — a 5xx or a well-formed request that got a
    wrong answer is never a probe error.
      * a write (POST/PUT/PATCH) sent with no body at all → any 400/411/413/415/422 (D: «400 File is empty»);
      * the answer says a file / body / upload is empty or missing (the checker cannot send files);
      * the answer says a parameter is required and the checker did not send it (A: «path is required»);
      * 401 on a step the checker was supposed to send logged in (its own login was not accepted)."""
    try:
        st = int((p or {}).get("status") or 0)
        if not p or st < 400 or st >= 500:
            return ""
        js = jstep or {}
        method = str(p.get("method") or js.get("method") or "GET").upper()
        msg = str(p.get("message") or "")
        if st == 401 and js.get("auth", True) and str(actor or "").lower() not in ("visitor", "anonymous", "guest"):
            return "the checker's own login was not accepted (401), so the change was never reached"
        if st not in _PROBE_ST or _RULE_CODE_RX.search(msg):      # a named code rule (steps_required) is the product's
            return ""
        body = js.get("body")
        no_body = body is None or (isinstance(body, (dict, list, str)) and not body)
        if method in _WRITE_M and no_body and (st in (411, 415) or _EMPTY_INPUT_RX.search(msg)):
            return f"the checker sent {method} {p.get('path')} with no body, so the server refused the request itself"
        if _EMPTY_INPUT_RX.search(msg):
            return "the checker could not send the file / body this call needs (it only sends JSON)"
        sent = _sent_names(js, str(p.get("path") or js.get("path") or ""))
        for m in _REQ_PARAM_RX.finditer(msg):
            name = (m.group(1) or m.group(2) or "").strip(".-").lower()
            leaf = re.split(r"[.\[\]]", name)[-1] if name else ""
            if name and name not in ("it", "this", "that", "value", "field", "parameter", "request") \
                    and name not in sent and leaf not in sent:
                return f"the checker did not send the required «{name}», so the server refused the request itself"
        return ""
    except Exception as e:  # noqa: BLE001
        log.debug("self_repair.probe_error_failed", error=type(e).__name__)
        return ""


def max_rounds(tenant_id: str = "") -> int:
    try:
        return max(0, min(4, int(_flag(MAX_FLAG, "2", tenant_id) or 2)))
    except ValueError:
        log.debug("self_repair.bad_max")
        return 2


# ── PURE helpers ─────────────────────────────────────────────────────────
def repo_of(url: str) -> str:
    m = re.search(r"(?:github\.com|local:/)/([^/\s]+/[^/\s]+)/pull/\d+", str(url or ""))   # + the local git host
    return m.group(1) if m else ""


def pr_repo_names(prs: Any) -> set:
    """PURE. {lower-case short repo name} of every PR of the request."""
    return {repo_of(str((p or {}).get("url") or "")).split("/")[-1].lower()
            for p in prs or [] if isinstance(p, dict) and repo_of(str(p.get("url") or ""))}


def pr_first(rows: list, prs: Any, tenant_id: str = "") -> list:
    """PURE (+flag). The workspace repos with the PRs' own repos FIRST, so the 6-repo cap never drops the repo the
    change is in (Studyportal#259 was the 7th project by name and was never cloned). Stable otherwise."""
    want = {repo_of(str((p or {}).get("url") or "")).lower() for p in prs or [] if isinstance(p, dict)}
    return sorted(rows or [], key=lambda r: 0 if str(r[0]).lower() in want else 1)


def unconfigured_secret(p: dict) -> str:
    """PURE. The outside-service secret a failed call says is not configured in the test copy ('' when none):
    «Stripe:Funnel:SecretKey is not configured for mode 'test'» → «Stripe:Funnel:SecretKey». spec_6c22aa7fa587461c
    (Alex 2026-11-24): the only journey of a checkout change failed on that line — the test copy never holds the
    academy's payment-provider secret, so the step says nothing about the change, yet it held both PRs."""
    try:
        if not p or int(p.get("status") or 0) < 400:
            return ""
        from v2.journey.required import missing_from_log  # noqa: PLC0415
        msg = str(p.get("message") or "")
        keys = [k for k, _n in missing_from_log(msg)]
        if not keys:
            m = re.search(r"([A-Za-z][\w.]*(?::[\w.]+)+|[A-Z][A-Z0-9_]{3,})\s+(?:is|was)\s+not\s+(?:configured|set)", msg)
            keys = [m.group(1)] if m else []
        return next((k for k in keys if _SECRET_KEY_RX.search(k)), "")
    except Exception as e:  # noqa: BLE001
        log.debug("self_repair.unconfigured_failed", error=type(e).__name__)
        return ""


def parse_step(detail: Any) -> dict:
    """PURE. «[service ]GET /x/1 → HTTP 400: No Permissions» → {service, method, path, status, message} ({} when not
    an API result). service = the started service that served the call (sso, b2bService …); '' = the main back end."""
    m = _STEP_RX.match(str(detail or "").strip())
    if not m:
        return {}
    return {"service": m.group(1) or "", "method": m.group(2), "path": m.group(3), "status": int(m.group(4)),
            "message": (m.group(5) or "").strip()}


def denied(p: dict) -> bool:
    st = int(p.get("status") or 0)
    return st in (401, 403) or (400 <= st < 500 and bool(_DENY_RX.search(str(p.get("message") or ""))))


def literal_segments(path: str) -> list:
    """PURE. «/api/b2blibrary/quizzofcourse/502?x=1» → ['api', 'b2blibrary', 'quizzofcourse'] (no ids / params)."""
    segs = [s for s in str(path or "").split("?")[0].split("/") if s]
    return [s for s in segs if not re.fullmatch(r"\d+|[0-9a-f-]{16,}|\{[^}]*\}", s, re.I)]


_BUT_RX = re.compile(r"^but (\{.*\}) \(expected ", re.S)


def absent_fields(p: dict) -> list:
    """PURE. «… → HTTP 401 but {"$.error": null} (expected {...})»: the status was right and every asserted answer
    field is ABSENT → those field paths ([] = not that case: a field had a different value, or no such detail)."""
    m = _BUT_RX.match(str((p or {}).get("message") or ""))
    if not m:
        return []
    try:
        import json  # noqa: PLC0415
        shown = json.loads(m.group(1))
    except ValueError as e:
        log.debug("self_repair.shown_unreadable", error=type(e).__name__)
        return []
    if not isinstance(shown, dict) or not shown or any(v is not None for v in shown.values()):
        return []
    return [str(k) for k in shown]


def answer_literals(st: dict, p: dict) -> list:
    """PURE. The distinctive texts of a failed answer (message, error codes / messages), ≥ 8 chars."""
    out: list = []
    msg = str((p or {}).get("message") or "")
    if msg and not msg.startswith("but "):
        out += [x.strip() for x in re.split(r";\s*", msg)]
    for e in (st or {}).get("errors") or []:
        if isinstance(e, dict):
            out += [str(e.get("message") or "").strip(), str(e.get("rule") or "").strip()]
    seen: list = []
    for x in out:
        if len(x) >= 8 and x not in seen:
            seen.append(x)
    return seen[:6]


def written_by_change(lits: list, added: str) -> str:
    """PURE. The first literal that appears QUOTED in the change's added lines ('' = none)."""
    a = str(added or "")
    for x in lits or []:
        if f'"{x}"' in a or f"'{x}'" in a or f"`{x}`" in a:
            return x
    return ""


def setup_rule(p: dict, actor: str) -> str:
    """PURE. The code rule a write call of the owner / member was refused on («steps_required»), '' when not that case:
    HTTP 400 / 409 / 422 whose answer names a «<thing>_required» rule — the record Squad's journey built is not complete
    (spec_6c22aa7fa587461c: PATCH /v1/funnels/1/status?publish=true → 422 steps_required)."""
    try:
        if not p or int(p.get("status") or 0) not in (400, 409, 422) or str(p.get("method") or "") not in _WRITE_M:
            return ""
        if str(actor or "").lower() not in ("owner", "member"):
            return ""
        m = _RULE_CODE_RX.search(str(p.get("message") or ""))
        return m.group(0) if m else ""
    except Exception as e:  # noqa: BLE001
        log.debug("self_repair.setup_rule_failed", error=type(e).__name__)
        return ""


def split_rederive(journeys: Any) -> tuple:
    """PURE. (journeys, failures): a {"rederive": [...]} request from a self-repair round means the journeys are
    derived again from the code (journeys=None), told which call failed on which rule."""
    if isinstance(journeys, dict) and journeys.get("rederive"):
        return None, [str(x) for x in journeys.get("rederive") or []][:6]
    return journeys, None


def fkw(journeys: Any) -> dict:
    """PURE. spec.derive's failures kwarg for a re-derive request ({} otherwise)."""
    f = split_rederive(journeys)[1]
    return {"failures": f} if f else {}


def _spec_step(rec: dict, journey: str, step_id: str) -> dict:
    for j in (rec.get("spec") or {}).get("journeys") or []:
        if str(j.get("id")) == journey:
            for s in j.get("steps") or []:
                if str(s.get("id")) == step_id:
                    return s
    return {}


def _rscope():
    from v2.journey import route_scope  # noqa: PLC0415
    return route_scope


def triage(rec: dict, *, pr_repos: set, back_repos: set, added: Optional[dict] = None,
           truth: bool = False, setup: bool = False, classify: bool = False) -> list:
    """PURE. One entry per failed journey (its first failing step): category + the reason in plain words.
    added = {short repo name: the PR's added lines}."""
    out: list = []
    prl = {p.lower() for p in pr_repos or set()}
    back_changed = (not back_repos) or bool({b.lower() for b in back_repos} & prl)
    for row in rec.get("rows") or []:
        if not isinstance(row, dict) or row.get("ok") or row.get("not_checkable"):
            continue
        st = next((s for s in row.get("steps") or [] if isinstance(s, dict) and not s.get("ok")), None)
        if not st:
            continue
        jstep = _spec_step(rec, str(row.get("journey")), str(st.get("id")))
        kind = str(jstep.get("kind") or "api")
        p = parse_step(st.get("detail"))
        actor = str(row.get("actor") or "").lower()
        e = {"journey": str(row.get("journey")), "step": str(st.get("id")), "actor": actor, "kind": kind,
             "service": (p.get("service") or "") if p else "",
             "call": f"{p['method']} {p['path']}" if p else "", "status": p.get("status") if p else None,
             "message": (p.get("message") or "")[:200] if p else str(st.get("detail") or "")[:200],
             "requires": str(st.get("requires") or "")[:200], "called_by": list(st.get("called_by") or [])[:4]}
        called_by_pr = any(str(c).split(":")[0].lower() in prl for c in e["called_by"])
        served_changed = (p["service"].lower() in prl) if p and p.get("service") else back_changed
        serving = (p.get("service") or "").lower() if p else ""
        own = "\n".join(v for k, v in (added or {}).items() if not serving or k.lower() == serving) if truth else ""
        lit = written_by_change(answer_literals(st, p), own) if truth and p and kind == "api" else ""
        gone = absent_fields(p) if truth and p and kind == "api" else []
        probe = probe_error(p, jstep, actor) if classify and kind == "api" and p else ""
        if kind != "api" or not p:
            e.update(category=CODE, why="a page step failed on the code of this pull request")
        elif _rscope().on() and _rscope().off_change(e["call"], e["service"], rec.get("changed_routes")):
            e.update(category=OFF, why="the step called a route this change does not touch, so it says nothing "
                                       "about this change (it is never counted or repaired)")
        elif probe:
            e.update(category=PROBE, why=probe)
        elif lit and served_changed:
            e.update(category=STALE, answer=lit[:120],
                     why=f"the answer «{lit[:80]}» is exactly what this change was written to return — the step "
                         "expected the behaviour the change replaces")
        elif gone and served_changed:
            e.update(category=GUESSED, fields=gone[:6],
                     why="the status was the expected one; only an answer field Squad guessed is absent")
        elif setup and setup_rule(p, actor):
            e.update(category=SETUP, answer=setup_rule(p, actor),
                     why=f"Squad's test built the record without what the code's rule «{setup_rule(p, actor)}» needs "
                         "first — the journey is written again with that part created before this call")
        elif denied(p) and actor in _LOW_ROLES and not called_by_pr:
            e.update(category=INVALID,
                     why=("the route needs a permission the " + actor + " role does not have"
                          + (f" ({e['requires']})" if e["requires"] else "")
                          + " and the changed code never calls it as that role"))
        elif unconfigured_secret(p):
            e.update(category=UNCONF, requires=unconfigured_secret(p)[:120],
                     why="the test copy has no secret for this outside service, so the step cannot run here; it "
                         "says nothing about the change")
        elif denied(p):
            e.update(category=ENV, why="our seeded test user lacked the permission the route checks"
                     + (f" ({e['requires']})" if e["requires"] else ""))
        elif not served_changed:
            e.update(category=PRE, why="the back end that serves this call is not changed by this request, so the "
                     "same call fails the same way without this change")
        else:
            e.update(category=CODE, why="the call failed on a back end this request changes")
        out.append(e)
    return out


def rewrite(journeys: list, tri: list) -> tuple:
    """PURE. (new journeys, dropped entries). invalid / pre-existing steps are dropped; an env_auth step of a low role
    is walked as the owner (seeded with every grant); an owner's env_auth step is dropped (named in the notes)."""
    new = copy.deepcopy([j for j in journeys or [] if isinstance(j, dict)])
    dropped: list = []
    owner_calls = {(str(s.get("method") or "").upper(), str(s.get("path") or ""))
                   for j in new if str(j.get("actor") or "") == "owner" for s in j.get("steps") or []}
    for t in tri or []:
        if t.get("category") in (CODE, SETUP):
            continue
        j = next((x for x in new if str(x.get("id")) == t["journey"]), None)
        step = next((s for s in (j or {}).get("steps") or [] if str(s.get("id")) == t["step"]), None)
        if step is None:
            continue
        if t["category"] == GUESSED:      # the same step, judged on its status (the guessed field is not asserted)
            gone = set(t.get("fields") or [])
            step["expect"] = {k: v for k, v in (step.get("expect") or {}).items() if k.lstrip("!") not in gone}
            dropped.append({**t, "action": "re_expected"})
            continue
        j["steps"] = [s for s in j["steps"] if s is not step]
        if t["category"] == ENV and t.get("actor") in _LOW_ROLES:
            key = (str(step.get("method") or "").upper(), str(step.get("path") or ""))
            if key not in owner_calls:
                owner_calls.add(key)
                new.append({"id": f"{t['journey']}-as-owner"[:80], "actor": "owner",
                            "title": str(j.get("title") or t["journey"]), "steps": [step]})
            dropped.append({**t, "action": "walked_as_owner"})
        else:
            dropped.append({**t, "action": "dropped"})
    return [j for j in new if j.get("steps")], dropped


# ── permission facts from the code (read before the clones are removed) ──
_PERM_RX = re.compile(r"(parentModules?|subModules?|levelOfPermissions?)\s*=\s*new\s+[\w\[\]<>]+\s*\{([^}]*)\}", re.S)
_AUTH_RX = re.compile(r"\[Authorize\(([^)]*)\)\]|HasPermission\(([^)]*)\)|@(?:PreAuthorize|RolesAllowed)\(([^)]*)\)|"
                      r"Depends\((?:require_\w+|\w*(?:admin|role|perm)\w*)\)", re.I)
_CODE_EXT = (".cs", ".py", ".ts", ".js", ".java", ".go", ".php", ".rb", ".kt")
_SKIP_DIRS = ("node_modules", ".git", "bin", "obj", "dist", "build", ".angular", "__pycache__", "vendor", "wwwroot")


def _walk_files(root: str, limit: int = 20000):
    n = 0
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in _SKIP_DIRS]
        for f in files:
            if f.endswith(_CODE_EXT):
                n += 1
                if n > limit:
                    return
                yield os.path.join(d, f)


def requirement_in(text: str, seg: str) -> str:
    """PURE. The permission a route handler checks, read from the code right after the attribute naming seg."""
    i = text.find(f'"{seg}')
    if i < 0:
        i = text.find(f"'{seg}")
    if i < 0:
        return ""
    win = text[i:i + 2500]
    nxt = re.search(r"\[Http(?:Get|Post|Put|Patch|Delete)\(", win[20:])
    win = win[:20 + nxt.start()] if nxt else win
    parts = []
    for name, body in _PERM_RX.findall(win):
        vals = [v.strip().strip('"').split(".")[-1] for v in body.split(",") if v.strip()]
        if vals and not name.lower().startswith("level"):
            parts.append("/".join(vals[:4]))
    if parts:
        return " → ".join(parts)
    m = _AUTH_RX.search(win)
    return re.sub(r"\s+", " ", m.group(0))[:120] if m else ""


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        log.debug("self_repair.unreadable", path=path[-80:])
        return ""


def facts_for(run_dir: str, seg: str) -> tuple:
    """(permission the handler checks, [front files calling the route]) for one route segment, from the clones."""
    req, callers = "", []
    for repo in sorted(os.listdir(run_dir)):
        root = os.path.join(run_dir, repo)
        if not os.path.isdir(root):
            continue
        for f in _walk_files(root):
            t = _read(f)
            if seg not in t:
                continue
            if f.endswith((".ts", ".js")) and (f"/{seg}" in t or f"'{seg}" in t or f'"{seg}' in t):
                callers.append(f"{repo}:{os.path.relpath(f, root)}")
            elif not req:
                req = requirement_in(t, seg)
    return req, callers


def annotate(run_dir: str, rec: dict) -> None:
    """For every failed API step: the permission its handler checks (requires) and the front files that call the
    route (called_by), read from the clones in run_dir. Never raises."""
    try:
        if not isinstance(rec, dict) or not os.path.isdir(run_dir):
            return
        cache: dict = {}
        for row in rec.get("rows") or []:
            for st in (row.get("steps") or []) if isinstance(row, dict) else []:
                p = parse_step(st.get("detail")) if isinstance(st, dict) and not st.get("ok") else {}
                segs = literal_segments(p.get("path", "")) if p else []
                if not segs:
                    continue
                if segs[-1] not in cache:
                    cache[segs[-1]] = facts_for(run_dir, segs[-1])
                req, callers = cache[segs[-1]]
                if req:
                    st["requires"] = req
                if callers:
                    st["called_by"] = callers[:4]
    except Exception as e:  # noqa: BLE001
        log.warning("self_repair.annotate_failed", error=type(e).__name__)


def cleanup(run_dir: str, rec: Any) -> None:
    """run.py's finally: read the permission facts first, then remove the customer code copies."""
    if isinstance(rec, dict) and rec.get("status") == "failed":
        annotate(run_dir, rec)
    if os.path.isdir(run_dir):
        shutil.rmtree(run_dir, ignore_errors=True)       # customer code copies never stay


# ── the loop ─────────────────────────────────────────────────────────────
def back_repos_of(spec_id: str) -> set:
    """{short names of the back-end / service repos} from the stored journey recipe of the spec's workspace."""
    try:
        from v2.journey import run as jr  # noqa: PLC0415
        from v2.spec import get_spec  # noqa: PLC0415
        spec = get_spec(spec_id) or {}
        recipe = jr._stored_recipe([p for _g, _b, p in jr._workspace_repos(spec)]) or {}
        out = {str((recipe.get("back") or {}).get("repo") or "")}
        out |= {n for n, i in (recipe.get("repos") or {}).items() if isinstance(i, dict) and i.get("kind") == "back"}
        return {x for x in out if x}
    except Exception as e:  # noqa: BLE001
        log.warning("self_repair.back_repos_failed", error=type(e).__name__)
        return set()


async def _one_round(rec: dict, tri: list, ctx: dict) -> Optional[list]:
    """The fix of one round: the new journeys to walk, or None = stop (nothing Squad can still do)."""
    js = (rec.get("spec") or {}).get("journeys") or []
    setup = [t for t in tri if t["category"] == SETUP]
    if setup and not ctx.get("rederived"):
        # Squad's own setup was incomplete → the journeys are derived again from the code,
        # told which call failed on which rule (ONE re-derive per run; still red after it → judged as before)
        ctx["rederived"] = True
        ctx["actions"].append({"kind": "setup_rederive", "ok": True, "why": ",".join(t["answer"] for t in setup)[:200]})
        ctx["dropped"] += [{**t, "action": "rederived"} for t in setup]
        return {"rederive": [f"{t['call']} → HTTP {t['status']}: {t['message']} (journey {t['journey']}, step "
                             f"{t['step']})" for t in setup]}
    new_js, drop = rewrite(js, tri)
    if _rscope().on() and any(t["category"] == OFF for t in tri):     # what is left must still test the change
        keep = [j for j in new_js if _rscope().proves(j, rec.get("changed_routes"))]
        drop += [{"journey": str(j.get("id")), "step": "", "actor": str(j.get("actor") or ""), "category": OFF,
                  "action": "dropped", "why": "nothing left in it tests a route this change touches"}
                 for j in new_js if j not in keep]
        new_js = keep
    code = [t for t in tri if t["category"] == CODE]
    if code:
        if not code_on(ctx["tenant_id"]):
            return None
        res = await ctx["repair"](ctx["spec_id"], ctx["tenant_id"], ctx["prs"], code, rec, ctx["backs"])
        ctx["actions"].append({"kind": "code_repair", **{k: res.get(k) for k in ("ok", "why", "pr", "sha", "changed")
                                                         if res.get(k) is not None}})
        if not res.get("ok"):
            # sq-journey-truth (spec_a52cb12c re-run 11:49): one unrepairable code row threw away the drops of
            # Squad's OWN wrong steps in the same round — the table then blamed the PR for them. Keep them.
            if not (truth_on(ctx["tenant_id"]) and drop and new_js != js):
                return None
            ctx["no_code"] = True
    elif new_js == js:
        return None
    ctx["dropped"] += drop
    return new_js


def _no_more_code(tri: list, ctx: dict) -> list:
    """After a failed code repair only Squad's own steps are fixed in later rounds (no second repair of the same)."""
    if ctx.get("rederived"):     # a second refusal on the same rule after the re-derive is judged as before
        tri = [dict(t, category=CODE, why="the call failed on a back end this request changes")
               if t.get("category") == SETUP else t for t in tri]
    return [t for t in tri if t.get("category") != CODE] if ctx.get("no_code") else tri


def pr_added_lines(prs: list, *, http_get: Optional[Callable] = None, token_for: Optional[Callable] = None) -> dict:
    """{short repo name: the '+' lines of the PR's diff} for every PR of the request (merged ones too). Never raises."""
    out: dict = {}
    try:
        if token_for is None:
            from v2.epics.merge_watch import _token_for as token_for  # noqa: PLC0415
        if http_get is None:
            import httpx  # noqa: PLC0415

            def http_get(url, headers):
                return httpx.get(url, headers=headers, timeout=20).json()
        for p in prs or []:
            m = re.search(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)", str((p or {}).get("url") or ""))
            if not m:
                continue
            tok = token_for(m.group(1)) or ""
            if not tok:
                continue
            hdr = {"Accept": "application/vnd.github+json", "Authorization": "token " + tok}
            files = http_get(f"https://api.github.com/repos/{m.group(1)}/pulls/{m.group(2)}/files?per_page=100", hdr)
            lines = [ln[1:] for f in files or [] if isinstance(f, dict)
                     for ln in str(f.get("patch") or "").splitlines() if ln.startswith("+") and not ln.startswith("+++")]
            short = m.group(1).split("/")[-1].lower()
            out[short] = (out.get(short, "") + "\n" + "\n".join(lines))[-200000:]
    except Exception as e:  # noqa: BLE001
        log.warning("self_repair.added_lines_failed", error=type(e).__name__)
    return out


def _truth_candidate(rec: dict) -> bool:
    """PURE. Any failed API step whose answer could be the change's own words or a guessed field."""
    for row in rec.get("rows") or []:
        if not isinstance(row, dict) or row.get("ok"):
            continue
        for st in row.get("steps") or []:
            if isinstance(st, dict) and not st.get("ok"):
                p = parse_step(st.get("detail"))
                if p and (answer_literals(st, p) or absent_fields(p)):
                    return True
                break
    return False


async def run_with_repair(run_for_spec: Callable, spec_id: str, verdict: dict, gate_rec: dict, *, runner=None,
                          tenant_id: str = "", repair: Optional[Callable] = None,
                          back_repos: Optional[set] = None, added_fn: Optional[Callable] = None) -> dict:
    """run_for_spec once, then — while it is red and the budget lasts — triage, fix (the PR's code / Squad's own
    test setup) and walk again. Returns the final record with rec["self_repair"]. Never raises."""
    rec = await run_for_spec(spec_id, verdict, gate_rec, runner=runner)
    try:
        if not isinstance(rec, dict):
            return rec
        prs = [p for p in (verdict or {}).get("prs") or [] if isinstance(p, dict)]
        ctx = {"spec_id": spec_id, "tenant_id": tenant_id, "prs": prs, "repair": repair or code_repair,
               "backs": back_repos if back_repos is not None else back_repos_of(spec_id), "actions": [], "dropped": []}
        pr_repos = pr_repo_names(prs)
        truth = True
        classify = True
        added: Optional[dict] = None
        rounds = 0
        while rec.get("status") == "failed" and rounds < max_rounds(tenant_id):
            if truth and added is None and _truth_candidate(rec):
                import asyncio  # noqa: PLC0415
                added = await asyncio.to_thread(added_fn or pr_added_lines, prs)
            tri = _no_more_code(triage(rec, pr_repos=pr_repos, back_repos=ctx["backs"], added=added, truth=truth,
                                       setup=True, classify=classify), ctx)
            if classify and tri and any(t["category"] == PROBE for t in tri) \
                    and all(t["category"] in (PROBE, OFF) for t in tri):
                # only the checker's own malformed requests (and untouched routes) failed —
                # the rows that ran are the verdict; nothing to repair, nothing to walk again, nothing to tell
                rec = prune(rec, tri)
                ctx["internal"] = ctx.get("internal", []) + tri
                log.info("self_repair.probe_pruned", spec_id=spec_id[:16], n=len(tri), status=rec.get("status"),
                         calls=",".join(f"{t['call']}→{t['status']}" for t in tri)[:200])
                break
            new_js = await _one_round(rec, tri, ctx) if tri else None
            if new_js is None:
                break
            rounds += 1
            if isinstance(new_js, dict):          # a re-derive request
                log.info("self_repair.rederive", spec_id=spec_id[:16], round=rounds, failures=len(new_js["rederive"]))
                nxt = await run_for_spec(spec_id, verdict, gate_rec, runner=runner, journeys=new_js)
                if not isinstance(nxt, dict) or nxt.get("status") not in ("passed", "failed"):
                    ctx["actions"].append({"kind": "rewalk_not_run", "why": str((nxt or {}).get("reason") or "")[:200]})
                    break
                rec = nxt
                continue
            if not new_js:
                rec = dict(rec, status="not_run", rows=[], reason=(
                    "every step Squad first wrote tested something this change does not touch; nothing left to walk"))
                if _rscope().on() and any(d.get("category") == OFF for d in ctx["dropped"]):
                    # no journey planned any more → no «could not run» hold either
                    rec["spec"] = {**(rec.get("spec") or {}), "journeys": [], "off_change": True}
                break
            log.info("self_repair.rewalk", spec_id=spec_id[:16], round=rounds, journeys=len(new_js))
            nxt = await run_for_spec(spec_id, verdict, gate_rec, runner=runner,
                                     journeys={"journeys": new_js, "problems": [], "source": "self_repair"})
            if not isinstance(nxt, dict) or nxt.get("status") not in ("passed", "failed"):
                ctx["actions"].append({"kind": "rewalk_not_run", "why": str((nxt or {}).get("reason") or "")[:200]})
                break
            rec = nxt
        if ctx.get("internal"):      # kept for Ops only — notes() never shows them, the owner never hears of them
            rec["probe_errors"] = [{k: t.get(k) for k in ("journey", "step", "actor", "call", "status", "category", "why")}
                                   for t in ctx["internal"][:12]]
        if ctx["actions"] or ctx["dropped"]:
            keys = ("journey", "step", "actor", "call", "status", "category", "why", "action", "requires", "answer")
            rec["self_repair"] = {"rounds": rounds, "actions": ctx["actions"][:6],
                                  "dropped": [{k: d.get(k) for k in keys} for d in ctx["dropped"][:12]]}
            log.info("self_repair.done", spec_id=spec_id[:16], status=rec.get("status"), rounds=rounds,
                     dropped=len(ctx["dropped"]), actions=len(ctx["actions"]))
    except Exception as e:  # noqa: BLE001
        log.warning("self_repair.loop_failed", spec_id=str(spec_id)[:16], error=f"{type(e).__name__}: {str(e)[:160]}")
    return rec


def prune(rec: dict, tri: list) -> dict:
    """PURE. The record without the journeys whose failing step is the checker's own (probe error) or on an untouched
    route: the rows that remain decide the status (passed when every one is ✅; none left → not run with no journey
    planned, so no «could not run» hold either)."""
    gone = {str(t.get("journey")) for t in tri or [] if t.get("category") in (PROBE, OFF)}
    rows = [r for r in rec.get("rows") or [] if isinstance(r, dict) and str(r.get("journey")) not in gone]
    out = dict(rec, rows=rows, items=len(rows), passed=sum(1 for r in rows if r.get("ok")))
    js = [j for j in (rec.get("spec") or {}).get("journeys") or [] if str((j or {}).get("id")) not in gone]
    out["spec"] = {**(rec.get("spec") or {}), "journeys": js}
    if rows and all(r.get("ok") or r.get("not_checkable") for r in rows):
        out.update(status="passed", reason="")
    elif not rows:
        out.update(status="not_run", reason="every failed step was Squad's own malformed request; nothing else to walk")
        out["spec"]["off_change"] = True
    return out


# ── code repair: the PR is fixed by Squad, on the same branch ────────────
def repair_brief(failures: list, pr_files: list, rec: dict) -> str:
    """PURE. The fixer's task: each failed journey step, verbatim, and the hard scope rules."""
    from v2.test_policy import is_test_path  # noqa: PLC0415
    allowed = sorted(f for f in pr_files or [] if not is_test_path(f))
    out = ["A user journey walked on a local full copy of the product FAILED on this pull request's code:", ""]
    for t in failures[:6]:
        out.append(f"- journey {t['journey']} ({t['actor']}), step {t['step']}: {t.get('call') or t['kind']}"
                   + (f" → HTTP {t['status']}" if t.get("status") else "")
                   + (f": {t['message']}" if t.get("message") else ""))
    tail = str(rec.get("stack_log") or "")[-1200:]
    if tail:
        out += ["", "Last lines of the back-end log:", tail]
    out += ["", "Find the cause in the code of this pull request and fix it with the smallest correct change.",
            "Rules (hard): edit only these existing files of this pull request: " + ", ".join(allowed[:40]) + ".",
            "Do not create, delete or rename files. Do not add or change tests. Do not run git."]
    return "\n".join(out)


def target_pr(prs: list, failures: list, backs: set) -> str:
    """PURE. The PR to repair: the only one, else the back-end PR for API failures / a front PR for page failures."""
    urls = [str(p.get("url") or "") for p in prs if p.get("url")]
    if len(urls) == 1:
        return urls[0]
    served = {str(t.get("service") or "").lower() for t in failures if t.get("service")}
    for u in urls:
        if repo_of(u).split("/")[-1].lower() in served:
            return u
    want_back = any(t.get("kind") == "api" for t in failures)
    bl = {b.lower() for b in backs or set()}
    for u in urls:
        if (repo_of(u).split("/")[-1].lower() in bl) == want_back:
            return u
    return urls[0] if urls else ""


def _bump_attempt(spec_id: str, pr_url: str) -> bool:
    """Record the attempt FIRST (a crash never loops); False when the per-PR cap is reached."""
    from v2.spec import get_spec, update_spec  # noqa: PLC0415
    an = (get_spec(spec_id) or {}).get("analysis") or {}
    tries = dict((an if isinstance(an, dict) else {}).get(ATTEMPTS_KEY) or {})
    if int(tries.get(pr_url) or 0) >= CODE_MAX:
        return False
    tries[pr_url] = int(tries.get(pr_url) or 0) + 1
    update_spec(spec_id, analysis={ATTEMPTS_KEY: tries})
    return True


async def code_repair(spec_id: str, tenant_id: str, prs: list, failures: list, rec: dict, backs: set, *,
                      gather_fn: Optional[Callable] = None, fixer: Optional[Callable] = None,
                      git: Optional[Callable] = None, push: Optional[Callable] = None,
                      ensure_ws: Optional[Callable] = None, ws_path: Optional[Callable] = None,
                      get_project: Optional[Callable] = None, bump: Optional[Callable] = None) -> dict:
    """ONE bounded fix of the PR for the failed journey steps (cap CODE_MAX per PR). Never raises."""
    import asyncio  # noqa: PLC0415

    from v2.orchestration import ci_red_autofix as cra  # noqa: PLC0415
    out: dict = {"ok": False, "why": "", "pr": "", "changed": []}
    git = git or cra._git
    try:
        failures = [t for t in failures if t.get("category") != PROBE]    # never "fix" the checker's own request
        if _rscope().on(tenant_id):     # never repair a route the request did not touch
            failures = [t for t in failures if not _rscope().off_change(t.get("call") or "", t.get("service") or "",
                                                                        (rec or {}).get("changed_routes"))]
            if not failures:
                out["why"] = "off_change"
                return out
        pr_url = target_pr(prs, failures, backs)
        out["pr"] = pr_url
        if not (bump or _bump_attempt)(spec_id, pr_url):
            out["why"] = "cap_reached"
            return out
        g = await asyncio.to_thread(gather_fn or cra.gather, pr_url)
        head, branch = str(g.get("head") or ""), str(g.get("branch") or "")
        pid = next((str(p.get("project_id") or "") for p in prs if p.get("url") == pr_url), "")
        if g.get("pr_state") != "open" or g.get("fork") or not head or not branch or not pid:
            out["why"] = "pr_not_repairable"
            return out
        import db  # noqa: PLC0415
        project = (get_project or db.get_project)(pid) or {}
        project = {**project, "tenant_id": project.get("tenant_id") or tenant_id}
        if ws_path is None:
            from v2.workspace_pool import workspace_path as ws_path  # noqa: PLC0415
        if ensure_ws is None:
            from v2.orchestration.spec_pipeline_v2 import _lheavy_ensure_workspace as ensure_ws  # noqa: PLC0415
        ws = ws_path(spec_id, pid)
        if not await ensure_ws(spec_id=spec_id, project_id=pid, project=project, branch=branch, force=True) or \
                (git(ws, "rev-parse", "HEAD").stdout or "").strip() != head:
            out["why"] = "workspace_not_at_head"
            return out
        from v2.test_policy import is_test_path  # noqa: PLC0415
        allowed = [f for f in g.get("pr_files") or [] if not is_test_path(f)]
        if fixer is None:
            from agent.ci.ratchet import _inline_fix as fixer  # noqa: PLC0415
        from cost import context as _cc  # noqa: PLC0415
        tok = _cc.update(spec_id=spec_id, tenant_id=tenant_id or None, project_id=pid)
        try:
            await fixer(cwd=ws, fix_task=repair_brief(failures, g.get("pr_files") or [], rec), project_id=pid)
        finally:
            _cc.reset(tok)
        if (git(ws, "rev-parse", "HEAD").stdout or "").strip() != head:
            git(ws, "reset", "--hard", head)
            out["why"] = "fixer_committed"
            return out
        chk = cra.check_changes(git(ws, "status", "--porcelain").stdout or "", allowed)
        out["changed"] = chk["changed"]
        sc = ((rec or {}).get("changed_scope") or {}).get(repo_of(pr_url).split("/")[-1]) or {}
        if chk["ok"] and sc and _rscope().on(tenant_id):    # the repair's hunks stay inside the changed routes
            bad = _rscope().repair_violations(git(ws, "diff", "-U0").stdout or "", sc, (rec or {}).get("changed_routes"))
            if bad:
                chk = {**chk, "ok": False, "violations": bad}
                log.warning("self_repair.out_of_scope_repair", spec_id=str(spec_id)[:16], hunks=",".join(bad)[:200])
        if not chk["ok"]:
            cra._revert(ws, git)
            out["why"] = "scope_violation" if chk["violations"] else "no_change"
            return out
        git(ws, "add", "--", *chk["changed"])
        c = git(ws, *__import__("branding").git_identity(), "commit", "-m",
                __import__("branding").commit_subject("repair the failing user journey on this PR (journey self-repair)", "fix"), timeout=120)
        sha = (git(ws, "rev-parse", "HEAD").stdout or "").strip()
        if getattr(c, "returncode", 1) != 0 or not sha or sha == head:
            out["why"] = "commit_failed"
            return out
        if push is None:
            from v2.orchestration.spec_pipeline_v2 import _lheavy_push_branch as push  # noqa: PLC0415
        ok, _err = await push(spec_id=spec_id, project_id=pid, project=project, branch=branch, expected_commit_sha=sha)
        out.update(ok=bool(ok), why="pushed" if ok else "push_failed", sha=sha[:12])
        return out
    except Exception as e:  # noqa: BLE001
        log.warning("self_repair.code_repair_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        out["why"] = f"error:{type(e).__name__}"
        return out
    finally:
        log.info("self_repair.code_repair", spec_id=str(spec_id)[:16], pr=out.get("pr"), ok=out.get("ok"),
                 why=out.get("why"), changed=",".join(out.get("changed") or [])[:200])


# ── what Squad did, for the PR body (fixed text, en + MSA) ───────────────
_CAT_EN = {OFF: "removed — it tested a route this change does not touch",
           INVALID: "removed — it tested a route this change does not use",
           PRE: "not counted — it fails the same way without this change", ENV: "our test setup was fixed",
           STALE: "removed — Squad's step expected the old answer that this change deliberately replaces",
           GUESSED: "walked again on its status — Squad had guessed an answer field that does not exist",
           UNCONF: "not counted — the test copy has no secret for this outside service",
           SETUP: "walked again — Squad's test had not built what the code's rule needs first; it does now"}
_CAT_AR = {OFF: "حُذفت — كانت تختبر مسارًا لا يمسّه هذا التعديل",
           INVALID: "حُذفت — كانت تختبر مسارًا لا يستخدمه هذا التعديل",
           PRE: "لم تُحتسب — تفشل بالطريقة نفسها دون هذا التعديل", ENV: "أُصلح إعداد الاختبار لدينا",
           STALE: "حُذفت — كانت خطوة Squad تتوقع الرد القديم الذي استبدله هذا التعديل عمدًا",
           GUESSED: "أُعيدت تجربتها على رمز الحالة — كان Squad قد خمّن حقلًا غير موجود في الرد",
           UNCONF: "لم تُحتسب — نسخة الاختبار لا تملك مفتاح هذه الخدمة الخارجية",
           SETUP: "أُعيدت تجربتها — لم يكن اختبار Squad قد أنشأ ما تشترطه قاعدة الشيفرة أولًا، وصار ينشئه الآن"}


def _actor_ar(a: str) -> str:
    try:
        from v2.journey.verdict import actor_ar  # noqa: PLC0415
        return actor_ar(a)
    except Exception as e:  # noqa: BLE001
        log.debug("self_repair.actor_ar_failed", error=type(e).__name__)
        return a


def notes(rec: Any, lang: str = "en") -> list:
    """PURE. «🔧 What Squad fixed itself» lines under the journey table ([] when nothing was done)."""
    sr = rec.get("self_repair") if isinstance(rec, dict) else None
    if not isinstance(sr, dict) or not ([d for d in sr.get("dropped") or [] if d.get("category") != PROBE]
                                        or sr.get("actions")):
        return []
    ar = str(lang or "").lower().startswith("ar")
    out = ["**🔧 ما أصلحه Squad بنفسه قبل هذه النتيجة:**" if ar else "**🔧 What Squad fixed itself before this result:**"]
    for a in sr.get("actions") or []:
        if a.get("kind") == "setup_rederive":
            continue                     # named per step below (category SETUP)
        if a.get("kind") == "code_repair" and a.get("ok"):
            out.append(f"- أصلح Squad الشيفرة في طلب الدمج (`{a.get('sha')}`) ثم أعاد تجربة المسارات." if ar else
                       f"- Squad fixed the code on this pull request (`{a.get('sha')}`) and walked the journeys again.")
        elif a.get("kind") == "code_repair":
            out.append("- حاول Squad إصلاح الشيفرة تلقائيًا، ولم يصمد الإصلاح ضمن ملفات هذا الطلب." if ar else
                       "- Squad tried to fix the code automatically; the fix did not hold within this request's files.")
    seen: set = set()
    for d in sr.get("dropped") or []:
        if d.get("category") == PROBE:      # Squad's own malformed request — internal
            continue
        key = (d.get("call") or d.get("step"), d.get("status"), d.get("actor"), d.get("category"), d.get("action"))
        if key in seen:
            continue
        seen.add(key)
        lab = (_CAT_AR if ar else _CAT_EN).get(str(d.get("category") or ""), str(d.get("category") or ""))
        if d.get("action") == "walked_as_owner":
            lab = "أُعيدت تجربتها بصفة المالك" if ar else "walked again as the owner"
        req = f" — `{d['requires']}`" if d.get("requires") else ""
        call = f"`{d.get('call') or d.get('step')}`"
        st = f" → `HTTP {d.get('status')}`" if d.get("status") else ""
        who = _actor_ar(str(d.get("actor") or "")) if ar else str(d.get("actor") or "")
        out.append(f"- {call}{st} ({who}){req}: {lab}.")
    return out


__all__ = ["PROBE", "classify_on", "probe_error", "prune", "SETUP", "setup_rule", "UNCONF", "unconfigured_secret", "CODE", "ENV", "INVALID", "PRE", "enabled", "code_on", "max_rounds",
           "pr_first", "pr_repo_names", "parse_step", "denied", "triage", "rewrite", "requirement_in", "annotate",
           "cleanup", "run_with_repair", "code_repair", "repair_brief", "notes", "literal_segments", "target_pr",
           "STALE", "GUESSED", "truth_on", "absent_fields", "answer_literals", "written_by_change",
           "pr_added_lines"]
