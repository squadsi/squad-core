"""v2/agents/diagnosis/entry_trace.py — WHO reaches the localized fix site.

Diagnosis (agent.py) localizes a defect at the line that PRODUCES the symptom
(the throw / wrong branch). It never asked the next question a human asks
before touching that line: *who calls it?* — which UI control, in which repo,
acting as which kind of user, sending which request fields. Without that:

  * a rule added at a shared function silently changes OTHER users' paths
    (an end-user rule put into a function an admin screen also calls);
  * a backend fix that depends on a NEW request field is "done" while no
    caller sends that field, so the control the owner uses behaves the same;
  * the fix is "verified" by a synthetic call, never by the caller's real
    request.

This module walks the callers of the localized symbol up to an HTTP route,
then finds every client in the workspace that calls that route, the fields
it sends, and the kind of user that client serves (admin / end user /
system). Deterministic (regex over checkouts, no LLM), stack-agnostic
(C#, Java, Python, JS/TS route + call shapes) and bounded. Nothing here knows
any tenant, product or feature.

The pure core (trace / findings / render_block / apply_caller_gaps) takes an
injectable reader, so it is unit-tested without a repo. Never raises.
"""
from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

try:  # pragma: no cover - logging is optional in pure tests
    from observability.logging import get_logger
    _log = get_logger("squadcode.diagnosis.entry_trace")
except Exception as _imp_err:  # noqa: BLE001
    import logging
    _log = logging.getLogger("squadcode.diagnosis.entry_trace")
    _log.debug("entry_trace.structured_logger_unavailable %s", type(_imp_err).__name__)

MAX_DEPTH = 4
MAX_HITS = 40
_CODE_EXT = (".cs", ".java", ".kt", ".py", ".ts", ".tsx", ".js", ".jsx", ".vue", ".dart", ".php", ".go", ".rb")
_SKIP_PARTS = ("node_modules/", "/dist/", "/bin/", "/obj/", "Migrations/", ".min.js", "/vendor/", "/test", "Tests/",
               ".spec.", ".test.", "/assets/bower_components/", ".bak")

# ── kinds of user (generic roles; tenant-agnostic) ────────────────────────
ADMIN, END_USER, SYSTEM, UNKNOWN = "admin", "end_user", "system", "unknown"

_ADMIN_WORDS = ("admin", "panel", "dashboard", "backoffice", "back-office", "console", "cms", "manage", "staff",
                "operator", "moderator", "supervisor")
_END_USER_WORDS = ("portal", "student", "learner", "customer", "storefront", "shop", "mobile", "mainapp", "client",
                   "website", "site", "front", "public", "app")
_SYSTEM_WORDS = ("cron", "job", "worker", "scheduler", "sync", "webhook", "lambda", "queue", "consumer")

# Words a REQUEST uses to name who performs the action (EN + AR, generic roles).
_REQ_ADMIN = ("admin", "administrator", "dashboard", "control panel", "back office", "backoffice", "staff",
              "supervisor", "لوحة التحكم", "لوحه التحكم", "الأدمن", "الادمن", "المشرف", "المسؤول", "الإدارة",
              "الادارة", "مدير", "داشبورد")
_REQ_END_USER = ("learner", "student", "customer", "visitor", "end user", "portal", "mobile app",
                 "المتدرب", "المتعلم", "الطالب", "العميل", "الزائر", "بوابة", "التطبيق")


def actor_of(*labels: str) -> str:
    """Kind of user a client project serves, from its name / repo / file path."""
    text = " ".join(str(x or "") for x in labels).lower()
    for words, actor in ((_SYSTEM_WORDS, SYSTEM), (_ADMIN_WORDS, ADMIN)):
        for w in words:
            # long words may sit inside a compound name ("newpanel"); short ones need a word start
            if (len(w) >= 5 and w in text) or re.search(rf"(^|[^a-z]){re.escape(w)}([^a-z]|$)", text):
                return actor
    for w in _END_USER_WORDS:
        if re.search(rf"(^|[^a-z]){re.escape(w)}([^a-z]|$)", text):
            return END_USER
    return UNKNOWN


def requested_actors(request_text: str) -> set[str]:
    t = (request_text or "").lower()
    out: set[str] = set()
    if any(w in t for w in _REQ_ADMIN):
        out.add(ADMIN)
    if any(w in t for w in _REQ_END_USER):
        out.add(END_USER)
    return out


# ── reader (injectable) ───────────────────────────────────────────────────
def _keep(rel: str) -> bool:
    r = "/" + rel.replace("\\", "/")
    return r.endswith(_CODE_EXT) and not any(s in r for s in _SKIP_PARTS)


@dataclass
class RepoView:
    """One checkout. grep(regex) → [(rel_path, line_no, text)]; read(rel) → text."""
    project_id: str
    name: str
    root: str = ""
    files: Optional[dict] = None  # in-memory (tests): rel → text

    def _iter_files(self) -> Iterable[tuple[str, str]]:
        if self.files is not None:
            yield from self.files.items()
            return
        for dp, dn, fn in os.walk(self.root):
            dn[:] = [d for d in dn if d not in (".git", "node_modules", "dist", "bin", "obj")]
            for f in fn:
                if f.endswith(_CODE_EXT):
                    p = os.path.join(dp, f)
                    try:
                        with open(p, encoding="utf-8", errors="ignore") as fh:
                            yield os.path.relpath(p, self.root), fh.read()
                    except OSError as e:
                        _log.debug("entry_trace.read_failed", file=f[:120], error=type(e).__name__)
                        continue

    def grep(self, regex: str) -> list[tuple[str, int, str]]:
        if self.files is None and self.root and os.path.isdir(os.path.join(self.root, ".git")):
            try:
                r = subprocess.run(["git", "grep", "-n", "-I", "-P", regex], cwd=self.root,
                                   capture_output=True, text=True, timeout=60)
                hits = []
                for ln in r.stdout.splitlines():
                    parts = ln.split(":", 2)
                    if len(parts) == 3 and parts[1].isdigit() and _keep(parts[0]):
                        hits.append((parts[0], int(parts[1]), parts[2]))
                return hits
            except Exception as e:  # noqa: BLE001
                _log.debug("entry_trace.git_grep_failed", error=type(e).__name__)
        rx = re.compile(regex)
        hits = []
        for rel, text in self._iter_files():
            if not _keep(rel):
                continue
            for i, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    hits.append((rel, i, line))
        return hits

    def read(self, rel: str) -> str:
        if self.files is not None:
            return self.files.get(rel, "")
        try:
            with open(os.path.join(self.root, rel), encoding="utf-8", errors="ignore") as fh:
                return fh.read()
        except OSError as e:
            _log.debug("entry_trace.read_failed", file=rel[:120], error=type(e).__name__)
            return ""


# ── language shapes ───────────────────────────────────────────────────────
_SIG = [
    # C# / Java / Kotlin method
    re.compile(r"^\s*(?:\[[^\]]*\]\s*)*(?:public|private|protected|internal)\b[^=;{}]*?\b([A-Za-z_]\w*)\s*\([^;]*$"),
    # Python
    re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\("),
    # JS/TS: function x(, x(...) {, x = (...) =>
    re.compile(r"^\s*(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_]\w*)\s*\("),
    re.compile(r"^\s*(?:public\s+|private\s+|protected\s+|static\s+|async\s+)*([A-Za-z_]\w*)\s*\([^;]*\)\s*(?::\s*[^={;]+)?\{\s*$"),
    re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_]\w*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|\w+)\s*(?::[^=]*)?=>"),
]
_NOT_METHODS = {"if", "for", "foreach", "while", "switch", "catch", "using", "return", "lock", "fixed", "else",
                "function", "new", "await", "typeof", "sizeof", "nameof", "base", "this"}

_ROUTE_ATTR = [
    re.compile(r"\[Http(Get|Post|Put|Delete|Patch)\s*\(\s*\"([^\"]*)\""),                                          # C#
    re.compile(r"@(Get|Post|Put|Delete|Patch|Request)Mapping\s*\(\s*(?:value\s*=\s*|path\s*=\s*)?\"([^\"]*)\""),  # Java
    re.compile(r"@\w+\.(get|post|put|delete|patch|route)\s*\(\s*['\"]([^'\"]*)['\"]"),                             # Python
    re.compile(r"\b(?:app|router|api|server)\.(get|post|put|delete|patch)\s*\(\s*['\"`]([^'\"`]*)['\"`]"),  # Express
]
_CLASS_ROUTE = re.compile(r"\[Route\s*\(\s*\"([^\"]*)\"\s*\)\]|@RequestMapping\s*\(\s*\"([^\"]*)\"")


def _enclosing(text: str, line_no: int) -> tuple[str, int]:
    lines = text.splitlines()
    for i in range(min(line_no, len(lines)) - 1, -1, -1):
        for rx in _SIG:
            m = rx.match(lines[i])
            if m and m.group(1) not in _NOT_METHODS:
                return m.group(1), i + 1
    return "", 0


def _route_of(text: str, sig_line: int) -> Optional[dict]:
    """HTTP route declared on the method whose signature is at sig_line (a few lines up)."""
    lines = text.splitlines()
    for i in range(sig_line - 1, max(-1, sig_line - 9), -1):
        if i < sig_line - 1 and re.search(r"[;}]\s*$", lines[i]):
            break  # previous member ended: attributes above it are not ours
        for rx in _ROUTE_ATTR:
            m = rx.search(lines[i])
            if not m:
                continue
            verb = m.group(1).upper()
            verb = "ANY" if verb in ("REQUEST", "ROUTE") else verb
            path = m.group(2)
            prefix = ""
            if not path.startswith(("/", "~/")):
                for j in range(i, -1, -1):
                    cm = _CLASS_ROUTE.search(lines[j])
                    if cm and re.search(r"\bclass\b", "\n".join(lines[j:j + 6])):
                        prefix = cm.group(1) or cm.group(2) or ""
                        break
            full = path[1:] if path.startswith("~") else re.sub(r"/+", "/", "/" + prefix.strip("/") + "/" + path)
            return {"method": verb, "path": full if full.startswith("/") else "/" + full,
                    "segment": path.strip("/~")}
    return None


def _call_rx(symbol: str) -> str:
    return rf"(?<![A-Za-z0-9_]){re.escape(symbol)}\s*\("


def _is_definition(line: str, symbol: str) -> bool:
    s = re.escape(symbol)
    if re.search(rf"(?:await|return|=|\.)\s*[\w.]*{s}\s*\(", line):
        return False
    return bool(re.search(rf"\b(?:Task|void|string|int|bool|object|def|function|async|public|private|protected|internal)\b[^(]*\b{s}\s*\(", line)
                or re.match(rf"^\s*{s}\s*\([^)]*\)\s*(?::[^{{]*)?\{{?\s*$", line))


# ── trace ─────────────────────────────────────────────────────────────────
@dataclass
class EntryTrace:
    target: dict = field(default_factory=dict)
    chain: list = field(default_factory=list)     # backend frames up to the route handlers
    routes: list = field(default_factory=list)    # {method, path, project, file, line, handler}
    callers: list = field(default_factory=list)   # client call sites of those routes
    actors: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"target": self.target, "chain": self.chain[:12], "routes": self.routes[:6],
                "callers": self.callers[:10], "actors": self.actors}


def _backend_view(rc: dict, views: list) -> Optional[RepoView]:
    pid = str(rc.get("project_id") or "")
    f = str(rc.get("file") or "")
    for v in views:
        if pid and v.project_id == pid:
            return v
    for v in views:
        if f and v.read(f):
            return v
    return None


def trace(rc: dict, views: list, max_depth: int = MAX_DEPTH) -> Optional[EntryTrace]:
    """Walk callers of rc.symbol (or the function enclosing rc.file:rc.line) to HTTP routes, then
    find every workspace client calling those routes. None when nothing could be traced."""
    try:
        be = _backend_view(rc, views)
        if be is None:
            return None
        text = be.read(str(rc.get("file") or ""))
        tokens = re.findall(r"[A-Za-z_]\w*", str(rc.get("symbol") or ""))
        symbol = tokens[-1] if tokens else ""
        if text and rc.get("line") and (not symbol or not re.search(_call_rx(symbol), text)):
            symbol = _enclosing(text, int(rc.get("line") or 0))[0] or symbol
        if not symbol:
            return None
        # Other functions the diagnosis names as part of the fix (same pattern elsewhere) are traced too.
        targets = [symbol]
        for tok in re.findall(r"[A-Za-z_]\w{5,}", str(rc.get("symbol") or "") + " " + str(rc.get("minimal_fix_target") or "")):
            if tok not in targets and len(targets) < 4 and any(
                    _is_definition(line, tok) for _r, _l, line in be.grep(_call_rx(tok))[:MAX_HITS]):
                targets.append(tok)
        et = EntryTrace(target={"project": be.project_id, "file": rc.get("file"), "symbol": symbol,
                                "also": targets[1:]})
        frontier, seen = list(targets), set(targets)
        for depth in range(max_depth):
            nxt = []
            for sym in frontier:
                for rel, ln, line in be.grep(_call_rx(sym))[:MAX_HITS]:
                    if _is_definition(line, sym):
                        continue
                    body = be.read(rel)
                    caller, sig_line = _enclosing(body, ln)
                    if not caller:
                        continue  # (a same-name caller is fine: controller action → service method)
                    et.chain.append({"depth": depth + 1, "callee": sym, "caller": caller, "file": rel, "line": ln})
                    route = _route_of(body, sig_line)
                    if route:
                        route.update({"project": be.project_id, "file": rel, "line": sig_line, "handler": caller})
                        if all(r.get("path") != route["path"] for r in et.routes):
                            et.routes.append(route)
                    elif caller not in seen:
                        seen.add(caller)
                        nxt.append(caller)
            frontier = nxt[:12]
            if not frontier:
                break
        if text and not et.routes:  # the localized function may itself be the handler
            for i, ln in enumerate(text.splitlines(), 1):
                m = _SIG[0].match(ln) or _SIG[1].match(ln)
                if m and m.group(1) == symbol:
                    r = _route_of(text, i)
                    if r:
                        r.update({"project": be.project_id, "file": rc.get("file"), "line": i, "handler": symbol})
                        et.routes.append(r)
                    break
        for route in et.routes:
            et.callers.extend(_clients_of(route, views, be))
        et.actors = sorted({c["actor"] for c in et.callers})
        return et if (et.routes or et.chain) else None
    except Exception as e:  # noqa: BLE001
        _log.warning("entry_trace.failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        return None


def _clients_of(route: dict, views: list, backend: RepoView) -> list:
    seg = route.get("segment") or ""
    path = (route.get("path") or "").rstrip("/")
    if not seg or len(seg) < 4:
        return []
    last = seg.split("/")[-1]
    if "{" in last:
        return []
    needle = re.escape(path) if path.count("/") >= 2 and "{" not in path else re.escape("/" + last)
    rx = "(?i)" + needle + r"(?![A-Za-z0-9_-])"
    out = []
    for v in views:
        if v is backend:
            continue
        for rel, ln, _line in v.grep(rx)[:MAX_HITS]:
            body = v.read(rel)
            fn, _ = _enclosing(body, ln)
            sends, surface = _payload_and_surface(v, fn)
            out.append({"project": v.project_id, "repo": v.name, "file": rel, "line": ln, "function": fn,
                        "route": f"{route.get('method')} {route.get('path')}",
                        "actor": actor_of(v.name, v.project_id, rel, surface.get("file", "")),
                        "sends": sends, "surface": surface})
    return out


_KEY = re.compile(r"^\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?\s*:(?!:)")


def _object_keys(body_lines: list) -> list:
    keys = []
    for ln in body_lines:
        m = _KEY.match(ln)
        if m and m.group(1) not in keys and m.group(1) not in ("case", "default"):
            keys.append(m.group(1))
    return keys


def _payload_and_surface(v: RepoView, fn: str) -> tuple:
    """Fields the client sends: object keys built in the function that calls the client method
    (service method → the screen/component calling it). Best-effort."""
    if not fn:
        return [], {}
    for rel, cln, line in v.grep(rf"[.\s]{re.escape(fn)}\s*\(")[:MAX_HITS]:
        if _is_definition(line, fn):
            continue
        text = v.read(rel)
        caller, sig = _enclosing(text, cln)
        if not sig:
            continue
        keys = _object_keys(text.splitlines()[sig - 1:cln])
        if keys:
            return keys, {"file": rel, "function": caller, "line": cln}
    return [], {}


# ── findings ──────────────────────────────────────────────────────────────
def findings(et, request_text: str) -> list:
    if et is None:
        return []
    d = et.to_dict() if isinstance(et, EntryTrace) else et
    callers = d.get("callers") or []
    known = set(d.get("actors") or []) - {UNKNOWN}
    want = requested_actors(request_text)
    out = []
    if want:
        hit = [c for c in callers if c.get("actor") in want]
        if hit:
            out.append({"kind": "requested_surface_reaches", "actors": sorted(want),
                        "via": [f"{c['repo']}:{(c.get('surface') or {}).get('file') or c['file']} → {c['route']}" for c in hit[:3]]})
        elif callers:
            out.append({"kind": "requested_surface_not_traced", "actors": sorted(want)})
    if len(known) > 1 or (want and known and (known - want)):
        out.append({"kind": "shared_target", "actors": sorted(known)})
    return out


def render_block(et, request_text: str = "") -> str:
    """Spec-gen prompt block: who reaches the fix site and what that means for the plan."""
    if not isinstance(et, dict) or not (et.get("routes") or et.get("callers")):
        return ""
    tgt = et.get("target") or {}
    lines = ["## 🧭 WHO REACHES THIS CODE (caller trace — read before planning)", "",
             f"Fix site `{tgt.get('symbol')}` ({tgt.get('file')}) is reached through:"]
    for r in (et.get("routes") or [])[:4]:
        lines.append(f"  • {r.get('method')} {r.get('path')}  ← handler `{r.get('handler')}` ({r.get('file')}:{r.get('line')})")
    for c in (et.get("callers") or [])[:6]:
        sends = ", ".join(c.get("sends") or []) or "?"
        surf = c.get("surface") or {}
        where = f"{surf.get('file')}::{surf.get('function')}" if surf.get("file") else f"{c.get('file')}::{c.get('function')}"
        lines.append(f"    – caller [{c.get('actor')}] project `{c.get('project')}` {where} sends {{{sends}}} → {c.get('route')}")
    rules = []
    for f in findings(et, request_text):
        if f["kind"] == "requested_surface_reaches":
            rules.append("The request is about the " + "/".join(f["actors"]) + " action, which reaches this code via "
                         + "; ".join(f["via"]) + ". Change the behaviour OF THAT PATH, as the request asks.")
        elif f["kind"] == "requested_surface_not_traced":
            rules.append("The request names a " + "/".join(f["actors"]) + " action but no such caller reaches this "
                         "code — re-localize from that screen's control before changing anything here.")
        elif f["kind"] == "shared_target":
            rules.append("This code is shared by " + ", ".join(f["actors"]) + " paths. A rule added or removed here "
                         "changes ALL of them: scope it to the path the request is about (decide in that path's "
                         "handler or pass an explicit parameter from it), and state what happens to the other paths.")
    rules.append("If the fix needs any caller to send something new (a field, flag or parameter), add a todo IN THAT "
                 "CALLER'S PROJECT that sends it from the control above — a backend-only change does not change "
                 "what the user's click does.")
    rules.append("Verification: replay the caller's real request (method, path and the fields listed above) for the "
                 "reported case and show the before/after result; a synthetic service-level call is not proof.")
    lines += ["", "Rules for this plan:"] + [f"  {i + 1}. {r}" for i, r in enumerate(rules)]
    return "\n".join(lines)


# ── plan check: new request inputs no caller sends ────────────────────────
_INPUT_CTX = re.compile(r"(request|body|payload|param|parameter|field|send|sends|sent|query|input|flag|"
                        r"يرسل|ترسل|حقل|باراميتر|معامل|الطلب)", re.I)
_TICKED = re.compile(r"`([a-z][A-Za-z0-9_]{2,40})`")


def caller_gaps(spec: dict, et) -> list:
    """New request inputs a todo makes the backend read, that no traced caller sends, while no
    todo targets a caller's project. Each gap → {field, caller_projects}."""
    if not isinstance(spec, dict) or not isinstance(et, dict):
        return []
    callers = et.get("callers") or []
    if not callers:
        return []
    caller_projects = sorted({c.get("project") for c in callers if c.get("project")})
    sent = {k for c in callers for k in (c.get("sends") or [])}
    todos = spec.get("todos") or []
    targeted = {p for t in todos for p in (t.get("project_ids") or [])}
    if targeted & set(caller_projects):
        return []
    gaps: dict = {}
    for t in todos:
        txt = " ".join(str(t.get(k) or "") for k in ("description", "acceptance", "title"))
        for m in _TICKED.finditer(txt):
            name = m.group(1)
            window = txt[max(0, m.start() - 80): m.end() + 80]
            if name in sent or not _INPUT_CTX.search(window):
                continue
            gaps.setdefault(name, {"field": name, "caller_projects": caller_projects})
    return list(gaps.values())


def apply_caller_gaps(spec: dict, et, request_text: str = "") -> list:
    """Add one todo per caller project so the field the backend now reads is actually sent by the
    control the request is about. Mutates spec; returns the gaps. Never raises."""
    try:
        gaps = caller_gaps(spec, et)
        if not gaps:
            return []
        want = requested_actors(request_text)
        callers = (et or {}).get("callers") or []
        pick = [c for c in callers if c.get("actor") in want] or callers
        pick = sorted(pick, key=lambda c: (not c.get("sends"), not (c.get("surface") or {}).get("file")))
        by_project: dict = {}
        for c in pick:
            by_project.setdefault(c.get("project"), c)
        fields = ", ".join(f"`{g['field']}`" for g in gaps)
        todos = spec.setdefault("todos", [])
        for pid, c in by_project.items():
            surf = c.get("surface") or {}
            where = (f"{surf.get('file')} ({surf.get('function')})" if surf.get("file")
                     else f"{c.get('file')} ({c.get('function')})")
            todos.append({
                "description": (f"Send {fields} from the control that calls {c.get('route')} in {where}, and give "
                                f"the user a way to provide it there. The backend change reads {fields}; today this "
                                f"caller sends only {{{', '.join(c.get('sends') or [])}}}, so without this todo the "
                                f"user's action behaves exactly as before."),
                "acceptance": (f"Replaying the user's action from {where} sends {fields} to {c.get('route')} and "
                               f"the reported case now gets the requested result."),
                "project_ids": [pid],
                "added_by": "caller_gap_guard",
            })
        _log.info("entry_trace.caller_gaps_applied", fields=[g["field"] for g in gaps], projects=list(by_project))
        return gaps
    except Exception as e:  # noqa: BLE001
        _log.warning("entry_trace.caller_gaps_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        return []


# ── production wiring ─────────────────────────────────────────────────────
def enabled(tenant_id: str = "") -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001
        _log.debug("entry_trace.flag_read_failed", error=type(e).__name__)
        return True


def checkout_views(projects: list, github_token: str,
                   clone: Optional[Callable[[str, str], str]] = None, limit: int = 8) -> list:
    """Shallow checkouts of the workspace projects (bounded). clone(repo_full, token) → path."""
    from v2.hunter.runner import _repo_full_from_project  # noqa: PLC0415
    views = []
    for p in (projects or [])[:limit]:
        rf = _repo_full_from_project(p or {})
        if not rf:
            continue
        path = (clone or _default_clone)(rf, github_token)
        if path:
            views.append(RepoView(project_id=str((p or {}).get("id") or ""),
                                  name=f"{(p or {}).get('name') or ''} {rf}", root=path))
    return views


def _default_clone(repo_full: str, token: str) -> str:
    import tempfile  # noqa: PLC0415

    from workspace.child_env import scrubbed_run  # noqa: PLC0415
    if not token:
        return ""
    tmp = tempfile.mkdtemp(prefix="entry_trace_")
    repo = f"{tmp}/repo"
    authed = f"https://x-access-token:{token}@github.com/{repo_full}.git"
    r = scrubbed_run(["git", "clone", "--depth", "1", "-q", authed, repo], capture_output=True, timeout=240)
    return repo if r.returncode == 0 else ""


def trace_for_root_cause(rc_dict: dict, projects: list, github_token: str) -> Optional[dict]:
    """Blocking. Checkouts → trace → dict (or None). Temp checkouts are removed."""
    import shutil  # noqa: PLC0415
    views = checkout_views(projects, github_token)
    try:
        et = trace(rc_dict, views)
        return et.to_dict() if et else None
    finally:
        for v in views:
            if v.root:
                shutil.rmtree(os.path.dirname(v.root), ignore_errors=True)


def post_parse(parsed, discovery, derive_coverage, message: str = "", tenant_id: str = "") -> None:
    """spec_generator hook (keeps the frozen module flat): derive coverage, then the caller-gap guard
 when diagnosis attached a caller trace. Never raises."""
    derive_coverage(parsed, discovery)
    try:
        rc = discovery.get("discovery_root_cause") if isinstance(discovery, dict) else None
        et = rc.get("entry_trace") if isinstance(rc, dict) else None
        if not isinstance(parsed, dict) or not isinstance(et, dict):
            return
        apply_caller_gaps(parsed, et, message or str(et.get("request") or ""))
    except Exception as e:  # noqa: BLE001
        _log.warning("entry_trace.post_parse_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
