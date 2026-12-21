"""v2/orchestration/pr_how_to_use.py — every PR says how to use what it built
(howtouse, owner 2026-11-10; Example v1API PR #429 / spec_89b5eb58857242d9).

PR #429 shipped a whole feature (batch AI-draft job: shared state, BackgroundService,
five management endpoints, a StatePath setting, a permission) with no instructions;
the owner had to find out herself how to start it, stop it and read its status.

What this adds:
  * at PR open, ONE grounded LLM pass over the PR's real diff (GitHub compare
    base...branch) + the plan (step titles, acceptance criteria, request) writes a
    structured «How to use»: endpoints (method, path, who may call, example request
    and response), settings (key, where, default), setup / migrations, background
    jobs (start / stop / status), UI, how to check it works, how to turn it off;
  * GROUNDING — deterministic facts are extracted from the diff's added lines (routes,
    settings keys, hosted services, permissions); an endpoint the diff does not
    contain is dropped, a name the diff does not contain is marked «⚠️ not in the
    diff»; curl examples are built by code from the verified method + path;
  * the section sits near the top of the PR body («## How to use»), English source
    rendered in the request's language through the language layer (code untouched);
  * the final card gets a 2–4 line version + a link to the PR section (card_sentences
    slots → the reader's language);
  * nothing user-facing → one line saying so. Any failure → no section (fail-open),
    or a facts-only section when the model fails but the diff has routes/settings.
Never raises into the caller.
"""
from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.pr_how_to_use")

_OFF = ("0", "off", "false", "no")
HEADING = "## How to use"
ANCHOR = "#how-to-use"
_DIFF_BUDGET = 60000
_FILE_BUDGET = 14000
_LLM_TIMEOUT_S = 120
_SHORT_MAX = 3
_CACHE: dict = {}
_UNVERIFIED = " ⚠️ _(not in the diff)_"
_NOTHING = ("Nothing to set up or call — this change has no new endpoint, setting, background job "
            "or screen; it changes behaviour behind existing ones.")

_VERB_ATTR = re.compile(r"\[\s*Http(Get|Post|Put|Delete|Patch)\s*(?:\(\s*@?\"([^\"]*)\"[^)]*\))?\s*\]")
_ROUTE_ATTR = re.compile(r"\[\s*Route\s*\(\s*@?\"([^\"]*)\"")
_JS_ROUTE = re.compile(r"\b(?:router|app|api)\.(get|post|put|delete|patch)\(\s*['\"\x60]([^'\"\x60]+)")
_PY_ROUTE = re.compile(r"@\w+\.(get|post|put|delete|patch)\(\s*['\"]([^'\"]+)")
_MAP_ROUTE = re.compile(r"\.Map(Get|Post|Put|Delete|Patch)\(\s*\"([^\"]+)\"")
_CFG = (
    re.compile(r"(?i)\b\w*(?:config|cfg|setting)\w*\s*\[\s*\"([^\"]+)\""),
    re.compile(r"GetSection\(\s*\"([^\"]+)\""),
    re.compile(r"GetValue<[^>]*>\(\s*\"([^\"]+)\""),
    re.compile(r"GetEnvironmentVariable\(\s*\"([^\"]+)\""),
    re.compile(r"(?:os\.getenv|os\.environ\.get|environ\[)\(?\s*['\"]([A-Z][A-Z0-9_]+)"),
    re.compile(r"process\.env\.([A-Z][A-Z0-9_]+)"),
)
_HOSTED = re.compile(r"AddHostedService<\s*([\w.]+)\s*>")
_BG_CLASS = re.compile(r"class\s+(\w+)\s*(?:\([^)]*\))?\s*:\s*BackgroundService")
_CLASS = re.compile(r"\bclass\s+(\w+)")
_PERM_LINE = re.compile(r"(?i)permission|authorize|policy|role")
_STR_LIT = re.compile(r"\"([A-Za-z][\w ./:-]{2,60})\"")
_CODE_SPAN = re.compile(r"\x60([^\x60\n]+)\x60")
# names written in prose (no backticks): dotted / Class<T> / camelCase / PascalCase-with-2-humps / A/B
_IDENT = re.compile(r"(?<![\w/$<.-])(?:[A-Za-z_]\w+(?:[.:]{1,2}[A-Za-z_]\w+)+(?:\(\))?|[A-Z]\w*<[\w.]+>(?:\(\))?"
                    r"|[a-z]+[A-Z]\w*|[A-Z][a-z][a-z0-9]*[A-Z]\w*|[A-Z]\w+/[A-Z]\w+)(?![\w/<])")
_PROSE_ROUTE = re.compile(r"\b(GET|POST|PUT|DELETE|PATCH)\s+(?!\x60)/?((?:api|v\d+)/[\w/{}\-.*]+|\.\.\./[\w/{}\-]+)")
_URL = re.compile(r"https?://\S+")
_GENERIC = frozenset(("appsettings.json", "appsettings.Development.json", "web.config", "package.json", ".env",
                      "launchSettings.json", "Program.cs", "Startup.cs"))
_MIGRATION = re.compile(r"(?i)(^|/)(migrations?|alembic|db/migrate)/|\.sql$")
# sq-e2e-followalong r3: a shell command the section tells the reader to run (`ng build`,
# `npm run test`, `dotnet ef database update`) is an instruction, not a name the code must
# contain — acmeapp#135 printed "`ng build` ⚠️ (not in the diff)". Commands pass grounding.
_COMMAND = re.compile(r"^(?:ng|npm|npx|yarn|pnpm|node|dotnet|python3?|pip3?|uv|pytest|git|docker|make|go|cargo|"
                      r"mvn|gradle|php|composer|bundle|rails|alembic|flask|django-admin|manage\.py)\s+[\w:.@/=-]")


def enabled() -> bool:
    return True


def _s(v: Any) -> str:
    return str(v or "").strip()


# ── 1. facts from the diff (deterministic) ────────────────────────────────

def _lines(patch: str, added_only: bool) -> list:
    out = []
    for ln in (patch or "").splitlines():
        if ln.startswith("+++") or ln.startswith("---") or ln.startswith("@@"):
            continue
        if ln.startswith("+"):
            out.append(ln[1:])
        elif not added_only and ln.startswith(" "):
            out.append(ln[1:])
    return out


def norm_path(p: str) -> str:
    """'/API/x/{id:int}/y' → 'api/x/{}/y' (case, slashes and parameter names ignored)."""
    p = _s(p).split("?", 1)[0].strip().lower()
    p = re.sub(r"^https?://[^/]+", "", p).lstrip("~").strip("/")
    p = re.sub(r"\{[^}]*\}|:[a-z_]\w*|<[^>]*>", "{}", p)
    return re.sub(r"/+", "/", p)


def _controller_routes(name: str, lines: list) -> list:
    """C# attribute routes in one file's ADDED lines: [Http*("t")] (+ a [Route("t")] on
    the same action)."""
    out, pending_route = [], ""
    for ln in lines:
        rm = _ROUTE_ATTR.search(ln)
        vm = _VERB_ATTR.search(ln)
        if rm and not vm:
            pending_route = rm.group(1)
            continue
        if vm:
            out.append({"method": vm.group(1).upper(), "template": vm.group(2) if vm.group(2) is not None
                        else pending_route, "file": name})
            pending_route = ""
        elif ln.strip() and not ln.strip().startswith("["):
            pending_route = ""
    return out


def class_prefix(text: str) -> str:
    """The class-level [Route("...")] of a C# controller ('' when none);
    [controller] → the class name without 'Controller', lowercased."""
    t = text or ""
    cm = _CLASS.search(t)
    head = t[: cm.start()] if cm else t
    rms = list(_ROUTE_ATTR.finditer(head))
    if not rms:
        return ""
    pref = rms[-1].group(1)
    if cm and "[controller]" in pref.lower():
        pref = re.sub(r"(?i)\[controller\]", re.sub(r"Controller$", "", cm.group(1)), pref)
    return pref


def facts(files: list, prefixes: Optional[dict] = None, extra_text: str = "") -> dict:
    """Deterministic facts from the PR diff: routes (added), settings keys, hosted
    services, background classes, permission strings, new / migration files, and the
    corpus (all patch text + extra_text) every name is grounded against."""
    prefixes = prefixes or {}
    f: dict = {"routes": [], "config": [], "hosted": [], "bg_classes": [], "permissions": [],
               "new_files": [], "migrations": [], "files": []}
    corpus = [extra_text or ""]
    for fl in files or []:
        name, patch = _s(fl.get("filename")), fl.get("patch") or ""
        if not name:
            continue
        f["files"].append(name)
        corpus.append(name)
        corpus.append(patch)
        if _s(fl.get("status")) == "added":
            f["new_files"].append(name)
        if _MIGRATION.search(name):
            f["migrations"].append(name)
        added = _lines(patch, added_only=True)
        for r in _controller_routes(name, added):
            r["prefix"] = prefixes.get(name, "")
            f["routes"].append(r)
        for ln in added:
            for rx in (_JS_ROUTE, _PY_ROUTE, _MAP_ROUTE):
                for m in rx.finditer(ln):
                    f["routes"].append({"method": m.group(1).upper(), "template": m.group(2), "file": name,
                                        "prefix": ""})
            for rx in _CFG:
                for m in rx.finditer(ln):
                    if m.group(1) not in f["config"]:
                        f["config"].append(m.group(1))
            for m in _HOSTED.finditer(ln):
                f["hosted"].append(m.group(1).split(".")[-1])
            for m in _BG_CLASS.finditer(ln):
                f["bg_classes"].append(m.group(1))
            if _PERM_LINE.search(ln):
                for m in _STR_LIT.finditer(ln):
                    if m.group(1) not in f["permissions"]:
                        f["permissions"].append(m.group(1))
    f["corpus"] = "\n".join(corpus)
    for r in f["routes"]:
        t = _s(r.get("template"))
        r["path"] = norm_path(t if t.startswith(("/", "~/")) or not r.get("prefix") else f"{r['prefix']}/{t}")
        r["prefix_known"] = bool(r.get("prefix")) or t.startswith(("/", "~/"))
    return f


def route_files(files: list) -> list:
    """Changed files whose added lines declare an attribute route (their class-level
    prefix is read from the PR head)."""
    return [_s(fl.get("filename")) for fl in files or []
            if _VERB_ATTR.search("\n".join(_lines(fl.get("patch") or "", added_only=True)))]


def diff_for_prompt(files: list, budget: int = _DIFF_BUDGET) -> str:
    """The diff the model sees: route / settings / startup files first, each clipped."""
    def rank(fl: dict) -> int:
        n = _s(fl.get("filename")).lower()
        return 0 if ("controller" in n or "program" in n or "startup" in n or "appsettings" in n
                     or "route" in n or "migration" in n) else 1
    out, used = [], 0
    for fl in sorted(files or [], key=rank):
        head = f"=== {fl.get('filename')} ({fl.get('status')}, +{fl.get('additions', 0)} -{fl.get('deletions', 0)})"
        body = (fl.get("patch") or "")[:_FILE_BUDGET]
        if used + len(head) + len(body) > budget:
            body = body[: max(0, budget - used - len(head) - 40)] + "\n… (clipped)"
        out.append(f"{head}\n{body}")
        used += len(head) + len(body)
        if used >= budget:
            break
    return "\n\n".join(out)


# ── 2. the grounded model pass ────────────────────────────────────────────

SYSTEM = (
    "You write the 'How to use' section of a pull request for the person who will run this change "
    "(an owner or developer who did not write it). Use ONLY names that appear in the DIFF or FACTS: "
    "routes, HTTP methods, settings keys, class names, JSON field names, permission names, default values. "
    "Never invent an endpoint, key, field, permission, default, file or screen. If you do not know "
    "something, leave it out. Wrap every route, settings key, class, method, field and permission name "
    "in backticks. "
    "Paths: the full route as the server exposes it (class route prefix + "
    "action route), no host. Examples must match the code's real request/response shapes; keep them "
    "short. If the change has nothing a person can call, configure, run or click, set user_facing=false. "
    "Answer with ONE JSON object only, no prose, with exactly these keys:\n"
    '{"user_facing": bool, "summary": "one sentence: what you can do now", '
    '"endpoints": [{"method": "GET", "path": "api/...", "purpose": "...", "auth": "who may call it", '
    '"request_body": {} or null, "response_example": {} or [] or null, "notes": "..."}], '
    '"config": [{"key": "...", "where": "appsettings.json / environment variable ...", '
    '"default": "... or empty", "required": bool, "purpose": "..."}], '
    '"setup": ["migrations / registration / restart steps"], '
    '"background_jobs": [{"name": "class name", "start": "...", "stop": "...", "status": "...", '
    '"notes": "..."}], "ui": ["where to click"], "verify": ["smoke step"], '
    '"rollback": ["how to turn it off or undo"], "short": ["2-3 plain lines for a chat card"]}'
)


def _plan_text(spec: dict, steps: list) -> str:
    out = [f"REQUEST:\n{_s((spec or {}).get('user_message'))[:3000]}"]
    for i, st in enumerate(steps or [], 1):
        out.append(f"STEP {i}: {_s(st.get('title'))}")
        for c in (st.get("acceptance") or [])[:8]:
            out.append(f"  - {_s(c)[:300]}")
    return "\n".join(out)


def build_prompt(spec: dict, steps: list, fx: dict, diff: str) -> tuple:
    fact_view = {k: fx.get(k) for k in ("routes", "config", "hosted", "bg_classes", "permissions",
                                         "new_files", "migrations")}
    user = (f"{_plan_text(spec, steps)}\n\nFACTS (extracted from the diff by code):\n"
            f"{json.dumps(fact_view, ensure_ascii=False)[:6000]}\n\nDIFF:\n{diff}")
    return SYSTEM, user


def _parse(raw: Any) -> dict:
    if isinstance(raw, dict):
        return raw
    t = _s(raw)
    m = re.search(r"\{[\s\S]*\}", t)
    try:
        return json.loads(m.group(0)) if m else {}
    except Exception as e:  # noqa: BLE001 — unparseable → facts-only section
        _log.warning("how_to_use.unparseable", error=type(e).__name__, chars=len(t))
        return {}


def default_call_llm() -> Callable[[str, str], Awaitable[Any]]:
    """Async (system, user) → parsed dict over the brain (stage pr-how-to-use-stage,
    default 'validation'), off the event loop."""
    async def _c(system: str, user: str):
        def _run():
            from claude_runner import _get_litellm_model, model_out_limit  # noqa: PLC0415
            from v2.brain import _llm_structured_call  # noqa: PLC0415
            _m, _ = _get_litellm_model("validation")
            return _llm_structured_call(system_prompt=system, user_prompt=user, task_type="validation",
                                        max_tokens=min(4000, model_out_limit(_m)), kind="pr_how_to_use")
        r = await asyncio.to_thread(_run)
        return (r or {}).get("parsed") or {}
    return _c


# ── 3. grounding ──────────────────────────────────────────────────────────

def _route_match(method: str, path: str, fx: dict) -> Optional[dict]:
    """The diff route this endpoint is: same method, and the diff's full path equals the
    endpoint path, or (prefix unknown) the endpoint path ends with the action template."""
    p, meth = norm_path(path), _s(method).upper()
    for r in fx.get("routes") or []:
        if _s(r.get("method")) != meth:
            continue
        rp, tmpl = r.get("path") or "", norm_path(r.get("template"))
        if p == rp or (not r.get("prefix_known") and tmpl and (p == tmpl or p.endswith("/" + tmpl))):
            return r
    return None


def _in_corpus(token: str, fx: dict, endpoints: list) -> bool:
    t = _s(token)
    if not t:
        return True
    corpus = fx.get("corpus") or ""
    if t in _GENERIC:
        return True
    if _COMMAND.match(t.strip()):
        return True
    route = re.match(r"^(?:(GET|POST|PUT|DELETE|PATCH)\s+)?(/?(?:api|v\d+|\.\.\.)/\S*|/\S+)$", t)
    if route:
        np = re.sub(r"^\.\.\./?", "", norm_path(route.group(2))).rstrip("*").rstrip("/")
        eps = [norm_path(e["path"]) for e in endpoints]
        return bool(np) and any(e == np or e.endswith("/" + np) or e.startswith(np + "/") for e in eps)
    if t in corpus or t.replace("__", ":") in corpus:
        return True
    if "/" in t or " " in t.strip():
        return False                       # paths / phrases: exact only
    parts = re.findall(r"[A-Za-z_]\w{2,}", t)    # X.Y / X<Y>() / A:B → every part is in the diff
    return bool(parts) and all(w in corpus for w in parts)


def mark(text: Any, fx: dict, endpoints: list, stats: dict) -> str:
    """Routes written in prose become code spans; every code span or prose name the diff
    does not contain gets «⚠️ not in the diff»."""
    def _one(m):
        tok = m.group(1)
        if _in_corpus(tok, fx, endpoints):
            return m.group(0)
        stats["unverified"].append(tok)
        return f"{m.group(0)}{_UNVERIFIED}"

    def _id(m):
        tok = m.group(0)
        if _in_corpus(tok, fx, endpoints):
            return f"\x60{tok}\x60"
        stats["unverified"].append(tok)
        return f"\x60{tok}\x60{_UNVERIFIED}"

    def _route(m):
        path = m.group(2).rstrip(".,")
        return f"{m.group(1)} \x60{('/' if path[0] != '.' else '') + path}\x60{m.group(2)[len(path):]}"

    def _split(txt: str, on_text, on_span) -> str:
        out, pos = [], 0
        for m in re.finditer(rf"{_CODE_SPAN.pattern}|{_URL.pattern}", txt):
            out.append(on_text(txt[pos:m.start()]))
            out.append(on_span(m) if m.group(0).startswith("\x60") else m.group(0))
            pos = m.end()
        out.append(on_text(txt[pos:]))
        return "".join(out)

    # 1) routes written in prose → code spans (never inside an existing span / URL)
    txt = _split(_s(text), lambda seg: _PROSE_ROUTE.sub(_route, seg), lambda m: m.group(0))
    # 2) every span checked; every prose name checked
    return _split(txt, lambda seg: _IDENT.sub(_id, seg), _one)


def _json_keys(v: Any) -> set:
    out: set = set()
    if isinstance(v, dict):
        for k, x in v.items():
            out.add(str(k))
            out |= _json_keys(x)
    elif isinstance(v, list):
        for x in v[:3]:
            out |= _json_keys(x)
    return out


def ground(res: dict, fx: dict) -> tuple:
    """(grounded result, stats). Endpoints not in the diff are dropped; names not in the
    diff are marked; settings keys must be in the diff."""
    stats: dict = {"endpoints": 0, "dropped": [], "config": 0, "unverified": [], "prefix_unverified": 0}
    eps = []
    for e in res.get("endpoints") or []:
        if not isinstance(e, dict):
            continue
        r = _route_match(e.get("method"), e.get("path"), fx)
        if not r:
            stats["dropped"].append(f"{_s(e.get('method')).upper()} {_s(e.get('path'))}")
            continue
        e = dict(e, method=r["method"], path="/" + (r["path"] if r.get("prefix_known") else norm_path(e.get("path"))))
        e["prefix_ok"] = bool(r.get("prefix_known")) or norm_path(e["path"]).rsplit(
            norm_path(r.get("template")), 1)[0].strip("/") in (fx.get("corpus") or "").lower()
        stats["prefix_unverified"] += 0 if e["prefix_ok"] else 1
        corpus_l = (fx.get("corpus") or "").lower()
        e["keys_missing"] = sorted(k for k in _json_keys(e.get("request_body")) | _json_keys(e.get("response_example"))
                                   if k.lower() not in corpus_l)
        eps.append(e)
    stats["endpoints"] = len(eps)
    cfg = []
    for c in res.get("config") or []:
        key = _s((c or {}).get("key"))
        if key and (key in fx.get("corpus", "") or key.replace("__", ":") in fx.get("corpus", "")):
            d = _s(c.get("default"))
            first = [x for x in re.split(r"[/\\]", d.split()[0].strip("\x60")) if x] if d else []
            c = dict(c, default_ok=(not d) or d in fx.get("corpus", "") or d.lower() in ("none", "empty", "not set")
                     or (bool(first) and all(x in fx.get("corpus", "") for x in first)))
            cfg.append(c)
        elif key:
            stats["dropped"].append(key)
    stats["config"] = len(cfg)
    out = dict(res, endpoints=eps, config=cfg)
    for k in ("setup", "ui", "verify", "rollback", "short"):
        out[k] = [mark(x, fx, eps, stats) for x in (res.get(k) or []) if _s(x)]
    jobs = []
    for j in res.get("background_jobs") or []:
        if isinstance(j, dict) and _s(j.get("name")):
            jobs.append({k: mark(v, fx, eps, stats) if isinstance(v, str) and k != "name" else v for k, v in j.items()})
    out["background_jobs"] = jobs
    for e in eps:
        for k in ("purpose", "auth", "notes"):
            e[k] = mark(e.get(k), fx, eps, stats)
    out["summary"] = mark(res.get("summary"), fx, eps, stats)
    has_surface = bool(eps or cfg or jobs or fx.get("routes") or fx.get("config") or fx.get("hosted"))
    out["user_facing"] = bool(res.get("user_facing")) or has_surface
    return out, stats


# ── 4. rendering ──────────────────────────────────────────────────────────

def _curl(e: dict) -> str:
    lines = [f'curl -s -X {e["method"]} "$BASE_URL{e["path"]}"']
    if _s(e.get("auth")) and not re.search(r"(?i)\b(anyone|public|no auth|anonymous)\b", _s(e.get("auth"))):
        lines.append('  -H "Authorization: Bearer $TOKEN"')
    if isinstance(e.get("request_body"), (dict, list)) and e.get("request_body"):
        lines.append('  -H "Content-Type: application/json"')
        lines.append(f"  -d '{json.dumps(e['request_body'], ensure_ascii=False)}'")
    return " \\\n".join(lines)


def _endpoint_md(e: dict) -> list:
    out = [f"**{e['method']} \x60{e['path']}\x60** — {_s(e.get('purpose'))}".rstrip(" —")]
    if not e.get("prefix_ok"):
        out.append("_The route prefix is not visible in the diff — check the controller's base route._")
    out += ["\x60\x60\x60bash", _curl(e), "\x60\x60\x60"]
    if e.get("response_example") not in (None, {}, []):
        out.append("Example response:")
        out += ["\x60\x60\x60json", json.dumps(e["response_example"], ensure_ascii=False, indent=2)[:1500], "\x60\x60\x60"]
    if e.get("keys_missing"):
        out.append(f"_Example shape is illustrative — not in the diff: {', '.join(e['keys_missing'][:6])}._")
    if _s(e.get("notes")):
        out.append(_s(e["notes"]))
    return out + [""]


def _job_md(j: dict) -> list:
    out = [f"- \x60{_s(j.get('name')).strip(chr(96))}\x60"]
    out += [f"  - {k.capitalize()}: {_s(j.get(k))}" for k in ("start", "stop", "status", "notes") if _s(j.get(k))]
    return out


def _cfg_md(c: dict) -> str:
    d = _s(c.get("default"))
    dv = d if "\x60" in d else f"\x60{d}\x60"
    dflt = (f"default {dv}" if c.get("default_ok") else f"default {dv}{_UNVERIFIED}") if d \
        else ("required, no default" if c.get("required") else "optional")
    where = f" Set it in {_s(c.get('where'))}." if _s(c.get("where")) else ""
    return f"- \x60{_s(c.get('key'))}\x60 — {_s(c.get('purpose'))} ({dflt}).{where}".replace(" — (", " (")


def render_md(g: dict, stats: dict, pr_no: str = "") -> str:
    """The «## How to use» markdown (English source)."""
    out = [HEADING, ""]
    if not g.get("user_facing"):
        return "\n".join(out + [_NOTHING])
    if _s(g.get("summary")):
        out += [_s(g["summary"]), ""]
    eps = g.get("endpoints") or []
    if eps:
        out += ["**Endpoints** — \x60$BASE_URL\x60 is the API host, \x60$TOKEN\x60 your usual login token.", ""]
        if not _full_on() or any(_s(e.get("auth")) or _s(e.get("purpose")) for e in eps):
            # no table of empty cells (acmev1#156: «| GET | … | — | |» × 5)
            out += ["| Method | Path | Who can call it | What it does |", "|---|---|---|---|"]
            out += [f"| {e['method']} | \x60{e['path']}\x60 | {_s(e.get('auth')) or '—'} | {_s(e.get('purpose'))} |"
                    for e in eps]
            out.append("")
        for e in eps:
            out += _endpoint_md(e)
    sections = (("Settings", [_cfg_md(c) for c in g.get("config") or []]),
                ("Setup", [f"{i}. {x}" for i, x in enumerate(g.get("setup") or [], 1)]),
                ("Background job", [ln for j in g.get("background_jobs") or [] for ln in _job_md(j)]),
                ("Where to click", [f"- {x}" for x in g.get("ui") or []]),
                ("Check it works", [f"{i}. {x}" for i, x in enumerate(g.get("verify") or [], 1)]),
                ("Turn it off / undo", [f"- {x}" for x in g.get("rollback") or []]
                 + [f"- Revert this pull request{(' (' + pr_no + ')') if pr_no else ''}."]))
    for title, body in sections:
        if body:
            out += [f"**{title}**", "", *body, ""]
    n_unv = len(set(stats.get("unverified") or []))
    out.append(f"<sub>Checked against this PR's diff: {stats.get('endpoints', 0)} endpoint(s) and "
               f"{stats.get('config', 0)} setting(s) confirmed; {len(stats.get('dropped') or [])} item(s) "
               f"dropped as not found in the diff; {n_unv} name(s) marked ⚠️.</sub>")
    return "\n".join(out).rstrip()


def facts_only(fx: dict) -> dict:
    """Model failed: the section from the diff facts alone (never invented text)."""
    eps = [{"method": r["method"], "path": "/" + r["path"], "purpose": "", "auth": "", "prefix_ok": r["prefix_known"],
            "keys_missing": []} for r in fx.get("routes") or []]
    cfg = [{"key": k, "default": "", "default_ok": True, "purpose": "read by the new code"} for k in fx.get("config") or []]
    jobs = [{"name": h, "notes": "registered as a hosted service — it starts with the application"}
            for h in dict.fromkeys(fx.get("hosted") or [])]
    return {"user_facing": bool(eps or cfg or jobs), "summary": "", "endpoints": eps, "config": cfg,
            "background_jobs": jobs, "setup": [], "ui": [], "verify": [], "rollback": [], "short": []}


def short_lines(g: dict) -> list:
    """2–3 plain card lines: the model's short lines with no unverified name, else built
    from the grounded endpoints / settings / jobs."""
    if not g.get("user_facing"):
        return ["Nothing to set up or call — no new endpoint, setting, job or screen."]
    keep = [x for x in g.get("short") or [] if _UNVERIFIED not in x and len(x) <= 220][:_SHORT_MAX]
    if keep:
        return keep
    out = []
    eps = g.get("endpoints") or []
    if eps:
        out.append(f"{len(eps)} new endpoint(s): " + ", ".join(f"{e['method']} \x60{e['path']}\x60" for e in eps[:3])
                   + (" …" if len(eps) > 3 else ""))
    if g.get("config"):
        out.append("Setting(s): " + ", ".join(f"\x60{c['key']}\x60" for c in g["config"][:3]))
    if g.get("background_jobs"):
        out.append("Background job: " + ", ".join(f"\x60{j['name']}\x60" for j in g["background_jobs"][:2]))
    return out[:_SHORT_MAX]


# ── 5. pipeline entry points ──────────────────────────────────────────────

async def _head_text(repo_full: str, path: str, ref: str, token: str) -> str:
    try:
        import base64  # noqa: PLC0415

        from pr_lifecycle.pr import _gh_get  # noqa: PLC0415
        d = await _gh_get(f"https://api.github.com/repos/{repo_full}/contents/{path}?ref={ref}", token)
        return base64.b64decode((d or {}).get("content") or "").decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        _log.debug("how_to_use.head_fetch_failed", error=type(e).__name__)
        return ""


def plan_steps(milestone_ids: list) -> list:
    """[{title, acceptance[]}] per step of this PR from the stored plan."""
    from v2.orchestration.pr_body_truth import _todo_title  # noqa: PLC0415
    from v2.spec import get_milestone  # noqa: PLC0415
    out = []
    for mid in milestone_ids or []:
        try:
            ms = get_milestone(mid) or {}
            try:
                mp = (json.loads(ms.get("plan") or "{}") or {}).get("machine_plan") or {}
            except Exception as e:  # noqa: BLE001 — truncated plan → title only
                _log.debug("how_to_use.plan_unparseable", error=type(e).__name__)
                mp = {}
            out.append({"title": _todo_title(_s(ms.get("todo_id"))) or _s(ms.get("title"))[:160],
                        "acceptance": [c for c in mp.get("acceptance_criteria") or [] if _s(c)]})
        except Exception as e:  # noqa: BLE001
            _log.debug("how_to_use.plan_step_failed", error=type(e).__name__)
    return out


def remember(spec_id: str, branch: str, short: list, stats: dict) -> None:
    _CACHE[branch] = short
    if len(_CACHE) > 256:
        _CACHE.clear()
    try:
        if spec_id:
            from v2 import spec as _spec  # noqa: PLC0415
            _spec.update_spec(spec_id, analysis={f"how_to_use:{branch}": {
                "short": short, "endpoints": stats.get("endpoints", 0), "config": stats.get("config", 0),
                "dropped": stats.get("dropped", [])[:20], "unverified": sorted(set(stats.get("unverified", [])))[:20],
                "at": datetime.now(timezone.utc).isoformat()}})
    except Exception as e:  # noqa: BLE001
        _log.warning("how_to_use.persist_failed", error=type(e).__name__)


# sq-e2e r7 (acmeapp#135): the footer came back «تم تأكيد 0 endpoint(s) و0 الإعداد(s)؛ … في الـ الفرق» and the
# undo line «أرجع هذا pull request» — Squad's OWN fixed lines are written in Modern Standard Arabic by Squad, never
# sent through the translator; the translated prose gets the MSA term fix-ups.
_FOOTER_RX = re.compile(r"^<sub>Checked against this PR's diff: (\d+) endpoint\(s\) and (\d+) setting\(s\) confirmed; "
                        r"(\d+) item\(s\) dropped as not found in the diff; (\d+) name\(s\) marked ⚠️\.</sub>$", re.M)
_REVERT_RX = re.compile(r"^- Revert this pull request(?: \((#\d+)\))?\.$", re.M)


def _fixed_lines_ar(body: str) -> tuple:
    """PURE-ish. (body with Squad's fixed English lines swapped for ⟦F<n>⟧ markers, [their MSA text])."""
    try:
        from v2 import pr_text_verbatim as _pvt  # noqa: PLC0415
        if not _pvt.fixups_on():
            return body, []
    except Exception as e:  # noqa: BLE001
        _log.debug("how_to_use.msa_flag_failed", error=type(e).__name__)
        return body, []
    fixed: list = []

    def _foot(m):
        fixed.append(f"<sub>رُوجِع هذا القسم مقابل تغييرات طلب الدمج: نقاط الوصول المؤكَّدة {m.group(1)}، والإعدادات "
                     f"المؤكَّدة {m.group(2)}؛ والعناصر المحذوفة لعدم وجودها في التغييرات {m.group(3)}؛ والأسماء "
                     f"الموسومة بـ ⚠️ {m.group(4)}.</sub>")
        return f"\x60⟦F{len(fixed) - 1}⟧\x60"

    def _rev(m):
        fixed.append("- تراجَع عن طلب الدمج هذا" + (f" ({m.group(1)})" if m.group(1) else "") + ".")
        return f"\x60⟦F{len(fixed) - 1}⟧\x60"
    body = _FOOTER_RX.sub(_foot, body)
    body = _REVERT_RX.sub(_rev, body)
    return body, fixed


def _full_on() -> bool:
    try:
        from v2 import followup_pr_body as _fpb  # noqa: PLC0415
        return _fpb.enabled()
    except Exception as e:  # noqa: BLE001
        _log.debug("how_to_use.full_flag_failed", error=type(e).__name__)
        return True


_UNVERIFIED_AR = " ⚠️ _(غير موجود في الفرق)_"
_UNV_TOKEN = "\x60⟦U⟧\x60"


def _put_fixed(out: str, fixed: list) -> str:
    try:
        from v2 import pr_text_verbatim as _pvt  # noqa: PLC0415
        out = _pvt.msa_terms(out) if _pvt.fixups_on() else out
    except Exception as e:  # noqa: BLE001
        _log.debug("how_to_use.msa_fixups_failed", error=type(e).__name__)
    for i, f in enumerate(fixed):
        tok = f"⟦F{i}⟧"
        if tok in out:
            out = re.sub(r"(?:[-*][ \t]*)?`?" + re.escape(tok) + r"`?", lambda _m, f=f: f, out, count=1)
        else:
            out = out.rstrip() + "\n" + f
    return out


async def localize_md(md: str, lang: str, translate: Optional[Callable] = None) -> str:
    """The section in the reader's language: heading kept (stable anchor), prose
    translated through the language layer, code untouched. English on failure."""
    from v2 import card_sentences as _cs  # noqa: PLC0415
    if not md or _cs.base_lang(lang) == "en":
        return md
    head, _, body = md.partition("\n")
    fixed: list = []
    if _cs.base_lang(lang) == "ar":
        body, fixed = _fixed_lines_ar(body)
        if _full_on():   # the inline «not in the diff» mark is ours: fixed MSA, never translated («ليس in ال الفرق»)
            body = body.replace(_UNVERIFIED, " " + _UNV_TOKEN)
    # sq-e2e-followalong: HTML tags are markup, not prose — the real PR body came back with
    # "<sub>" translated to "<اشتراك>" (a broken tag GitHub prints as text). Shield them.
    # r3: the token is an inline-code span "`⟦T<n>⟧`" — the language layer masks its OWN code / link tokens as
    # ⟦<n>⟧, so a bare "⟦0⟧" here was swapped for the section's first code span (#135's footer came back as
    # "`app.acme.test`تم التحقق … `ng build`"). A code span is protected verbatim and comes back as is.
    tags: list = []
    tok = re.compile(r"`?⟦T(\d+)⟧`?")

    def _shield(m):
        tags.append(m.group(0))
        return f"`⟦T{len(tags) - 1}⟧`"
    shielded = re.sub(r"</?[A-Za-z][A-Za-z0-9-]*(?:\s[^<>]*)?/?>", _shield, body)
    try:
        if translate is None:
            from v2.language_layer import translate_from_english as translate  # noqa: PLC0415
        from v2 import product_register as _preg  # noqa: PLC0415 — PR body = product text: Arabic is MSA
        with _preg.product_text():
            out = await translate(shielded, _cs.base_lang(lang))
        if not _s(out):
            return md
        out = re.sub(r"\s*\x60?⟦U⟧\x60?", _UNVERIFIED_AR, _s(out))
        if tags and any(f"⟦T{i}⟧" not in out for i in range(len(tags))):
            # a placeholder got lost: drop any tag-shaped residue rather than print a broken tag
            out = tok.sub("", out)
            return f"{head}\n{re.sub(r'</?[^<>a-zA-Z/][^<>]*>', '', out)}"
        out = tok.sub(lambda m: tags[int(m.group(1))] if int(m.group(1)) < len(tags) else "", out)
        return f"{head}\n{_put_fixed(out, fixed)}"
    except Exception as e:  # noqa: BLE001
        _log.warning("how_to_use.translate_failed", error=type(e).__name__)
        return md


async def build(*, spec: dict, steps: list, files: list, prefixes: Optional[dict] = None,
                call_llm: Optional[Callable] = None, pr_no: str = "", head_text: str = "") -> tuple:
    """(english markdown, short lines, stats) from stored records — pure apart from the
    one model call (injectable; the offline replay uses this). head_text = the full PR-head text of
    the changed files: a name the section cites from them (redirectUrl, goNext() …) exists in the
    code even when the diff does not show it, so it is not flagged."""
    fx = facts(files, prefixes, extra_text=_s((spec or {}).get("user_message")) + "\n" + _s(head_text))
    res: dict = {}
    try:
        raw = await asyncio.wait_for((call_llm or default_call_llm())(*build_prompt(spec, steps, fx,
                                                                                  diff_for_prompt(files))),
                                     _LLM_TIMEOUT_S)
        res = _parse(raw)
    except Exception as e:  # noqa: BLE001 — model failure → facts-only
        _log.warning("how_to_use.llm_failed", error=type(e).__name__)
    if res and not any(res.get(k) for k in ("endpoints", "config", "background_jobs")) \
            and (fx["routes"] or fx["config"] or fx["hosted"]):   # the model missed the surface → facts fill it
        res = {**facts_only(fx), **{k: v for k, v in res.items() if k in ("summary", "setup", "verify", "rollback") and v}}
    g, stats = ground(res if res else facts_only(fx), fx)
    if not res:
        stats["facts_only"] = True
    return render_md(g, stats, pr_no), short_lines(g), stats


async def section_for_pr(*, session: dict, repo_full: str, branch: str, token: str, files: list,
                         milestone_ids: list, call_llm: Optional[Callable] = None) -> str:
    """PR-open hook: the localized «## How to use» section for this PR ('' when the flag
    is off, there is no diff, or anything fails)."""
    if not enabled() or not files:
        return ""
    try:
        from v2 import closed_note_i18n as _cni  # noqa: PLC0415
        from v2.spec import list_specs_for_session  # noqa: PLC0415
        specs = list_specs_for_session(_s((session or {}).get("id"))) or []
        spec = specs[0] if specs else {}
        prefixes = {p: class_prefix(await _head_text(repo_full, p, branch, token)) for p in route_files(files)[:6]}
        head = ""
        for fl in [f for f in files if _s(f.get("status")) != "removed"][:8]:
            try:
                head += "\n" + _s(await _head_text(repo_full, _s(fl.get("filename")), branch, token))[:200_000]
            except Exception as e:  # noqa: BLE001 — the diff alone still grounds the names
                _log.debug("how_to_use.head_text_skipped", error=type(e).__name__)
        md, short, stats = await build(spec=spec, steps=plan_steps(milestone_ids), files=files,
                                       prefixes=prefixes, call_llm=call_llm, head_text=head)
        remember(_s(spec.get("id")), branch, short, stats)
        _log.info("how_to_use.built", branch=branch, endpoints=stats.get("endpoints"), config=stats.get("config"),
                  dropped=len(stats.get("dropped") or []), unverified=len(set(stats.get("unverified") or [])),
                  facts_only=bool(stats.get("facts_only")))
        return await localize_md(md, _cni.stored_lang(session))
    except Exception as e:  # noqa: BLE001
        _log.warning("how_to_use.section_failed", error=type(e).__name__)
        return ""
_PR_URL = re.compile(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)")


def refresh_on() -> bool:
    if not enabled():
        return False
    return True


def _heading_rx() -> str:
    """«## How to use» or its MSA form."""
    try:
        from v2 import pr_chrome_lang as _pcl  # noqa: PLC0415
        return _pcl.alt_rx(HEADING)
    except Exception as e:  # noqa: BLE001
        _log.debug("how_to_use.heading_alts_failed", error=type(e).__name__)
        return re.escape(HEADING)


def replace_section(body: str, sec: str) -> str:
    """PURE. body with its «## How to use» block (heading up to the next "## " heading / the end) replaced by sec.
    Unchanged when the body has no such block or sec is empty (never adds one a PR did not have)."""
    body = str(body or "")
    if not _s(sec).strip():
        return body
    m = re.search(r"(?m)^" + _heading_rx() + r"[ \t]*$", body)
    if not m:
        return body
    nxt = re.search(r"(?m)^## (?!#)", body[m.end():])
    end = m.end() + nxt.start() if nxt else len(body)
    return body[:m.start()] + sec.strip() + "\n\n" + body[end:].lstrip("\n")


def _milestones_for(spec_id: str, pr_url: str, branch: str) -> list:
    try:
        from v2.spec import list_milestones_for_spec  # noqa: PLC0415
        ms = list_milestones_for_spec(spec_id) or []
    except Exception as e:  # noqa: BLE001
        _log.debug("how_to_use.milestones_failed", error=type(e).__name__)
        return []
    mine = [m for m in ms if _s(m.get("pr_url")) == pr_url or (branch and _s(m.get("pr_branch")) == branch)]
    return [_s(m.get("id")) for m in reversed(mine or ms) if _s(m.get("id"))]


async def refresh_for_prs(spec_id: str, prs: list, lang: str, *, call_llm: Optional[Callable] = None,
                          http: Any = None, hdr_for: Optional[Callable] = None) -> int:
    """Rebuild + replace the «## How to use» section on every open PR of the spec that has one. Returns how many
    PR bodies changed. Never raises."""
    if not refresh_on():
        return 0
    n = 0
    try:
        import httpx  # noqa: PLC0415

        from v2.orchestration import pr_body_truth as _pbt  # noqa: PLC0415
        from v2.spec import get_spec  # noqa: PLC0415
        http = http or httpx
        if hdr_for is None:
            from v2.orchestration.pr_ready_gate import _gh as hdr_for  # noqa: PLC0415
        spec = get_spec(spec_id) or {}
    except Exception as e:  # noqa: BLE001
        _log.warning("how_to_use.refresh_failed", error=type(e).__name__)
        return 0
    for p in prs or []:
        url = _s((p or {}).get("url") if isinstance(p, dict) else p)
        m = _PR_URL.search(url)
        if not m:
            continue
        try:
            repo, num = m.group(1), m.group(2)
            hdr = hdr_for(repo)
            if not hdr:
                continue
            token = _s(hdr.get("Authorization")).split(" ")[-1]
            u = f"https://api.github.com/repos/{repo}/pulls/{num}"
            pr = (await asyncio.to_thread(lambda: http.get(u, headers=hdr, timeout=20).json())) or {}
            if pr.get("merged") or pr.get("state") == "closed" or not re.search(r"(?m)^" + _heading_rx() + r"[ \t]*$",
                                                                                 _s(pr.get("body"))):
                continue
            base, branch = _s((pr.get("base") or {}).get("ref")), _s((pr.get("head") or {}).get("ref"))
            files = await _pbt.compare(repo, base, branch, token)
            if not files:
                continue
            prefixes = {f: class_prefix(await _head_text(repo, f, branch, token)) for f in route_files(files)[:6]}
            head = ""
            for fl in [f for f in files if _s(f.get("status")) != "removed"][:8]:
                head += "\n" + _s(await _head_text(repo, _s(fl.get("filename")), branch, token))[:200_000]
            md, short, stats = await build(spec=spec, steps=plan_steps(_milestones_for(spec_id, url, branch)),
                                           files=files, prefixes=prefixes, call_llm=call_llm, pr_no=f"#{num}",
                                           head_text=head)
            remember(spec_id, branch, short, stats)
            sec = await localize_md(md, lang or "en")
            # re-read just before writing: another writer (journey / visual / hold section) may have patched it
            cur = _s(((await asyncio.to_thread(lambda: http.get(u, headers=hdr, timeout=20).json())) or {}).get("body"))
            new = replace_section(cur, sec)
            from v2 import pr_chrome_lang as _pcl  # noqa: PLC0415 — pr-chrome-lang
            new = _pcl.for_write(new, lang, pr_url=url)   # + pr-body-v2
            if new != cur:
                await asyncio.to_thread(lambda: http.patch(u, headers=hdr, json={"body": new}, timeout=20))
                n += 1
            _log.info("how_to_use.refreshed", pr=f"{repo}#{num}", changed=new != cur, endpoints=stats.get("endpoints"),
                      unverified=len(set(stats.get("unverified") or [])), facts_only=bool(stats.get("facts_only")))
        except Exception as e:  # noqa: BLE001
            _log.warning("how_to_use.refresh_failed", pr=url[-60:], error=type(e).__name__)
    return n


def _stored_short(group: list) -> list:
    br = _s((group[0] or {}).get("branch")) if group else ""
    if br in _CACHE:
        return _CACHE[br]
    try:
        from v2.spec import get_milestone, list_specs_for_session  # noqa: PLC0415
        ms = get_milestone(_s((group[0] or {}).get("milestone_id"))) or {}
        for sp in list_specs_for_session(_s(ms.get("session_id"))) or []:
            hit = ((sp.get("analysis") or {}).get(f"how_to_use:{br}") or {}).get("short")
            if hit:
                return hit
    except Exception as e:  # noqa: BLE001
        _log.debug("how_to_use.card_lookup_failed", error=type(e).__name__)
    return []


def card_lines(group: list, pr_url: str, st: Optional[dict] = None, ctx: Optional[dict] = None) -> list:
    """The card's short «How to use» (2–4 lines + a link to the PR section), slotted for
    a non-English reader. [] when off / nothing stored."""
    if not enabled() or not group:
        return []
    short = _stored_short(group)
    if not short:
        return []
    from v2 import card_sentences as _cs  # noqa: PLC0415
    lang = _cs.lang_of(st, ctx)
    sl = (lambda t: _cs.slot(t)) if _cs.wants(lang) else (lambda t: t)
    return ["", f"*{sl('How to use:')}*", *[f"• {sl(x)}" for x in short],
            sl(f"Full steps in the pull request: {pr_url}{ANCHOR}")]


__all__ = ["ANCHOR", "HEADING", "build", "build_prompt", "card_lines", "class_prefix", "diff_for_prompt",
           "enabled", "facts", "facts_only", "ground", "localize_md", "norm_path", "refresh_for_prs", "render_md",
           "replace_section", "route_files", "section_for_pr", "short_lines"]
