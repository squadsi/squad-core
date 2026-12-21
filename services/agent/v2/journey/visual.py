"""v2/journey/visual.py — Squad LOOKS at the UI it changed.

For every request whose PRs touch front-end files, inside the same journey run (the
throwaway local stack of v2/journey is already up):

  1. prepare()         the PRs' changed files -> is there a UI change at all; the front repo
                       is cloned a second time at the PR's BASE branch;
  2. plan_base_front() the stack serves that base front too (stack_journey.py builds it right
                       after the head front: same memory peak, node_modules hard-linked when
                       the lockfile is the same);
  3. capture()         the changed / affected ROUTES (route table parsed from the code:
                       Angular / Vue / React-Router object configs, <Route path element>,
                       Next.js pages/ + app/ dirs; a changed child component is followed to the
                       routed page that renders it via its selector or import; i18n keys to
                       the templates that use them; global files -> the journey's pages / the
                       root), at most MAX_ROUTES, plus 1-2 unchanged SIBLING pages; screenshots
                       at desktop 1280 and mobile 390, head AND base, + measured layout facts
                       (horizontal overflow, elements off the screen, broken images, covered
                       call-to-action buttons, Latin-only strings on an Arabic page) — the
                       browser service's /journey-flow op=shots (runner.browser);
  4. on_finish()       ONE vision call per route pair (Claude Sonnet 5.5 on Squad's Bedrock,
                       fixed rubric: overflow/clipping, unreadable contrast, hidden or
                       overlapping CTA, broken images, RTL/Arabic mistakes, untranslated
                       strings, inconsistency with the sibling pages, does the change visibly
                       do what the request asked) + measured regressions; a HIGH finding NEW in
                       the after image is the success-gate blocker `visual_regression` (the PR
                       stays a draft with why + next); a defect the base branch already has is a
                       note, never a blocker; medium / low are notes. Screenshots go to the
                       goal-run shot store (signed app links — the way goal-run / runtime-diag
                       PR screenshots already work); a replaceable "Visual check" section with
                       before/after images + findings + the cost goes on every open PR.
  Not runnable (no local stack, capacity, base build failed …) -> an honest
  "Visual check not run: <reason>" section, never a silent pass, never a blocker.

Cost bound: <= MAX_ROUTES vision calls per request (one per route pair; siblings ride along
as context images); the per-request cost is in the PR section and the result card.
(default on; "off" in the flag store = rollback: no capture, no
review, no section, no blocker). SQ_VISUAL_REVIEW_MODEL overrides the model id.
Never raises into the journey run.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shutil
import sys
import time
from typing import Any, Callable, Optional

from observability.logging import get_logger
from v2.journey import walk as _walk

log = get_logger("squadcode.journey.visual")

MODEL_FLAG = "SQ_VISUAL_REVIEW_MODEL"
DEFAULT_MODEL = ""  # squad-core: SQ_VISUAL_REVIEW_MODEL or the "visual_review" stage model
_OFF = ("0", "off", "false", "no")
KEY = "visual"
BLOCKER_KIND = "visual_regression"
MAX_ROUTES = 8
MAX_SIBLINGS = 2
VIEWPORTS = [{"name": "desktop", "width": 1280, "height": 900}, {"name": "mobile", "width": 390, "height": 844}]
NOT_RUN, CAPTURED, PASSED, FAILED = "not_run", "captured", "passed", "failed"
SECTION_START = "<!-- sq:visual:start -->"
SECTION_END = "<!-- sq:visual:end -->"
_SECTION_RX = re.compile(re.escape(SECTION_START) + r"[\s\S]*?" + re.escape(SECTION_END) + r"\n?")
_FALLBACK_RATES = (2.0, 10.0)      # Sonnet 5.5 official USD per 1M in / out, if cost.pricing is unavailable


def model_id(tenant_id: str = "") -> str:
    """SQ_VISUAL_REVIEW_MODEL or the 'visual_review' stage model (ModelNotConfigured if neither)."""
    from claude_runner import _get_litellm_model  # noqa: PLC0415
    from flags.service import env_or_flag  # noqa: PLC0415
    m = str(env_or_flag(MODEL_FLAG, DEFAULT_MODEL, tenant_id=tenant_id or None) or "").strip()
    return m or _get_litellm_model("visual_review")[0]


# ── PURE: which files are front-end ─────────────────────────────────────────
FRONT_FILE_RX = re.compile(r"\.(html?|css|scss|sass|less|styl|tsx?|jsx?|mjs|vue|svelte|astro)$"
                           r"|(^|/)(i18n|locales?|lang|translations?)/[^/]+\.(json|ya?ml|po|xlf)$"
                           r"|(^|/)(assets|public|static)/.+\.(png|jpe?g|svg|webp|gif)$", re.I)
TEST_FILE_RX = re.compile(r"\.(spec|test|stories|e2e|cy)\.[a-z]+$|(^|/)(e2e|__tests__|__mocks__|tests?|cypress|playwright)/",
                          re.I)
GLOBAL_FILE_RX = re.compile(r"(^|/)(styles?\.(s?css|less|sass)|index\.html|tailwind\.config\.[jt]s|theme[^/]*\.(s?css|ts)|"
                            r"_variables\.s?css|app\.component\.(html|s?css|ts)|global[^/]*\.(s?css)|"
                            r"(i18n|locales?|lang|translations?)/[^/]+)$", re.I)
_I18N_RX = re.compile(r"(^|/)(i18n|locales?|lang|translations?)/", re.I)


def is_front_file(path: str, *, front_repo: bool = True) -> bool:
    """PURE. A UI file (tests and server code never count). In a repo that is not the
    project's front only obvious view files count."""
    p = str(path or "")
    if not p or TEST_FILE_RX.search(p) or not FRONT_FILE_RX.search(p):
        return False
    if not front_repo:
        return bool(re.search(r"\.(html?|css|scss|sass|less|tsx|jsx|vue|svelte|astro)$", p, re.I)) and \
            not re.search(r"(^|/)(Views|Templates|EmailTemplates|Emails?|wwwroot)/", p)
    return not re.search(r"(^|/)(server|api)/", p)


def front_changes(changes: list, front_repos: Optional[set] = None) -> list:
    """PURE. changes = [{"repo": "Owner/name", "files": [{"path", "status", "patch"}]}] ->
    [{"repo": short, "path", "status", "patch"}] of the UI files (front_repos = short names of the
    project's front repos; None = judge by file type only)."""
    out = []
    for c in changes or []:
        short = str(c.get("repo") or "").split("/")[-1]
        fr = True if front_repos is None else short in front_repos
        for f in c.get("files") or []:
            if f.get("status") != "removed" and is_front_file(f.get("path"), front_repo=fr):
                out.append({"repo": short, "path": f["path"], "status": f.get("status") or "", "patch": f.get("patch") or ""})
    return out


# ── PURE (given the checkout): the front's route table, from code ────────────
def _read(p: str, limit: int = 400_000) -> str:
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            return f.read(limit)
    except OSError:
        log.debug("visual.ignored", at="visual.py:_read", error="OSError")
        return ""


def _src_files(root: str, rx: str = r".+\.(ts|tsx|js|jsx|vue|html)$", limit: int = 6000) -> list:
    out = []
    skip = {"node_modules", ".git", "dist", "build", ".angular", ".next", "out", "coverage", "e2e"}
    for dp, dns, fns in os.walk(root):
        dns[:] = sorted(d for d in dns if d not in skip and not d.startswith("."))
        for fn in sorted(fns):
            if re.fullmatch(rx, fn) and not TEST_FILE_RX.search(fn):
                out.append(os.path.join(dp, fn))
                if len(out) >= limit:
                    return out
    return out


def _mask(text: str) -> str:
    """PURE. String contents and comments blanked (same length) so braces can be matched."""
    out = list(text)
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            j = text.find("\n", i)
            j = n if j < 0 else j
            out[i:j] = " " * (j - i)
            i = j
        elif c == "/" and i + 1 < n and text[i + 1] == "*":
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out[i:j] = [ch if ch == "\n" else " " for ch in text[i:j]]
            i = j
        elif c in "'\"`":
            j = i + 1
            while j < n and text[j] != c and not (c != "`" and text[j] == "\n"):
                j += 2 if text[j] == "\\" else 1
            j = min(j + 1, n)
            out[i + 1:j - 1] = " " * max(0, j - i - 2)
            i = j
        else:
            i += 1
    return "".join(out)


def _top_level(masked: str, s: int, e: int) -> str:
    """PURE. The object's own text (masked) with nested {...} [...] (...) blanked."""
    body = masked[s + 1:e - 1]
    out, depth = [], 0
    for c in body:
        if c in "}])":
            depth = max(0, depth - 1)
            out.append(" ")
            continue
        out.append(c if depth == 0 else (" " if c != "\n" else "\n"))
        if c in "{[(":
            depth += 1
    return "".join(out)


_PATH_KEY = re.compile(r"(?<![\w$])path\s*:\s*(['\"`])")


def _resolve_import(from_file: str, spec: str) -> str:
    if not spec.startswith("."):
        return ""
    base = os.path.normpath(os.path.join(os.path.dirname(from_file), spec))
    for cand in (base, base + ".ts", base + ".tsx", base + ".js", base + ".jsx", base + ".vue",
                 os.path.join(base, "index.ts"), os.path.join(base, "index.tsx"), os.path.join(base, "index.js")):
        if os.path.isfile(cand):
            return cand
    return ""


def _route_objects(path: str, text: str) -> list:
    """PURE (given the file). Route-like objects ({ path: '...', component / loadComponent /
    loadChildren / children }) with their parent links and guards."""
    masked = _mask(text)
    stack, spans = [], []
    for i, c in enumerate(masked):
        if c == "{":
            stack.append(i)
        elif c == "}" and stack:
            spans.append((stack.pop(), i + 1))
    found = []
    for s, e in sorted(spans):
        own = _top_level(masked, s, e)
        pm = _PATH_KEY.search(own)
        if not pm:
            continue
        q0 = s + 1 + pm.end()           # just after the opening quote, in the real text
        q = text[q0 - 1]
        q1 = text.find(q, q0)
        if q1 < 0:
            continue
        r = {"span": (s, e), "path": text[q0:q1].strip().strip("/"), "file": path}
        full = text[s:e]
        cm = re.search(r"(?<![\w$])component\s*:\s*([A-Z][\w$]*)", own)
        if cm:
            r["component"] = cm.group(1)
        if re.search(r"\bloadComponent\s*:", own):
            lc = re.search(r"loadComponent\s*:[\s\S]{0,160}?import\(\s*['\"]([^'\"]+)['\"]", full)
            r["component_file"] = _resolve_import(path, lc.group(1)) if lc else ""
        if re.search(r"\bloadChildren\s*:", own):
            lch = re.search(r"loadChildren\s*:[\s\S]{0,160}?import\(\s*['\"]([^'\"]+)['\"]", full)
            r["children_file"] = _resolve_import(path, lch.group(1)) if lch else ""
        if re.search(r"(?<![\w$])component\s*:\s*\(\s*\)\s*=>", own) and not r.get("component_file"):
            vc = re.search(r"component\s*:\s*\(\s*\)\s*=>\s*import\(\s*['\"]([^'\"]+)['\"]", full)
            r["component_file"] = _resolve_import(path, vc.group(1)) if vc else ""
        r["guarded"] = bool(re.search(r"\bcanActivate(Child)?\s*:|\bcanMatch\s*:|requiresAuth", own))
        r["redirect"] = bool(re.search(r"\bredirectTo\s*:", own))
        found.append(r)
    for r in found:     # parent = the smallest enclosing route object
        par = [q for q in found if q is not r and q["span"][0] < r["span"][0] and r["span"][1] <= q["span"][1]]
        r["parent"] = min(par, key=lambda q: q["span"][1] - q["span"][0]) if par else None
    return found


def _jsx_routes(path: str, text: str) -> list:
    out = []
    for m in re.finditer(r"<Route\b([^>]*?)/?>", text):
        a = m.group(1)
        pm = re.search(r"\bpath\s*=\s*\{?\s*['\"]([^'\"]*)['\"]", a)
        em = re.search(r"\b(?:element|component)\s*=\s*\{\s*<?\s*([A-Z][\w$]*)", a)
        if pm:
            out.append({"path": pm.group(1).strip("/"), "file": path, "component": em.group(1) if em else "",
                        "guarded": False, "redirect": False, "parent": None, "span": (m.start(), m.end())})
    return out


def _is_next(root: str) -> bool:
    if any(os.path.isfile(os.path.join(root, f"next.config.{x}")) for x in ("js", "mjs", "ts", "cjs")):
        return True
    return bool(re.search(r'"next"\s*:', _read(os.path.join(root, "package.json"), 200_000)))


def _next_routes(root: str) -> list:
    out: list = []
    if not _is_next(root):
        return out
    for base in ("src/app", "app", "src/pages", "pages"):
        d = os.path.join(root, base)
        if not os.path.isdir(d):
            continue
        is_app = base.endswith("app")
        for f in _src_files(d, r".+\.(tsx|jsx|js|ts|mdx)$"):
            rel = os.path.relpath(f, d)
            name = os.path.splitext(os.path.basename(rel))[0]
            if is_app and name != "page":
                continue
            if not is_app and (name.startswith("_") or rel.startswith("api" + os.sep)):
                continue
            parts = [p for p in os.path.dirname(rel).split(os.sep)
                     if p and not (p.startswith("(") and p.endswith(")")) and not p.startswith("@")]
            if not is_app and name != "index":
                parts.append(name)
            out.append({"path": "/".join(re.sub(r"^\[\.{0,3}(\w+)\]$", r":\1", p) for p in parts), "file": f})
    return out


def _class_index(files: list) -> dict:
    idx: dict = {}
    for f in files:
        if f.endswith((".ts", ".tsx", ".js", ".jsx")):
            for m in re.finditer(r"export\s+(?:default\s+)?(?:abstract\s+)?(?:class|function|const)\s+([A-Z][\w$]*)",
                                 _read(f, 200_000)):
                idx.setdefault(m.group(1), f)
    return idx


def _src_root(front_root: str) -> str:
    return os.path.join(front_root, "src") if os.path.isdir(os.path.join(front_root, "src")) else front_root


def route_table(front_root: str) -> list:
    """Every page route of the front with the file that renders it.
    -> [{"path": "admin/funnels/:id/analytics", "file": <component file>, "guarded": bool}]"""
    files = _src_files(_src_root(front_root))
    cls = _class_index(files)
    per_file: dict = {}
    texts: dict = {}
    for f in files:
        if not f.endswith((".ts", ".tsx", ".js", ".jsx")):
            continue
        t = _read(f)
        if "path" not in t:
            continue
        objs = []
        if re.search(r"\bRoutes\b|RouterModule|provideRouter|createRouter|createBrowserRouter|routes\s*[:=]", t):
            objs = _route_objects(f, t)
        if "<Route" in t:
            objs += _jsx_routes(f, t)
        if objs:
            per_file[f] = objs
            texts[f] = t

    def chain(r: dict) -> str:
        segs, q = [], r
        while q is not None:
            if q.get("path"):
                segs.append(q["path"])
            q = q.get("parent")
        return "/".join(reversed(segs))

    roots = [f for f in per_file
             if re.search(r"forRoot\(|provideRouter\(|createBrowserRouter\(|createRouter\(|<BrowserRouter|<Routes", texts[f])
             or re.search(r"(^|/)(app[.-]routes?|app-routing\.module|router)\.(ts|js|tsx)$", f)]
    def chain_guarded(r: dict) -> bool:
        q = r
        while q is not None:
            if q.get("guarded"):
                return True
            q = q.get("parent")
        return False

    queue = [(f, "", False) for f in roots] or [(f, "", False) for f in per_file]
    prefix: dict = {}
    pguard: dict = {}
    while queue:
        f, pre, gd = queue.pop(0)
        if f in prefix:
            continue
        prefix[f], pguard[f] = pre, gd
        for r in per_file.get(f, []):
            tgt = r.get("children_file")
            if not tgt:
                continue
            d = os.path.dirname(tgt)
            cands = [tgt] + [os.path.join(d, x) for x in sorted(os.listdir(d)) if re.search(r"(routing|routes)\.(module\.)?ts$", x)]
            for c in cands:
                if c in per_file and c not in prefix:
                    queue.append((c, "/".join(x for x in (pre, chain(r)) if x), gd or chain_guarded(r)))
    out, dup = [], set()
    for f, objs in per_file.items():
        pre = prefix.get(f, "")
        for r in objs:
            if r.get("redirect") or "children_file" in r:
                continue
            comp_file = r.get("component_file") or cls.get(r.get("component") or "", "")
            if not comp_file:
                continue        # a grouping object: its children carry the pages
            p = "/".join(x for x in (pre, chain(r)) if x)
            guarded = pguard.get(f, False) or chain_guarded(r)
            if (p, comp_file) in dup or "*" in p:
                continue
            dup.add((p, comp_file))
            out.append({"path": p, "file": comp_file, "guarded": bool(guarded), "routing_file": f, "reached": f in prefix})
    for r in _next_routes(front_root):
        if (r["path"], r["file"]) not in dup:
            out.append({"path": r["path"], "file": r["file"], "guarded": False, "routing_file": r["file"], "reached": True})
    return out


# ── PURE (given the checkout): changed files -> affected routes ──────────────
def _component_ts(path: str) -> str:
    """x.component.html|scss|css|ts -> x.component.ts (Angular); x.module.css -> its tsx; else itself."""
    m = re.match(r"(.+\.component)\.(html|s?css|sass|less|ts)$", path)
    if m:
        return m.group(1) + ".ts"
    m = re.match(r"(.+)\.module\.(s?css|less)$", path)
    if m:
        for ext in (".tsx", ".jsx", ".ts", ".js"):
            if os.path.isfile(m.group(1) + ext):
                return m.group(1) + ext
    return path


def _selector(ts_file: str) -> str:
    m = re.search(r"selector\s*:\s*['\"]([\w-]+)['\"]", _read(ts_file, 100_000))
    return m.group(1) if m else ""


def _users_of(comp_file: str, files: list) -> list:
    """Component files that render comp_file (its selector in their template) or import it."""
    sel = _selector(comp_file) if comp_file.endswith(".ts") else ""
    stem = os.path.splitext(os.path.basename(comp_file))[0]
    out = []
    for f in files:
        if os.path.abspath(f) == os.path.abspath(comp_file):
            continue
        t = _read(f, 300_000)
        if sel and re.search(r"<%s[\s>/]" % re.escape(sel), t):
            out.append(_component_ts(f))
        elif re.search(r"from\s+['\"][^'\"]*/%s['\"]" % re.escape(stem), t) and \
                re.search(r"\.(component\.ts|tsx|jsx|vue)$", f):
            out.append(_component_ts(f))
    return list(dict.fromkeys(out))


def _i18n_keys(patch: str) -> list:
    keys = []
    for ln in (patch or "").splitlines():
        m = re.match(r'^\+\s*"([\w.\-]{3,80})"\s*:\s*"', ln)
        if m:
            keys.append(m.group(1))
    return keys[:30]


def _pattern_rx(path: str) -> re.Pattern:
    parts = []
    for seg in path.strip("/").split("/"):
        parts.append(r"[^/]+" if re.fullmatch(r":\w+\??|\[\.{0,3}\w+\]", seg) else re.escape(seg))
    return re.compile("^/" + "/".join(parts) + "/?$")


def param_values(rows: Any, seed: Optional[dict] = None) -> dict:
    """PURE. Record ids the journey created / read ({var name: value}) + the seed's ids — used to
    open :id routes (e.g. the funnel the owner journey just built) instead of skipping them."""
    out: dict = {}
    for r in rows if isinstance(rows, list) else []:
        for k, v in ((r or {}).get("vars") or {}).items() if isinstance(r, dict) else []:
            if isinstance(v, (int, str)) and not isinstance(v, bool) and re.fullmatch(r"[\w-]{1,64}", str(v)):
                out.setdefault(str(k), str(v))
    sd = seed or {}
    for i, pid in enumerate(sd.get("product_ids") or []):
        out.setdefault("product" if i == 0 else f"product{i}", str(pid))
    for k in ("tenant_id", "user_id"):
        if sd.get(k):
            out.setdefault(k.replace("_id", ""), str(sd[k]))
    return out


def _fill(path: str, values: dict) -> Optional[str]:
    """PURE. 'admin/funnels/:id/leads' + {"fid": 7} -> '/admin/funnels/7/leads' (None if a param stays open)."""
    segs = path.strip("/").split("/")
    low = {k.lower(): v for k, v in (values or {}).items()}
    out = []
    for i, seg in enumerate(segs):
        m = re.fullmatch(r":(\w+)\??|\[\.{0,3}(\w+)\]", seg)
        if not m:
            out.append(seg)
            continue
        name = (m.group(1) or m.group(2)).lower()
        prev = re.sub(r"(ies|s)$", lambda x: "y" if x.group(1) == "ies" else "", segs[i - 1].lower()) if i else ""
        prev = prev.replace("-", "")
        cands = [name, name.removesuffix("id"), f"{prev}{name}", f"{prev}_{name}", f"{prev}id", (prev[:1] + "id") if prev else ""]
        val = next((low[c] for c in cands if c and c in low), None)
        if val is None and prev:
            val = next((v for k, v in low.items() if prev in k and re.fullmatch(r"\d+|[0-9a-f-]{8,}", v)), None)
        if val is None:
            return None
        out.append(val)
    return "/" + "/".join(out)


def affected_routes(front_root: str, changed: list, *, table: Optional[list] = None, visited: Optional[list] = None,
                    max_routes: int = MAX_ROUTES, values: Optional[dict] = None) -> dict:
    """changed = [{"path": repo-relative, "patch"}] of the front repo ->
    {"routes": [{"path", "auth", "why": [files], "via": direct|renders|i18n|global, "pattern"}],
     "skipped": [{"path", "why"}], "siblings": [...], "table_size": n}."""
    table = route_table(front_root) if table is None else table
    by_file: dict = {}
    for r in table:
        if r.get("file"):
            by_file.setdefault(os.path.abspath(r["file"]), []).append(r)
    files: Optional[list] = None
    picked: list = []
    skipped: list = []
    visited = _walk.shot_addresses([v for v in (visited or []) if isinstance(v, str) and v.startswith("/")])  # r10

    def concrete(path: str) -> Optional[str]:
        if ":" not in path and "[" not in path:
            return "/" + path.strip("/")
        rx = _pattern_rx(path)
        return next((v for v in visited if rx.match(v.split("?")[0])), None) or _fill(path, values or {})

    def add(r: dict, why: str, via: str, focus: str = "") -> None:
        cp = concrete(r["path"])
        if cp is None:
            if not any(s["path"] == "/" + r["path"] for s in skipped):
                skipped.append({"path": "/" + r["path"], "why": "needs a record id the local copy did not visit"})
            return
        for p in picked:
            if p["path"] == cp:
                if why not in p["why"]:
                    p["why"].append(why)
                if p.get("focus") and p["focus"] != focus:
                    p["focus"] = ""          # several changed parts of one page: look at the whole page
                return
        picked.append({"path": cp, "auth": bool(r.get("guarded")) or "preview=1" in cp, "why": [why], "via": via, "pattern": "/" + r["path"],
                       **({"focus": focus} if focus else {})})

    def all_files() -> list:
        nonlocal files
        if files is None:
            files = _src_files(_src_root(front_root), r".+\.(ts|tsx|jsx|js|vue|html)$")
        return files

    global_files, i18n = [], []
    for ch in changed or []:
        rel = ch["path"]
        if GLOBAL_FILE_RX.search(rel):
            (i18n if _I18N_RX.search(rel) else global_files).append(ch)
            continue
        comp = os.path.abspath(_component_ts(os.path.join(front_root, rel)))
        hits = by_file.get(comp) or []
        for r in hits:
            add(r, rel, "direct")
        if hits:
            continue
        focus = _selector(comp) if comp.endswith(".ts") else ""
        frontier, depth, found, seen = [comp], 0, False, {comp}
        while frontier and depth < 3 and not found:
            nxt = []
            for c in frontier:
                for u in _users_of(c, all_files()):
                    ua = os.path.abspath(u)
                    if ua in seen:
                        continue
                    seen.add(ua)
                    if by_file.get(ua):
                        for r in by_file[ua]:
                            add(r, rel, "renders", focus if depth == 0 else "")
                        found = True
                    else:
                        nxt.append(ua)
            frontier, depth = nxt[:40], depth + 1
        if not found:
            global_files.append(ch)
    if i18n:
        keys = [k for ch in i18n for k in _i18n_keys(ch.get("patch") or "")]
        for k in keys[:20]:
            for f in all_files():
                if f.endswith((".html", ".ts", ".tsx", ".jsx", ".vue")) and k in _read(f, 300_000):
                    for r in by_file.get(os.path.abspath(_component_ts(f)), []):
                        add(r, f"i18n key {k}", "i18n")
        if not keys:
            global_files += i18n
    if global_files and len(picked) < 2:      # a global change: the journey's pages, then the root
        for v in visited[:4]:
            if not any(p["path"] == v for p in picked):
                picked.append({"path": v, "auth": False, "why": [global_files[0]["path"]], "via": "global", "pattern": v})
        if not picked:
            root = next((r for r in table if r["path"] == ""), None)
            picked.append({"path": "/", "auth": bool(root and root.get("guarded")), "why": [global_files[0]["path"]],
                           "via": "global", "pattern": "/"})
    rank = {"direct": 0, "renders": 1, "i18n": 2, "global": 3}
    picked.sort(key=lambda p: rank.get(p["via"], 4))
    for p in picked[max_routes:]:
        skipped.append({"path": p["path"], "why": f"over the {max_routes}-page limit"})
    picked = picked[:max_routes]
    return {"routes": picked, "skipped": skipped[:12], "siblings": siblings(table, picked), "table_size": len(table)}


def siblings(table: list, picked: list, n: int = MAX_SIBLINGS) -> list:
    """PURE. 1-2 unchanged pages next to the first changed page (same parent path first, no
    params, same login state) — what "consistent with the rest of the app" is checked against."""
    if not picked:
        return []
    first = picked[0]
    pat = str(first.get("pattern") or first["path"]).strip("/")
    parent = pat.rsplit("/", 1)[0] if "/" in pat else ""
    taken = {p["path"].strip("/") for p in picked} | {str(p.get("pattern") or "").strip("/") for p in picked}
    cands = []
    for r in table:
        p = r["path"].strip("/")
        if ":" in p or "[" in p or p in taken or not r.get("file") or not p:
            continue
        if bool(r.get("guarded")) != bool(first.get("auth")):
            continue
        score = 0 if parent and p.startswith(parent + "/") else (1 if parent and p.split("/")[0] == parent.split("/")[0] else 2)
        cands.append((score, len(p), p, r))
    cands.sort(key=lambda x: (x[0], x[1], x[2]))
    out: list = []
    for _s, _l, p, r in cands:
        if not any(o["path"] == "/" + p for o in out):
            out.append({"path": "/" + p, "auth": bool(r.get("guarded")), "sibling": True})
        if len(out) >= n:
            break
    return out


def visited_paths(rows: Any, front_url: str) -> list:
    """PURE. Front paths the journey walk visited (to open :id routes with a real record)."""
    txt = json.dumps(rows or [], ensure_ascii=False, default=str)
    host = re.escape(front_url.rstrip("/")) if front_url else r"https?://[^/\s\"]+"
    out: list = []
    for m in re.finditer(host + r"(/[^\s\"'<>)]*)", txt):
        p = m.group(1).split("#")[0]
        if p not in out and not re.search(r"\.(js|css|png|svg|ico|json|woff2?)$", p):
            out.append(p)
    for m in re.finditer(r'"(?:start|page)":\s*"(/[^"]+)"', txt):
        if m.group(1) not in out and "{" not in m.group(1):
            out.append(m.group(1))
    return out[:30]


# ── stack: the base front next to the head front ─────────────────────────────
def base_port_for(front_port: int) -> int:
    """PURE. Inside the browser service's builder range (47000-47999), 500 away from the head."""
    return 47000 + ((int(front_port) - 47000 + 500) % 1000)


def plan_base_front(plan: dict, vctx: Optional[dict], built: dict) -> None:
    """plan["front"]["base"] = {dir, port, api patches -> the base origin} so stack_journey.py
    serves the BASE branch front too. No-op without a base checkout. Never raises."""
    try:
        fe = plan.get("front")
        if not vctx or not fe or not vctx.get("base_dir"):
            return
        port = base_port_for(int(fe["port"]))
        m = re.match(r"(https?://[^:/]+)", str(built.get("front_url") or ""))
        base_url = f"{m.group(1) if m else 'http://127.0.0.1'}:{port}"
        head = str(built.get("front_url") or "")

        def _base_value(v: str) -> str:       # a /__sq/<service> suffix (sq-journey-reach-actors) is kept
            return base_url + v[len(head):] if head and str(v).startswith(head) else base_url
        fe["base"] = {"dir": vctx["base_dir"], "port": port,
                      "patches": [{**pt, "value": _base_value(pt.get("value") or "")} for pt in fe.get("patches") or []],
                      "reuse_node_modules": fe.get("dir")}
        if vctx.get("base_prebuilt_dist"):
            fe["base"]["prebuilt_dist"] = vctx["base_prebuilt_dist"]
        vctx["base_url"] = base_url
    except Exception as e:  # noqa: BLE001
        log.warning("visual.plan_base_failed", error=type(e).__name__)


# ── capture (inside the journey run, stack up) ───────────────────────────────
def _slug(p: str) -> str:
    return (re.sub(r"[^A-Za-z0-9]+", "_", p).strip("_") or "home")[:40]


async def _guest_retry(runner, req: dict, res: dict) -> dict:
    """A guarded page that sent the LOGGED-IN browser away (a login / signup page redirects a
    signed-in user home) is shot once more logged out — it is a guest page. Its shots replace
    the redirected ones (marked guest=True). Pages that redirect both ways stay "not checked"."""
    redir = {s.get("path") for s in res.get("shots") or [] if s.get("redirected") and s.get("auth", True)}
    pages = [{**p, "auth": False} for p in req.get("pages") or [] if p.get("path") in redir and p.get("auth", True)]
    if not pages:
        return res
    try:
        r2 = await asyncio.to_thread(runner.browser, {**req, "pages": pages}) or {}
    except Exception as e:  # noqa: BLE001 — the redirected shots stay (not checked)
        log.warning("visual.guest_retry_failed", error=type(e).__name__)
        return res
    again = [s for s in r2.get("shots") or [] if s.get("path") in redir and not s.get("redirected")]
    fixed = {s.get("path") for s in again}
    if not fixed:
        return res
    log.info("visual.guest_pages", pages=len(fixed))
    keep = [s for s in res.get("shots") or [] if s.get("path") not in fixed]
    return {**res, "shots": keep + [{**s, "guest": True} for s in again]}


async def capture(runner, vctx: Optional[dict], *, front_url: str, ready: dict, storage: list,
                  rows: Any = None, seed: Optional[dict] = None) -> Optional[dict]:
    """Screenshots of the routes (head + base) at desktop + mobile through runner.browser
    (op=shots). -> the visual record (status "captured" | "not_run"); PNGs under
    vctx["shots_dir"] (+ inline when vctx["inline_b64"]: a remote runner). Never raises."""
    if not vctx:
        return None
    vrec: dict = {"status": NOT_RUN, "reason": "", "routes": [], "skipped": [], "siblings": [], "shots": [],
                  "changed": vctx.get("changed_files") or [], "base_ref": vctx.get("base_ref") or ""}
    try:
        if vctx.get("reason"):
            vrec["reason"] = vctx["reason"]
            return vrec
        visited = visited_paths(rows, front_url)
        svc = [x for x in vctx.get("service_pages") or [] if x.get("url") and x.get("pages")]
        if vctx.get("front_root") and vctx.get("changed"):
            aff = await asyncio.to_thread(affected_routes, vctx["front_root"], vctx.get("changed") or [], visited=visited,
                                          values=param_values(rows, seed))
        else:
            aff = {"routes": [], "skipped": [], "siblings": [], "table_size": 0}
        # sq-journey-reach-actors: the changed pages ANOTHER service renders itself — shot on that
        # service's own URL (after only: the base branch of a service is not built)
        svc_routes = [{"path": f"{x['service']}:{p}", "auth": False, "why": [f"{x['service']}:{p}"], "via": "service"}
                      for x in svc for p in x["pages"]]
        vrec.update(routes=aff["routes"] + svc_routes, skipped=aff["skipped"], siblings=aff["siblings"])
        if not aff["routes"] and not svc_routes:
            vrec["reason"] = ("no page of the app could be opened for the changed files (route table: %d routes%s)" % (
                aff["table_size"], "; " + aff["skipped"][0]["path"] + " " + aff["skipped"][0]["why"] if aff["skipped"] else ""))
            return vrec
        base_url = vctx.get("base_url") if ready.get("front_base_port") else ""
        if not base_url:
            vrec["base_error"] = str(ready.get("front_base_error") or vctx.get("base_error") or
                                     "the base branch front was not served")[:300]
        os.makedirs(vctx["shots_dir"], exist_ok=True)
        pages = [{"path": r["path"], "auth": r["auth"], **({"focus": r["focus"]} if r.get("focus") else {})}
                 for r in aff["routes"]]
        sib = [{"path": s["path"], "auth": s["auth"], "only": ["desktop"]} for s in aff["siblings"]]
        page_paths = {p["path"] for p in pages}
        sides = ([("after", front_url, pages + sib, "")] + ([("before", base_url, pages, "")] if base_url else [])) \
            if pages else []
        sides += [("after", x["url"], [{"path": p, "auth": False} for p in x["pages"]], x["service"]) for x in svc]
        n = 0
        for side, url, pgs, label in sides:
            req = {"op": "shots", "front_url": url, "pages": pgs, "viewports": VIEWPORTS, "max_height": 1600,
                   "storage": storage if not label else []}
            try:
                res = await asyncio.to_thread(runner.browser, req) or {}
                res = await _walk.preview_retry(runner, req, await _guest_retry(runner, req, res))   # r12
            except Exception as e:  # noqa: BLE001
                log.warning("visual.capture_side_failed", side=side, error=type(e).__name__)
                res = {"error": f"{type(e).__name__}: {str(e)[:160]}"}
            if res.get("error") and not res.get("shots"):
                vrec.setdefault("errors", []).append(f"{side}: {res['error']}"[:200])
            for s in res.get("shots") or []:
                n += 1
                if label:
                    s = {**s, "path": f"{label}:{s.get('path')}"}
                item = {k: v for k, v in s.items() if k != "png_b64"}
                item["side"] = side
                item["sibling"] = side == "after" and s.get("path") not in page_paths
                if s.get("png_b64"):
                    fp = os.path.join(vctx["shots_dir"], f"{n:02d}-{side}-{s.get('viewport')}-{_slug(str(s.get('path')))}.png")
                    with open(fp, "wb") as f:
                        f.write(base64.b64decode(s["png_b64"]))
                    item["file"] = fp
                    if vctx.get("inline_b64"):
                        item["png_b64"] = s["png_b64"]
                vrec["shots"].append(item)
        if not any(s.get("file") for s in vrec["shots"]):
            vrec["reason"] = "the browser could not take the screenshots (%s)" % (
                "; ".join(vrec.get("errors") or [])[:200] or "no image came back")
            return vrec
        vrec["status"] = CAPTURED
        return vrec
    except Exception as e:  # noqa: BLE001
        log.warning("visual.capture_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        vrec.update(status=NOT_RUN, reason=f"the visual check itself failed ({type(e).__name__})")
        return vrec


# ── review (agent side, after the run) ───────────────────────────────────────
RUBRIC = """You review screenshots of a web app page that a code change touched. You get the page
AFTER the change and (when available) BEFORE it (the PR's base branch), each at desktop 1280 px and
mobile 390 px, plus 0-2 unchanged sibling pages of the same app (AFTER, desktop) for reference,
plus layout facts measured in the browser (px).

Check the AFTER images with this fixed rubric:
  overflow      content wider than the screen, cut-off / clipped text or buttons, elements outside their card
  contrast      text you cannot read against its background (faded, low contrast, text on a busy image)
  cta           the main call-to-action hidden, covered, overlapping other elements, or off-screen
  broken_image  broken / missing images, empty image boxes
  rtl           Arabic / RTL mistakes: wrong direction, broken mirroring, arrows/icons on the wrong side,
                garbled mixed-direction text
  untranslated  visible English / placeholder text / raw i18n keys (e.g. FUNNEL.TITLE) on an Arabic page,
                or the reverse
  inconsistent  the page looks visibly different from the sibling pages (fonts, spacing, colours, card
                style, header) in a way a user would notice
  not_done      the request asked for a visible change on THIS page and the AFTER image clearly lacks it

Severity:
  high    a user is blocked or the page is clearly broken (unreadable main text, CTA unusable, layout
          broken at a viewport, page blank, the requested change visibly missing)
  medium  a clearly visible defect that does not block the user
  low     a cosmetic nit
side = "after" when the defect is NEW (absent, or clearly better, in BEFORE); side = "both" when BEFORE
already has the same defect. Without BEFORE images use side = "after".
Report only what you can SEE. A login page / redirect shown instead of the page is NOT a defect of the
change (say so in summary). Do not invent problems: an empty findings list is a good answer.

Answer ONLY with JSON:
{"findings": [{"severity": "high|medium|low", "category": "overflow|contrast|cta|broken_image|rtl|untranslated|inconsistent|not_done",
  "viewport": "desktop|mobile|both", "side": "after|both", "what": "<one concrete sentence>", "where": "<part of the page>"}],
 "does_what_asked": "yes|no|unclear|not_visible_here", "summary": "<one sentence>"}"""


def _facts_brief(f: Optional[dict]) -> dict:
    f = f or {}
    return {k: f.get(k) for k in ("dir", "lang", "h_overflow_px", "offscreen", "focus", "focus_found", "focus_overflow",
                                  "broken_images", "covered_ctas", "latin_strings", "text_len") if f.get(k) not in (None, [], "")}


def measured_findings(after: dict, before: dict) -> list:
    """PURE. Regressions the browser MEASURED (no model), per viewport {name: shot}. Only what is
    new against BEFORE counts; without BEFORE nothing is claimed."""
    out = []
    for vp, a in (after or {}).items():
        b = (before or {}).get(vp)
        if not b:
            continue
        fb0 = b.get("facts") or {}
        if a.get("redirected") and not b.get("redirected") and int(fb0.get("text_len") or 0) > 200:
            out.append({"severity": "high", "category": "cta", "viewport": vp, "side": "after", "source": "measured",
                        "what": f"the page does not open any more — it sends the user to {a['redirected']} "
                                "(before this change it opened, same login)", "where": "page"})
            continue
        if a.get("redirected") or b.get("redirected"):
            continue
        fa, fb = a.get("facts") or {}, b.get("facts") or {}
        if int(fa.get("h_overflow_px") or 0) > 16 and int(fb.get("h_overflow_px") or 0) <= 16:
            out.append({"severity": "high", "category": "overflow", "viewport": vp, "side": "after", "source": "measured",
                        "what": f"the page is {fa['h_overflow_px']} px wider than the {vp} screen (it was not before)",
                        "where": ", ".join(str(o.get("el", "")) for o in (fa.get("offscreen") or [])[:3]) or "page"})
        if fa.get("focus_overflow") and not fb.get("focus_overflow") and fb.get("focus_found"):
            out.append({"severity": "high", "category": "overflow", "viewport": vp, "side": "after", "source": "measured",
                        "what": f"{len(fa['focus_overflow'])} element(s) stick out of the changed part <{fa.get('focus')}> "
                                f"(they did not before)",
                        "where": ", ".join(str(o.get("el", "")) for o in fa["focus_overflow"][:3])})
        new_broken = [s for s in fa.get("broken_images") or [] if s not in (fb.get("broken_images") or [])]
        if new_broken:
            out.append({"severity": "high", "category": "broken_image", "viewport": vp, "side": "after", "source": "measured",
                        "what": f"{len(new_broken)} image(s) do not load (they did before)", "where": ", ".join(new_broken[:2])})
        if int(fa.get("text_len") or 0) < 20 and int(fb.get("text_len") or 0) > 200:
            out.append({"severity": "high", "category": "cta", "viewport": vp, "side": "after", "source": "measured",
                        "what": "the page renders (almost) empty; before it showed content", "where": "page"})
    return out


def apply_policy(findings: list, *, has_before: bool, after: dict) -> list:
    """PURE. The deterministic guard against false blockers:
      - a defect the BASE branch already has (side=both) is never a blocker -> medium note;
      - without BEFORE images a model 'high' stays a blocker only when the browser measured the
        same kind of defect at that viewport -> else medium note."""
    out = []
    for f in findings or []:
        if not isinstance(f, dict):
            continue
        sev = str(f.get("severity") or "low").lower()
        sev = sev if sev in ("high", "medium", "low") else "low"
        g = {**f, "severity": sev, "category": str(f.get("category") or "other").lower()[:20],
             "viewport": str(f.get("viewport") or "both").lower()[:10], "side": str(f.get("side") or "after").lower()}
        if sev == "high" and g["side"] == "both":
            g.update(severity="medium", note="already on the base branch — not caused by this change")
        elif sev == "high" and not has_before and g.get("source") != "measured":
            vps = ["desktop", "mobile"] if g["viewport"] not in ("desktop", "mobile") else [g["viewport"]]
            fx = [((after or {}).get(v) or {}).get("facts") or {} for v in vps]
            proof = {"overflow": any(int(x.get("h_overflow_px") or 0) > 16 or x.get("offscreen") or x.get("focus_overflow")
                                     for x in fx),
                     "broken_image": any(x.get("broken_images") for x in fx),
                     "cta": any(x.get("covered_ctas") for x in fx),
                     "untranslated": any(x.get("latin_strings") for x in fx)}.get(g["category"], False)
            if not proof:
                g.update(severity="medium", note="no before image to compare and not confirmed by measurement")
        out.append(g)
    return out
# sq-e2e r6 (acmeapp#135 rerun f11): the one vision answer was not valid JSON (prose around it / a code fence /
# cut off at max_tokens) → "no page could be reviewed" with nothing said about why. Now: a tolerant parse (fences,
# first balanced object, a cut-off answer closed), then ONE retry that asks for strict JSON only, then not_run
# with the reason spelled out — never a silent drop.
STRICT_JSON = ("\n\nIMPORTANT: your previous answer could not be read as JSON. Answer again with ONE JSON object and "
               "nothing else — no prose before or after it, no code fence, at most 6 findings, each \"what\" under 25 "
               "words.")


def json_retry_on(tenant_id: str = "") -> bool:
    try:
        return True
    except Exception:  # noqa: BLE001 — flag store down -> default on
        log.debug("visual.ignored", at="visual.py:json_retry_on", error=sys.exc_info()[0].__name__)
        return True


def _balanced(s: str, i: int) -> str:
    """The JSON object starting at s[i] ('{'), or the unclosed tail when the answer was cut off."""
    depth, in_str, esc = 0, False, False
    for k in range(i, len(s)):
        c = s[k]
        if in_str:
            esc = (c == "\\") and not esc
            if c == '"' and not esc:
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c in "{[":
            depth += 1
        elif c in "}]":
            depth -= 1
            if depth == 0:
                return s[i:k + 1]
    return s[i:]


def _close_cut(s: str) -> str:
    """PURE. Close a JSON object cut off mid-way (max_tokens): an open string is closed, a dangling key / comma is
    dropped, the open brackets are closed in order. '' when nothing sensible remains."""
    stack, in_str, esc = [], False, False
    for c in s:
        if in_str:
            esc = (c == "\\") and not esc
            if c == '"' and not esc:
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c in "{[":
            stack.append("}" if c == "{" else "]")
        elif c in "}]" and stack:
            stack.pop()
    out = s + ('"' if in_str else "")
    for _ in range(4):
        t = re.sub(r'(,\s*"[^"]*"\s*:?\s*|,\s*|:\s*)$', "", out.rstrip())
        if t == out.rstrip():
            break
        out = t
    if re.search(r'[{,]\s*"[^"]*"\s*$', out) and stack and stack[-1] == "}":     # a key with no value
        out = re.sub(r'[,]?\s*"[^"]*"\s*$', "", out)
    return out + "".join(reversed(stack)) if out.strip() else ""


def _parse_json(text: str) -> dict:
    s = re.sub(r"```(?:json)?", "", str(text or "")).strip()
    i = s.find("{")
    if i < 0:
        return {}
    cands = [s[i:s.rfind("}") + 1] if s.rfind("}") > i else "", _balanced(s, i)]
    cands.append(_close_cut(cands[-1]))
    for c in cands:
        if not c:
            continue
        try:
            d = json.loads(c)
        except ValueError:
            log.debug("visual.ignored", at="visual.py:_parse_json.candidate", error="ValueError")
            continue
        if isinstance(d, dict):
            return d
    log.debug("visual.ignored", at="visual.py:_parse_json", error="ValueError")
    return {}


def cost_usd(model: str, tin: int, tout: int) -> float:
    try:
        from cost.pricing import cost_dollars  # noqa: PLC0415
        m = re.sub(r"^(global|us|eu|apac)\.", "", model.split("/", 1)[-1])
        return float(cost_dollars(m, int(tin), int(tout)))
    except Exception:  # noqa: BLE001
        log.debug("visual.ignored", at="visual.py:cost_usd", error=sys.exc_info()[0].__name__)
        return (tin * _FALLBACK_RATES[0] + tout * _FALLBACK_RATES[1]) / 1_000_000


def bedrock_vision(model: str, prompt: str, images: list) -> tuple:
    """ONE call through litellm (Squad's Bedrock credentials; metered like every other call).
    images = [(label, png bytes)] -> (text, input_tokens, output_tokens)."""
    import litellm  # noqa: PLC0415
    content: list = []
    for label, png in images:
        content.append({"type": "text", "text": label})
        content.append({"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png).decode()}})
    content.append({"type": "text", "text": prompt})
    kw = {"model": model, "messages": [{"role": "user", "content": content}], "max_tokens": 3000}
    try:        # Sonnet 5.5 accepts only temperature=1 (litellm UnsupportedParamsError on 0)
        from claude_runner import _safe_temperature  # noqa: PLC0415
        kw["temperature"] = _safe_temperature(model, 0.0)
    except Exception:  # noqa: BLE001
        log.debug("visual.ignored", at="visual.py:temperature", error=sys.exc_info()[0].__name__)
        kw["temperature"] = 1.0 if re.search(r"(sonnet|haiku|opus)-5", model) else 0.0
    charge = None
    try:
        from cost.explicit_charge import charge_completion, mark_skip_hook_charge  # noqa: PLC0415
        mark_skip_hook_charge(kw)
        charge = charge_completion
    except Exception:  # noqa: BLE001
        log.debug("visual.ignored", at="visual.py:bedrock_vision", error=sys.exc_info()[0].__name__)
    t0 = time.time()
    resp = litellm.completion(**kw)
    if charge is not None:
        try:
            charge(kwargs=kw, resp=resp, latency_ms=int((time.time() - t0) * 1000))
        except Exception:  # noqa: BLE001
            log.debug("visual.ignored", at="visual.py:charge", error=sys.exc_info()[0].__name__)
    u = getattr(resp, "usage", None)
    return (resp.choices[0].message.content or "", int(getattr(u, "prompt_tokens", 0) or 0),
            int(getattr(u, "completion_tokens", 0) or 0))


def _png(s: Optional[dict]) -> bytes:
    if not s:
        return b""
    if s.get("file") and os.path.isfile(s["file"]):
        with open(s["file"], "rb") as f:
            return f.read()
    return base64.b64decode(s["png_b64"]) if s.get("png_b64") else b""


def _login_page(url: str) -> bool:     # sq-e2e r9: only a login / auth address is "the local login was not accepted"
    return bool(re.search(r"(?i)(?:^|/)(?:log-?in|sign-?in|auth\w*|account|otp|sso|oauth\w*)(?:/|\?|$)",
                          re.sub(r"^[a-z]+://[^/]+", "", str(url or ""))))


def _canonical(path: str, landed: Any) -> str:   # sq-e2e r9: the page's own shorter address (walk.canonical_redirect)
    return _walk.canonical_redirect(str(path or ""), str(landed or ""))


def review(vrec: dict, *, request_text: str, goals: list, model: str = DEFAULT_MODEL,
           call: Optional[Callable] = None, retry_json: bool = True) -> dict:
    """ONE vision call per route pair (<= MAX_ROUTES) + measured regressions + the policy.
    Fills vrec pages / findings / calls / cost_usd; status passed | failed | not_run. Never raises."""
    call = call or bedrock_vision
    shots = vrec.get("shots") or []
    sib = [s for s in shots if s.get("sibling") and s.get("viewport") == "desktop" and _png(s)]
    pages, allf = [], []
    tin = tout = calls = 0
    for r in (vrec.get("routes") or [])[:MAX_ROUTES]:
        mine = [s for s in shots if s.get("path") == r["path"] and not s.get("sibling")]
        after = {s["viewport"]: s for s in mine if s.get("side") == "after" and _png(s)}
        before = {s["viewport"]: s for s in mine if s.get("side") == "before" and _png(s)}
        page = {"path": r["path"], "why": r.get("why") or [], "verdict": "", "summary": "", "findings": []}
        if not after:
            page["summary"] = "no screenshot (" + "; ".join(str(s.get("error") or "") for s in mine if s.get("error"))[:160] + ")"
            pages.append(page)
            continue
        redirected = [vp for vp, s in after.items() if s.get("redirected")]
        # sq-e2e r9 (#135 f19): /f/<slug>/0 → /f/<slug> is reviewed where it landed
        canon = _canonical(r["path"], after[redirected[0]].get("redirected")) if redirected else ""
        if canon:
            redirected = []
        if redirected and len(redirected) == len(after) and (not before or all(s.get("redirected") for s in before.values())):
            # the local login was not accepted on this page (before too): nothing to look at, no call spent
            to = str(after[redirected[0]].get("redirected") or "")
            page["summary"] = (f"not checked: the page redirected to {to}"
                               + (" (the local login was not accepted there)" if _login_page(to) else ""))
            pages.append(page)
            continue
        fx = [(s.get("facts") or {}) for s in list(after.values()) + list(before.values())]
        if fx and all(f.get("focus") and f.get("focus_found") is False for f in fx):
            page["summary"] = f"not checked: the changed part <{fx[0]['focus']}> is not shown on this page"
            pages.append(page)
            continue
        imgs = []
        for vp in ("desktop", "mobile"):
            px = "1280" if vp == "desktop" else "390"
            if vp in before:
                imgs.append((f"BEFORE (base branch) — {r['path']} — {vp} {px} px", _png(before[vp])))
            if vp in after:
                imgs.append((f"AFTER (this change) — {r['path']} — {vp} {px} px", _png(after[vp])))
        for s in sib[:MAX_SIBLINGS]:
            imgs.append((f"SIBLING page (unchanged, for consistency) — {s['path']} — desktop", _png(s)))
        facts = {"after": {vp: _facts_brief(s.get("facts")) for vp, s in after.items()},
                 "before": {vp: _facts_brief(s.get("facts")) for vp, s in before.items()}}
        prompt = (RUBRIC + "\n\nThe request (what the change was asked to do):\n" + (request_text or "")[:1500] +
                  ("\nGoals:\n- " + "\n- ".join(str(g)[:200] for g in goals[:8]) if goals else "") +
                  f"\n\nPage: {r['path']} (changed files: {', '.join(r.get('why') or [])[:300]})" +
                  (f"\nNote: the AFTER page redirected to {after[redirected[0]].get('redirected')}"
                   + (" (the local login was not accepted there)"
                      if _login_page(str(after[redirected[0]].get("redirected") or "")) else "")
                   if redirected else "") +
                  (f"\nNote: the page opened as {canon} — its own shorter address for this record" if canon else "") +
                  "\nMeasured layout facts:\n" + json.dumps(facts, ensure_ascii=False)[:3000])
        out: dict = {}
        try:
            text, i, o = call(model, prompt, imgs)
            tin, tout, calls = tin + int(i or 0), tout + int(o or 0), calls + 1
            out = _parse_json(text)
            if not out and retry_json:
                log.warning("visual.unreadable_answer", page=r["path"][:80], attempt=1, chars=len(text or ""))
                text, i, o = call(model, prompt + STRICT_JSON, imgs)
                tin, tout, calls = tin + int(i or 0), tout + int(o or 0), calls + 1
                out = _parse_json(text)
                if not out:
                    log.warning("visual.unreadable_answer", page=r["path"][:80], attempt=2, chars=len(text or ""))
                    page["summary"] = ("the vision review answered twice without valid JSON (asked again for strict "
                                       "JSON) — nobody has looked at this page")
            elif not out:
                page["summary"] = "the vision review gave no readable answer"
        except Exception as e:  # noqa: BLE001
            log.warning("visual.review_call_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
            page["summary"] = f"vision review failed ({type(e).__name__})"
        fs = [f for f in (out.get("findings") or []) if isinstance(f, dict)]
        for m in measured_findings(after, before):     # a measured regression the model also saw stays one finding
            same = next((f for f in fs if str(f.get("category")) == m["category"]
                         and str(f.get("viewport")) in (m["viewport"], "both")), None)
            if same is None:
                fs.append(m)
            else:                                        # the measurement decides the severity, the model's words stay
                same.update(severity="high", side="after", source="measured",
                            what=f"{same.get('what') or ''} [measured: {m['what']}]".strip())
        fs = apply_policy(fs, has_before=bool(before), after=after)
        if str(out.get("does_what_asked") or "").lower() == "no" and not redirected and \
                not any(f.get("category") == "not_done" for f in fs):
            fs.append({"severity": "medium", "category": "not_done", "viewport": "both", "side": "after",
                       "what": "the requested change is not visible on this page", "where": "page"})
        for f in fs:
            f["page"] = r["path"]
        page.update(findings=fs, summary=page["summary"] or str(out.get("summary") or "")[:300],
                    does_what_asked=str(out.get("does_what_asked") or "")[:20])
        if out or fs:
            page["verdict"] = "high" if any(f["severity"] == "high" for f in fs) else ("notes" if fs else "clean")
        pages.append(page)
        allf += fs
    vrec.update(pages=pages, findings=allf, calls=calls, tokens={"input": tin, "output": tout},
                cost_usd=round(cost_usd(model, tin, tout), 4), model=model,
                has_before=any(s.get("side") == "before" and _png(s) for s in shots))
    if not any(p.get("verdict") for p in pages):
        vrec.update(status=NOT_RUN, reason="no page could be reviewed (" +
                    "; ".join(p.get("summary") or "" for p in pages)[:200] + ")")
    else:
        vrec["status"] = FAILED if any(f["severity"] == "high" for f in allf) else PASSED
    return vrec


# ── PURE: PR section, card line, blocker ─────────────────────────────────────
_SEV = {"high": "🔴 HIGH", "medium": "🟡 medium", "low": "⚪ low"}


def _cell(s: Any) -> str:
    return re.sub(r"\s+", " ", str(s or "")).replace("|", "/").strip()


def _img(url: str, w: int) -> str:
    return f'<a href="{url}"><img src="{url}" width="{w}"></a>' if url else "—"


def _usd(x: Any) -> str:
    return "$" + f"{float(x or 0):.2f}"


def section(vrec: Optional[dict]) -> str:
    """PURE. The replaceable "Visual check" PR-body block ('' when there is no record)."""
    if not isinstance(vrec, dict) or not vrec.get("status"):
        return ""
    out = [SECTION_START, "### 👁️ Visual check — the changed pages, before → after (desktop 1280 px, mobile 390 px)", ""]
    if vrec["status"] in (NOT_RUN, CAPTURED):
        out.append(f"**Visual check not run:** {_cell(vrec.get('reason') or 'the review did not finish')}.")
        out += ["", "_Nobody has looked at the changed pages yet — open them yourself (desktop and phone) before merging._",
                SECTION_END]
        return "\n".join(out) + "\n"
    fs = vrec.get("findings") or []
    hi = [f for f in fs if f.get("severity") == "high"]
    rest = len(fs) - len(hi)
    if hi:
        out.append(f"**❌ {len(hi)} high finding{'s' if len(hi) > 1 else ''}** — the pull request stays a draft until "
                   f"{'they are' if len(hi) > 1 else 'it is'} fixed" + (f" ({rest} more note{'s' if rest > 1 else ''})" if rest else "") + ".")
    else:
        out.append("**✅ no high findings**" + (f" — {len(fs)} note{'s' if len(fs) > 1 else ''} below." if fs else "."))
    out.append("")
    by = {(s.get("path"), s.get("side"), s.get("viewport")): s.get("url") or "" for s in vrec.get("shots") or []}
    has_before = bool(vrec.get("has_before"))
    if has_before:
        out += ["| Page | Desktop — before | Desktop — after | Mobile — before | Mobile — after |", "|---|---|---|---|---|"]
    else:
        out += ["| Page | Desktop — after | Mobile — after |", "|---|---|---|"]
    for p in vrec.get("pages") or []:
        if not p.get("verdict"):
            continue
        path = p["path"]
        mark = {"high": "❌", "notes": "⚠️", "clean": "✅"}.get(p.get("verdict"), "·")
        cells = ([_img(by.get((path, "before", "desktop"), ""), 220), _img(by.get((path, "after", "desktop"), ""), 220),
                  _img(by.get((path, "before", "mobile"), ""), 110), _img(by.get((path, "after", "mobile"), ""), 110)]
                 if has_before else
                 [_img(by.get((path, "after", "desktop"), ""), 260), _img(by.get((path, "after", "mobile"), ""), 120)])
        out.append(f"| {mark} `{_cell(path)}` | " + " | ".join(cells) + " |")
    if fs:
        out += ["", "**Findings**", ""]
        order = {"high": 0, "medium": 1, "low": 2}
        for f in sorted(fs, key=lambda x: order.get(x.get("severity"), 3))[:24]:
            out.append(f"- {_SEV.get(f.get('severity'), f.get('severity'))} · `{_cell(f.get('page'))}` · "
                       f"{_cell(f.get('viewport'))} · {_cell(f.get('category'))}: {_cell(f.get('what'))[:300]}"
                       + (f" — {_cell(f.get('where'))[:120]}" if f.get("where") else "")
                       + (" _(measured)_" if f.get("source") == "measured" else "")
                       + (f" _({_cell(f['note'])})_" if f.get("note") else ""))
    done = [p for p in vrec.get("pages") or [] if p.get("does_what_asked")]
    if done:
        out += ["", "**Does the change visibly do what was asked?** " +
                "; ".join(f"`{_cell(p['path'])}`: {_cell(p['does_what_asked'])}" for p in done[:8])]
    extra = []
    if vrec.get("siblings"):
        extra.append("compared with " + ", ".join(f"`{_cell(s['path'])}`" for s in vrec["siblings"]))
    if not has_before:
        extra.append("no before images (" + _cell(vrec.get("base_error") or "the base branch front was not available")[:160] + ")")
    if vrec.get("skipped"):
        extra.append("not screenshotted: " + ", ".join(f"`{_cell(s['path'])}` ({_cell(s['why'])})"
                                                      for s in vrec["skipped"][:4]))
    unchecked = [p for p in vrec.get("pages") or [] if not p.get("verdict")]
    if unchecked:
        extra.append("not checked: " + ", ".join(f"`{_cell(p['path'])}` ({_cell(p.get('summary'))[:140]})"
                                                 for p in unchecked[:4]))
    if vrec.get("upload_error"):
        extra.append("images could not be uploaded (" + _cell(vrec["upload_error"])[:120] + ")")
    extra.append(f"vision review: {vrec.get('calls', 0)} call(s), {_usd(vrec.get('cost_usd'))}")
    out += ["", "_" + "; ".join(extra) + ". Rubric: overflow/clipping, contrast, hidden or overlapping call-to-action, "
            "broken images, RTL/Arabic, untranslated text, consistency with sibling pages, does the change do what was "
            "asked. A defect the base branch already has is a note, never a blocker. Local copy, synthetic data._",
            SECTION_END]
    return "\n".join(out) + "\n"


def with_section(body: str, sec: str) -> str:
    """PURE. Replace / append / remove (sec == '') the visual block."""
    b = _SECTION_RX.sub("", body or "").rstrip("\n")
    return (b + "\n\n" + sec) if sec else b + "\n"


def card_line(vrec: Optional[dict], lang: str = "en") -> str:
    """PURE. One result-card line (English; fixed Arabic copy)."""
    if not isinstance(vrec, dict) or not vrec.get("status"):
        return ""
    ar = str(lang or "").lower().startswith("ar")
    st = vrec["status"]
    if st in (NOT_RUN, CAPTURED):
        r = _cell(vrec.get("reason") or "")[:200]
        return f"👁️ الفحص البصري ما انعمل: {r}" if ar else f"👁️ Visual check not run: {r}"
    n = len([p for p in vrec.get("pages") or [] if p.get("verdict")])
    fs = vrec.get("findings") or []
    hi = [f for f in fs if f.get("severity") == "high"]
    cost = _usd(vrec.get("cost_usd"))
    if hi:
        f = hi[0]
        what = f"{_cell(f.get('page'))} ({_cell(f.get('viewport'))}): {_cell(f.get('what'))[:140]}"
        return (f"👁️ الفحص البصري: {len(hi)} مشكلة كبيرة — أولها {what}" if ar
                else f"👁️ Visual check: {len(hi)} high finding(s) — first: {what} ({n} pages, {cost})")
    if ar:
        return f"👁️ الفحص البصري: {n} صفحة، ما في مشاكل كبيرة" + (f" ({len(fs)} ملاحظات)" if fs else "")
    return f"👁️ Visual check: {n} page(s), no high findings" + (f" ({len(fs)} notes)" if fs else "") + f", {cost}"


def blocker_detail(vrec: dict) -> str:
    hi = [f for f in vrec.get("findings") or [] if f.get("severity") == "high"]
    if not hi:
        return ""
    f = hi[0]
    return (f"{len(hi)} high visual finding(s) — first: {f.get('page')} ({f.get('viewport')}, {f.get('category')}): "
            f"{f.get('what')}")[:300]


# ── I/O: prepare (before the stack), on_finish (after the run) ───────────────
def _gh_json(url: str, hdr: dict) -> Any:
    import httpx  # noqa: PLC0415
    r = httpx.get(url, headers=hdr, timeout=25)
    return r.json() if r.status_code < 400 else None


def pr_changes(prs: list) -> list:
    """[{"repo", "number", "base_ref", "head_ref", "files": [{"path", "status", "patch"}]}] of the PRs."""
    from v2.orchestration import pr_ready_gate as prg  # noqa: PLC0415
    out = []
    for p in prs or []:
        m = re.search(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)", str((p or {}).get("url") or ""))
        if not m:
            continue
        try:
            hdr = prg._gh(m.group(1))
            if not hdr:
                continue
            u = f"https://api.github.com/repos/{m.group(1)}/pulls/{m.group(2)}"
            pr = _gh_json(u, hdr) or {}
            files: list = []
            for page in (1, 2, 3):
                fl = _gh_json(f"{u}/files?per_page=100&page={page}", hdr) or []
                files += [__import__("v2.journey.route_scope", fromlist=["_"]).file_entry(f)   # + the parsed full patch
                          for f in fl if isinstance(f, dict)]
                if len(fl) < 100:
                    break
            out.append({"repo": m.group(1), "number": int(m.group(2)), "base_ref": (pr.get("base") or {}).get("ref") or "",
                        "head_ref": (pr.get("head") or {}).get("ref") or "", "files": files})
        except Exception as e:  # noqa: BLE001
            log.warning("visual.pr_files_failed", error=type(e).__name__)
    return out


def front_repo_names(recipe: Optional[dict]) -> set:
    fr = (recipe or {}).get("front") or {}
    names = {fr.get("repo")} if fr.get("repo") else set()
    for n, i in ((recipe or {}).get("repos") or {}).items():
        if isinstance(i, dict) and i.get("kind") == "front":
            names.add(n)
    return {n for n in names if n}


def service_changes(changes: list, recipe: Optional[dict], run_dir: str, repos: dict) -> list:
    """[{"service", "pages"}] — pages that ANOTHER service of the stack renders itself and that the
    PR's files change (reach.changed_pages). Never raises."""
    try:
        from v2.journey import reach as _reach  # noqa: PLC0415
        back = ((recipe or {}).get("back") or {}).get("repo")
        svcs = {n for n, i in ((recipe or {}).get("repos") or {}).items()
                if isinstance(i, dict) and i.get("kind") == "back" and n != back}
        out = []
        for c in changes or []:
            name = str(c.get("repo") or "").split("/")[-1]
            if name not in svcs or name not in repos:
                continue
            pages = _reach.service_pages(os.path.join(run_dir, repos[name]))
            hit = _reach.changed_pages(pages, [f.get("path") for f in c.get("files") or []])
            if hit:
                out.append({"service": name, "pages": [p["path"] for p in hit]})
        return out
    except Exception as e:  # noqa: BLE001
        log.warning("visual.service_changes_failed", error=type(e).__name__)
        return []


async def prepare(spec: dict, prs: list, recipe: dict, run_dir: str, repos: dict, *,
                  changes: Optional[list] = None, clone: Optional[Callable] = None) -> Optional[dict]:
    """Before the stack starts. None = flag off or no front-end change (no visual check at all).
    Else the visual context {"front_root", "changed", "base_dir" (front cloned at the PR base),
    "shots_dir", ...} or one with "reason" when it cannot run. Never raises."""
    try:
        changes = await asyncio.to_thread(pr_changes, prs) if changes is None else changes
        names = front_repo_names(recipe)
        ui = front_changes(changes, names or None)
        svc_changed = await asyncio.to_thread(service_changes, changes, recipe, run_dir, repos)
        if not ui and svc_changed:     # sq-journey-reach-actors: only a service's own pages changed
            from initiatives.goal_run import runs_root  # noqa: PLC0415
            names_svc = {x["service"] for x in svc_changed}
            return {"changed_files": sorted({f"{c['repo'].split('/')[-1]}:{fl.get('path')}" for c in changes
                                             for fl in c.get("files") or []
                                             if c["repo"].split("/")[-1] in names_svc})[:40],
                    "service_changed": svc_changed,
                    "shots_dir": os.path.join(runs_root(), "visual-" + os.path.basename(run_dir.rstrip("/")))}
        if not ui:
            return None
        from initiatives.goal_run import runs_root  # noqa: PLC0415
        vctx: dict = {"changed_files": sorted({f"{c['repo']}:{c['path']}" for c in ui})[:40],
                      "shots_dir": os.path.join(runs_root(), "visual-" + os.path.basename(run_dir.rstrip("/")))}
        if svc_changed:
            vctx["service_changed"] = svc_changed
        front = ((recipe or {}).get("front") or {}).get("repo") or ui[0]["repo"]
        if front not in repos:
            vctx["reason"] = f"the front repository {front} is not part of the local copy"
            return vctx
        vctx["front_root"] = os.path.join(run_dir, repos[front])
        vctx["changed"] = [c for c in ui if c["repo"] == front]
        if not vctx["changed"]:
            vctx["reason"] = "the changed UI files are not in the front the local copy serves"
            return vctx
        pr = next((c for c in changes if c["repo"].split("/")[-1] == front and c.get("base_ref")), None)
        vctx["base_ref"] = (pr or {}).get("base_ref") or ""
        if pr:
            dest = repos[front].rstrip("/") + "__base"
            try:
                if clone is None:
                    from initiatives.goal_run import _clone  # noqa: PLC0415
                    from v2.epics.merge_watch import _token_for  # noqa: PLC0415

                    def clone(gh, br, d):
                        return _clone(gh, br, d, _token_for(gh) or "")
                await asyncio.to_thread(clone, pr["repo"], pr["base_ref"], os.path.join(run_dir, dest))
                vctx["base_dir"] = dest
            except Exception as e:  # noqa: BLE001
                log.warning("visual.base_clone_failed", error=type(e).__name__)
                vctx["base_error"] = f"the base branch {pr['base_ref']} could not be cloned ({type(e).__name__})"
        return vctx
    except Exception as e:  # noqa: BLE001
        log.warning("visual.prepare_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        return {"reason": f"the visual check could not be prepared ({type(e).__name__})", "changed_files": []}


def _upload(vrec: dict, key_prefix: str) -> None:
    """Screenshots -> the goal-run shot store (signed app links that outlive S3 presigned URLs)."""
    from initiatives import goal_run  # noqa: PLC0415
    items = [s for s in vrec.get("shots") or [] if s.get("file") and os.path.isfile(s["file"])]
    rec = {"shots": [{"path": s["path"], "file": s["file"]} for s in items]}
    goal_run._upload_shots(rec, key_prefix)
    for s, x in zip(items, rec["shots"]):
        s["url"] = x.get("url") or ""
    if items and not any(s.get("url") for s in items):
        vrec["upload_error"] = "the screenshot store did not accept the files"


def _materialize(vrec: dict, shots_dir: str) -> None:
    """A remote runner's inline images -> files (review + upload work the same way)."""
    for i, s in enumerate(vrec.get("shots") or []):
        if s.get("png_b64") and not (s.get("file") and os.path.isfile(s["file"])):
            os.makedirs(shots_dir, exist_ok=True)
            fp = os.path.join(shots_dir, f"{i + 1:02d}-{s.get('side')}-{s.get('viewport')}-{_slug(str(s.get('path')))}.png")
            with open(fp, "wb") as f:
                f.write(base64.b64decode(s["png_b64"]))
            s["file"] = fp


def _slim(vrec: dict) -> dict:
    """What is stored on the spec: no image bytes, no local paths."""
    out = {k: v for k, v in vrec.items() if k != "shots"}
    out["shots"] = [{k: v for k, v in s.items() if k in ("path", "side", "viewport", "url", "redirected", "error", "sibling")}
                    | {"facts": _facts_brief(s.get("facts"))} for s in vrec.get("shots") or []][:40]
    return out


def _patch_bodies(prs: list, sec: str) -> None:
    import httpx  # noqa: PLC0415

    from v2.orchestration import pr_ready_gate as prg  # noqa: PLC0415
    for p in prs or []:
        m = re.search(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)", str((p or {}).get("url") or ""))
        if not m:
            continue
        try:
            hdr = prg._gh(m.group(1))
            if not hdr:
                continue
            u = f"https://api.github.com/repos/{m.group(1)}/pulls/{m.group(2)}"
            pr = httpx.get(u, headers=hdr, timeout=20).json() or {}
            if pr.get("merged") or pr.get("state") == "closed":
                continue
            new = prg.body_for_write(with_section(pr.get("body") or "", sec), "", str((p or {}).get("url") or ""))   # the PR's language
            if new != (pr.get("body") or ""):
                httpx.patch(u, headers=hdr, json={"body": new}, timeout=20)
        except Exception as e:  # noqa: BLE001
            log.warning("visual.pr_body_failed", error=type(e).__name__)


async def on_finish(spec_id: str, rec: dict, verdict: Optional[dict], *, spec: Optional[dict] = None,
                    call: Optional[Callable] = None, record_blocker: Optional[Callable] = None,
                    clear_blocker: Optional[Callable] = None, patch: Optional[Callable] = None,
                    upload: Optional[Callable] = None, changes: Optional[list] = None) -> dict:
    """journey run.finish hook: review the captured screenshots — or, when the PRs touch UI files
    but the run never got to the capture, the honest "not run: <reason>" — upload, PR section,
    blocker. rec["visual"] is slimmed (no bytes). Returns rec. Never raises."""
    if not isinstance(rec, dict):
        return rec
    vrec = rec.get(KEY) if isinstance(rec.get(KEY), dict) else None
    shots_dir = ""
    try:
        if spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
            spec = get_spec(spec_id) or {}
        prs = [p for p in (verdict or {}).get("prs") or [] if isinstance(p, dict)]
        if vrec is None:
            if rec.get("status") == "running":
                return rec
            ch = await asyncio.to_thread(pr_changes, prs) if changes is None else changes
            if not front_changes(ch):
                return rec
            why = str(rec.get("reason") or "the local copy did not get to the page check")
            vrec = {"status": NOT_RUN, "reason": f"the local copy of the product did not run — {why}"[:400]}
        if vrec.get("status") == CAPTURED:
            from v2.journey import run as _jr  # noqa: PLC0415
            shots_dir = os.path.dirname(next((s["file"] for s in vrec.get("shots") or [] if s.get("file")), "")) or \
                os.path.join("/tmp", "visual-" + re.sub(r"[^A-Za-z0-9]", "", spec_id)[-12:])
            from cost.context import entry_scope  # noqa: PLC0415
            await asyncio.to_thread(_materialize, vrec, shots_dir)
            with entry_scope("visual_review", {"tenant_id": spec.get("tenant_id"), "spec_id": spec_id}):
                vrec = await asyncio.to_thread(review, vrec, request_text=str(spec.get("user_message") or ""),
                                               goals=_jr.goals_of(spec), model=model_id(str(spec.get("tenant_id") or "")),
                                               call=call, retry_json=json_retry_on(str(spec.get("tenant_id") or "")))
            try:
                key = f"goal-runs/visual-{re.sub(r'[^A-Za-z0-9]', '', spec_id)[-12:]}-{int(time.time())}"
                await asyncio.to_thread(upload or _upload, vrec, key)
            except Exception as e:  # noqa: BLE001
                log.warning("visual.upload_failed", error=type(e).__name__)
                vrec["upload_error"] = type(e).__name__
        slim = _slim(vrec)
        rec[KEY] = slim
        if record_blocker is None or clear_blocker is None:
            from v2.orchestration import success_gate as sg  # noqa: PLC0415
            record_blocker = record_blocker or sg.record_blocker
            clear_blocker = clear_blocker or sg.clear_blocker
        if slim.get("status") == FAILED:
            record_blocker(spec_id, BLOCKER_KIND, "", blocker_detail(slim))
        else:
            clear_blocker(spec_id, BLOCKER_KIND, "")
        await asyncio.to_thread(patch or _patch_bodies, prs, section(slim))
        log.info("visual.done", spec_id=spec_id[:16], status=slim.get("status"), pages=len(slim.get("pages") or []),
                 findings=len(slim.get("findings") or []),
                 high=len([f for f in slim.get("findings") or [] if f.get("severity") == "high"]),
                 calls=slim.get("calls"), cost_usd=slim.get("cost_usd"), reason=str(slim.get("reason") or "")[:160])
    except Exception as e:  # noqa: BLE001
        log.warning("visual.finish_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        if isinstance(rec.get(KEY), dict) and rec[KEY].get("shots") and rec[KEY].get("status") == CAPTURED:
            rec[KEY] = {"status": NOT_RUN, "reason": f"the visual review failed ({type(e).__name__})"}
    finally:
        if shots_dir and os.path.basename(shots_dir).startswith("visual-") and os.path.isdir(shots_dir):
            shutil.rmtree(shots_dir, ignore_errors=True)       # screenshots of customer pages never stay locally
    return rec


__all__ = ["MODEL_FLAG", "KEY", "BLOCKER_KIND", "MAX_ROUTES", "VIEWPORTS", "RUBRIC", "model_id",
           "is_front_file", "front_changes", "route_table", "affected_routes", "siblings", "visited_paths",
           "base_port_for", "plan_base_front", "capture", "measured_findings", "apply_policy", "review", "section",
           "with_section", "card_line", "blocker_detail", "pr_changes", "prepare", "on_finish", "bedrock_vision"]
