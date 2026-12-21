"""v2/journey/reach.py — stdlib only: what a journey can REACH in a multi-service stack
(sq-journey-reach-actors, 2026-11-18).

A request can change a page or an endpoint served by ANOTHER service of the stack (an SSO /
identity service, an admin service, a server-rendered back-end page) — not only the main
front-end app. From each started service's CODE:
  * service_pages(root): its server-rendered / static pages — ASP.NET Razor Pages (@page),
    MVC controllers whose actions return View(), wwwroot/*.html, Express routes that
    res.render / res.sendFile, Next.js pages/ + app/ routes, Flask render_template routes;
  * front_service_keys(front_root, services): the front's config keys that point at a service
    (e.g. authServer: 'https://auth.example.com' + the front calls authServer + '/account/loginv2',
    a route of the SSO service) — they are pointed at the local front's same-origin proxy
    "/__sq/<service>/", which forwards to that service (no CORS, no live host);
  * changed_pages(pages, changed): the service pages a PR's changed files render.
The journey then opens a service page on THAT service's own local URL, calls its API, and the
visual check screenshots it.
"""
from __future__ import annotations

import os
import re
import sys

PROXY_ROOT = "/__sq/"
_SKIP = {"node_modules", "bin", "obj", ".git", "dist", "build", "out", "vendor", "__pycache__", ".next", "coverage",
         "lib", "test", "tests", "Tests"}
_STATIC_SKIP = re.compile(r"(?i)(^|/)(e-?mails?|mail|templates?|lib|libs|vendor|node_modules|swagger)(/|$)")


def debug(msg: str) -> None:
    sys.stderr.write("reach: %s\n" % msg)


def _read(p: str, limit: int = 300_000) -> str:
    if not os.path.isfile(p):
        return ""
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            return f.read(limit)
    except OSError:
        debug("ignored %s (reach.py:_read)" % sys.exc_info()[0].__name__)
        return ""


def _files(root: str, exts: tuple, limit: int = 5000, keep_www: bool = True) -> list:
    out = []
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in _SKIP and not d.startswith(".") and (keep_www or d != "wwwroot")]
        for f in fns:
            if f.endswith(exts):
                out.append(os.path.relpath(os.path.join(dp, f), root).replace(os.sep, "/"))
                if len(out) >= limit:
                    return out
    return out


def _norm(path: str) -> str:
    p = "/" + re.sub(r"/+", "/", path.strip().strip("/"))
    p = re.sub(r"\{(\w+)(?::[^}]*)?\??\}", r"{\1}", p)
    return p if p != "/" else "/"


def _join(a: str, b: str) -> str:
    if b.startswith("/") or b.startswith("~/"):
        return _norm(b.lstrip("~"))
    return _norm((a or "").rstrip("/") + "/" + (b or ""))


# ── pages ────────────────────────────────────────────────────────────────────
def _razor_pages(root: str, files: list) -> list:
    out = []
    for rel in files:
        m = re.search(r"(?:^|/)Pages/(.+)\.cshtml$", rel)
        if not m or os.path.basename(rel).startswith("_") or "/Shared/" in "/" + m.group(1) + "/":
            continue
        head = _read(os.path.join(root, rel), 4000)
        d = re.search(r'^\s*@page(?:\s+"([^"]*)")?', head, re.M)
        if not d:
            continue
        base = "/" + re.sub(r"(^|/)Index$", "", m.group(1)).lower()
        tmpl = d.group(1) or ""
        path = _norm(tmpl) if tmpl.startswith("/") else _join(base, tmpl) if tmpl else _norm(base)
        out.append({"path": path, "file": rel, "kind": "razor"})
    return out


_ATTR = re.compile(r'\[(?:Http(Get|Post|Put|Delete|Patch)|Route|AcceptVerbs)\s*\(\s*(?:"([^"]*)")?[^\]]*\]')


def _mvc_pages(root: str, files: list) -> list:
    out = []
    for rel in files:
        if not rel.endswith(".cs") or "Controller" not in rel:
            continue
        t = _read(os.path.join(root, rel))
        for cm in re.finditer(r"class\s+(\w+?)Controller\s*:\s*(\w+)", t):
            if cm.group(2) in ("ControllerBase", "ApiController"):
                continue
            ctrl = cm.group(1)
            pre = t[max(0, cm.start() - 400):cm.start()]
            croute = ""
            for a in re.finditer(r'\[Route\s*\(\s*"([^"]*)"', pre):
                croute = a.group(1)
            croute = croute.replace("[controller]", ctrl.lower())
            body = t[cm.end():]
            nxt = re.search(r"\n\s*(?:public\s+)?(?:sealed\s+|abstract\s+|partial\s+)*class\s+\w+", body)
            body = body[:nxt.start()] if nxt else body
            ms = list(re.finditer(r"((?:\s*\[[^\]]*\]\s*)*)\s*public\s+(?:async\s+|virtual\s+|override\s+)*"
                                  r"(?:Task<)?(?:IActionResult|ActionResult|ViewResult|PartialViewResult)>?\s+(\w+)\s*\(", body))
            for i, mm in enumerate(ms):
                seg = body[mm.end(): ms[i + 1].start() if i + 1 < len(ms) else len(body)]
                if not re.search(r"\b(?:Partial)?View\s*\(", seg):
                    continue
                attrs = mm.group(1) or ""
                verbs = [a.group(1) for a in _ATTR.finditer(attrs) if a.group(1)]
                if verbs and "Get" not in verbs:
                    continue
                tmpl = next((a.group(2) for a in _ATTR.finditer(attrs) if a.group(2) is not None), None)
                action = mm.group(2)
                if tmpl is not None:
                    path = _join(croute, tmpl.replace("[action]", action.lower()))
                elif croute:
                    path = _join(croute, "" if action == "Index" else action.lower())
                else:
                    path = "/" if (ctrl, action) == ("Home", "Index") else \
                        _norm(ctrl.lower() + ("" if action == "Index" else "/" + action.lower()))
                view = "Views/%s/%s.cshtml" % (ctrl, action)
                out.append({"path": path, "file": rel, "kind": "mvc", "view": view})
    return out


def _static_pages(root: str, files: list) -> list:
    out = []
    for rel in files:
        m = re.search(r"(?:^|/)(?:wwwroot|public|static)/(.+\.html?)$", rel)
        if m and not _STATIC_SKIP.search(m.group(1)) and not rel.startswith(("node_modules", "src/")):
            out.append({"path": "/" + re.sub(r"(^|/)index\.html?$", r"\1", m.group(1)).rstrip("/") or "/",
                        "file": rel, "kind": "static"})
    return out


def _express_pages(root: str, files: list) -> list:
    out = []
    for rel in files:
        if not rel.endswith((".js", ".ts", ".mjs", ".cjs")) or "/pages/" in "/" + rel or "/app/" in "/" + rel:
            continue
        t = _read(os.path.join(root, rel))
        if "res.render" not in t and "sendFile" not in t:
            continue
        for m in re.finditer(r"""\b(?:app|router|\w+Router)\.get\(\s*['"](/[^'"]*)['"]""", t):
            if re.search(r"res\.(?:render|sendFile)\s*\(", t[m.end():m.end() + 800].split(".get(")[0]):
                out.append({"path": _norm(re.sub(r":(\w+)", r"{\1}", m.group(1))), "file": rel, "kind": "express"})
    return out


def _next_pages(root: str, files: list) -> list:
    if not os.path.isfile(os.path.join(root, "package.json")) or '"next"' not in _read(os.path.join(root, "package.json")):
        return []
    out = []
    for rel in files:
        m = re.match(r"(?:src/)?pages/(.+)\.(?:tsx|jsx|js|ts)$", rel)
        if m and not re.search(r"(^|/)(_app|_document|_error|api/)", m.group(1)):
            p = re.sub(r"(^|/)index$", "", m.group(1))
            out.append({"path": _norm(re.sub(r"\[(?:\.\.\.)?(\w+)\]", r"{\1}", p)), "file": rel, "kind": "next"})
        m = re.match(r"(?:src/)?app/(?:(.*)/)?page\.(?:tsx|jsx|js|ts)$", rel)
        if m:
            segs = [s for s in (m.group(1) or "").split("/") if s and not s.startswith("(") and not s.startswith("@")]
            out.append({"path": _norm(re.sub(r"\[(?:\.\.\.)?(\w+)\]", r"{\1}", "/".join(segs))), "file": rel,
                        "kind": "next"})
    return out


def _flask_pages(root: str, files: list) -> list:
    out = []
    for rel in files:
        if not rel.endswith(".py"):
            continue
        t = _read(os.path.join(root, rel))
        if "render_template" not in t:
            continue
        for m in re.finditer(r"""@\w+\.(?:route|get)\(\s*['"](/[^'"]*)['"]""", t):
            if "render_template" in t[m.end():m.end() + 1200].split("\n@")[0]:
                out.append({"path": _norm(re.sub(r"<(?:\w+:)?(\w+)>", r"{\1}", m.group(1))), "file": rel, "kind": "flask"})
    return out


def service_pages(root: str, limit: int = 80) -> list:
    """[{"path", "file", "kind"(, "view")}] — the pages a service renders itself (module doc)."""
    if not root or not os.path.isdir(root):
        return []
    files = _files(root, (".cshtml", ".cs", ".html", ".htm", ".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs", ".py"))
    out: list = []
    seen = set()
    for fn in (_razor_pages, _mvc_pages, _static_pages, _express_pages, _next_pages, _flask_pages):
        try:
            got = fn(root, files)
        except Exception as e:  # noqa: BLE001 — one extractor never stops the others
            debug("ignored %s (reach.py:%s)" % (type(e).__name__, fn.__name__))
            got = []
        for p in got:
            if p["path"].lower() not in seen:
                seen.add(p["path"].lower())
                out.append(p)
    out.sort(key=lambda p: ("{" in p["path"], p["path"].lower().startswith("/error"), len(p["path"])))
    return out[:limit]


def changed_pages(pages: list, changed: list, limit: int = 6) -> list:
    """PURE. The pages a PR's changed files (repo-relative paths) render: the page's own file, its MVC
    view, or a shared layout / partial / stylesheet of the service (then its first pages)."""
    ch = {str(c).replace("\\", "/").lstrip("./") for c in changed or []}
    hit, shared = [], False
    for p in pages or []:
        if "{" in p["path"]:
            continue
        if p["file"] in ch or any(c.endswith("/" + p.get("view", "\0")) or c == p.get("view") for c in ch):
            hit.append(p)
    for c in ch:
        if re.search(r"(^|/)(_[^/]*\.cshtml|Shared/|layouts?/)|\.(css|scss|less)$", c) and not re.search(r"(?i)e-?mails?/", c):
            shared = True
    if shared:
        hit += [p for p in pages or [] if "{" not in p["path"] and p not in hit][:3]
    return hit[:limit]


# ── front → service wiring ─────────────────────────────────────────────────
_ENV_URL = re.compile(r"""(\b[A-Za-z_]\w*)\s*:\s*(['"])(https?://[^'"]*)\2""")
_DOTENV_URL = re.compile(r"^\s*((?:VITE|REACT_APP|NEXT_PUBLIC)_\w+)\s*=\s*['\"]?(https?://\S+?)['\"]?\s*$", re.M)


def _tokens(name: str) -> set:
    return {t for t in re.split(r"[^a-z0-9]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", name).lower()) if len(t) >= 2}


def _route_rx(path: str) -> re.Pattern:
    segs = [s for s in str(path).split("?")[0].strip("/").split("/") if s]
    return re.compile("^/" + "/".join("[^/]+" if (s.startswith("{") or s.startswith(":")) else re.escape(s.lower())
                                      for s in segs) + "/?$")


def _served(path: str, routes: list, pages: list) -> bool:
    p = "/" + re.sub(r"\$\{[^}]*\}|\{\w+\}", "1", path.split("?")[0]).strip("/").lower()
    if p == "/" or p.startswith("/1"):        # the bare origin / a dynamic first segment proves nothing
        return False

    def specific(r):         # "/" and catch-all routes ({*path}, :slug first) match anything — never evidence
        first = (str(r.get("path") or "") if isinstance(r, dict) else str(r)).strip("/").split("/")[0]
        return bool(first) and not first.startswith(("{", ":", "*"))
    return any(_route_rx(str(r.get("path") or "") if isinstance(r, dict) else str(r)).match(p)
               for r in list(routes or []) + list(pages or []) if specific(r))


def env_url_keys(front_root: str) -> list:
    """[(file, key, url)] — URL-valued config keys of the front (environment*.ts, .env*)."""
    out = []
    envd = os.path.join(front_root, "src", "environments")
    if os.path.isdir(envd):
        for f in sorted(os.listdir(envd)):
            if f.startswith("environment") and f.endswith(".ts"):
                rel = "src/environments/" + f
                for m in _ENV_URL.finditer(_read(os.path.join(front_root, rel))):
                    out.append((rel, m.group(1), m.group(3)))
    for f in (".env", ".env.production", ".env.local", ".env.development"):
        for m in _DOTENV_URL.finditer(_read(os.path.join(front_root, f))):
            out.append((f, m.group(1), m.group(2)))
    return out


def call_paths(front_root: str, key: str, limit_files: int = 4000) -> list:
    """Paths the front calls on a config key: key + '/x' and template strings ending in key}/x."""
    k = re.escape(key)
    rx = re.compile(r"\b" + k + r"\s*\+\s*['\"\x60](/[^'\"\x60?]*)|\$\{[^}]*\b" + k + r"\s*\}(/[^\x60?\s'\"]*)")
    out = []
    src = os.path.join(front_root, "src") if os.path.isdir(os.path.join(front_root, "src")) else front_root
    for rel in _files(src, (".ts", ".tsx", ".js", ".jsx", ".vue", ".svelte"), limit=limit_files, keep_www=False):
        if re.search(r"\.(spec|test)\.", rel):
            continue
        t = _read(os.path.join(src, rel))
        if key not in t:
            continue
        for m in rx.finditer(t):
            out.append(m.group(1) or m.group(2))
    return out[:200]


def front_service_keys(front_root: str, services: list, *, skip_keys: set = frozenset()) -> list:
    """[{"file", "key", "service", "why"}] — front config keys that point at a started service:
    the paths the front calls on the key are that service's routes / pages (most matches wins), or
    else the key's name names the service (ssoServer ↔ sso)."""
    if not front_root or not services:
        return []
    keys = env_url_keys(front_root)
    out = []
    names = {k for _f, k, _u in keys if k not in skip_keys}
    best: dict = {}
    for k in sorted(names):
        paths = call_paths(front_root, k)
        score = []
        for s in services:
            n = sum(1 for p in paths if _served(p, s.get("routes") or [], s.get("pages") or []))
            name_hit = bool(_tokens(k) & (_tokens(s["repo"]) - {"api", "app", "service", "server", "web"}))
            score.append((n, name_hit, s["repo"]))
        n, name_hit, repo = max(score) if score else (0, False, "")
        if n or name_hit:
            best[k] = (repo, f"{n} call(s) on its routes" if n else "the key names the service")
    for f, k, _u in keys:
        if k in best:
            out.append({"file": f, "key": k, "service": best[k][0], "why": best[k][1]})
    return out


__all__ = ["service_pages", "changed_pages", "front_service_keys", "env_url_keys", "call_paths", "PROXY_ROOT"]
