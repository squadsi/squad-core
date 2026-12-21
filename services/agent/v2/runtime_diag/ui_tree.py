"""v2/runtime_diag/ui_tree.py — static model of a front end's UI tree (Phase 9).

Pure file reading, no execution. Answers, for a checkout:

  detect(root)                  which framework (angular | react | vue | unknown)
  RouteTable(root).resolve(url) the route chain a URL renders: every routed
                                component from the bootstrap root down to the
                                leaf, with its file, guards and params
  RouteTable.component_chain()  the same chain with each component's facts
  RouteTable.find_by_text(t)    components whose template shows a text the
                                customer quoted, and the URL patterns that
                                render them (a message without a URL still
                                gives a page to open)
  component_meta(file, cls)     decorator facts (selector, template, change-
                                detection value AS WRITTEN, injected types,
                                router-outlet host, async pipe / signals use)
  http_calls_of(meta)           the HTTP calls a component makes (directly or
                                through the injected service methods it calls)

Framework knowledge here is SYNTAX ONLY (how routes and decorators are written);
what a setting means for the bug lives in hypotheses / knowledge.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from typing import Optional

from observability.logging import get_logger  # noqa: E402

_log = get_logger("squadcode.runtime_diag.ui_tree")

_SKIP_DIRS = {"node_modules", "dist", "build", ".git", ".angular", "coverage", "out", "e2e"}
_BT = "\x60"   # backtick (template literal quote)
_QUOTES = "'\"" + _BT


def _read(p: str) -> str:
    """Raw text (newline='' keeps CRLF) so every offset is a byte-faithful
    character offset into the file the sandbox edits."""
    try:
        with open(p, encoding="utf-8", errors="replace", newline="") as f:
            return f.read()
    except OSError:
        _log.debug("runtime_diag.swallowed", where="ui_tree.py:42")
        return ""


def _walk(root: str, exts: tuple, limit: int = 6000) -> list:
    out = []
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in _SKIP_DIRS and not d.startswith(".")]
        for f in fns:
            if f.endswith(exts) and not re.search(r"\.(spec|test|stories)\.", f):
                out.append(os.path.join(dp, f))
                if len(out) >= limit:
                    return sorted(out)
    return sorted(out)


def detect(root: str) -> dict:
    """{framework, version, src} of a front checkout."""
    pkg = {}
    try:
        pkg = json.loads(_read(os.path.join(root, "package.json")) or "{}")
    except ValueError:
        _log.debug("runtime_diag.swallowed", where="ui_tree.py:63")
        pkg = {}
    deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
    src = os.path.join(root, "src") if os.path.isdir(os.path.join(root, "src")) else root
    if os.path.isfile(os.path.join(root, "angular.json")) or "@angular/core" in deps:
        return {"framework": "angular", "version": str(deps.get("@angular/core") or ""), "src": src}
    if "vue" in deps:
        return {"framework": "vue", "version": str(deps.get("vue") or ""), "src": src}
    if "react" in deps:
        return {"framework": "react", "version": str(deps.get("react") or ""), "src": src}
    return {"framework": "unknown", "version": "", "src": src}


# ── tolerant TS/JS scanning ─────────────────────────────────────────────────

def strip_comments(t: str) -> str:
    """Comments → spaces (same length, so offsets/lines stay valid); strings kept."""
    out = list(t)
    i, n = 0, len(t)
    while i < n:
        c = t[i]
        if c in _QUOTES:
            i = _skip_string(t, i)
            continue
        if t.startswith("//", i):
            j = t.find("\n", i)
            j = n if j < 0 else j
            for k in range(i, j):
                out[k] = " "
            i = j
            continue
        if t.startswith("/*", i):
            j = t.find("*/", i + 2)
            j = n if j < 0 else j + 2
            for k in range(i, j):
                if out[k] != "\n":
                    out[k] = " "
            i = j
            continue
        i += 1
    return "".join(out)


def _skip_string(t: str, i: int) -> int:
    q = t[i]
    j = i + 1
    n = len(t)
    while j < n:
        if t[j] == "\\":
            j += 2
            continue
        if q == _BT and t.startswith("$" + "{", j):
            j = match_close(t, j + 1) + 1
            continue
        if t[j] == q:
            return j + 1
        if q != _BT and t[j] == "\n":
            return j + 1
        j += 1
    return n


def match_close(t: str, i: int) -> int:
    """Index of the bracket closing the one at t[i]; len(t)-1 if unbalanced."""
    pairs = {"(": ")", "[": "]", "{": "}"}
    if i >= len(t) or t[i] not in pairs:
        return len(t) - 1
    stack = [pairs[t[i]]]
    j = i + 1
    n = len(t)
    while j < n and stack:
        c = t[j]
        if c in _QUOTES:
            j = _skip_string(t, j)
            continue
        if c in pairs:
            stack.append(pairs[c])
        elif c == stack[-1]:
            stack.pop()
            if not stack:
                return j
        j += 1
    return n - 1


def split_top(t: str, sep: str = ",") -> list:
    """Split text on top-level separators → [(start, end)] offsets."""
    parts, depth, start, j, n = [], 0, 0, 0, len(t)
    while j < n:
        c = t[j]
        if c in _QUOTES:
            j = _skip_string(t, j)
            continue
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif c == sep and depth == 0:
            parts.append((start, j))
            start = j + 1
        j += 1
    if t[start:].strip():
        parts.append((start, n))
    return parts


def object_keys(body: str) -> dict:
    """Top-level key: value pairs of an object literal body (no braces) →
    {key: (value_text, offset_in_body)}."""
    out = {}
    for s, e in split_top(body):
        seg = body[s:e]
        m = re.match(r"\s*['\"]?([A-Za-z_$][\w$]*)['\"]?\s*:\s*", seg)
        if m:
            out[m.group(1)] = (seg[m.end():].strip(), s + m.end())
        else:
            m2 = re.match(r"\s*([A-Za-z_$][\w$]*)\s*$", seg)      # shorthand {component}
            if m2:
                out[m2.group(1)] = (m2.group(1), s)
    return out


def str_value(v: str) -> Optional[str]:
    m = re.match(r"""\s*(['"\x60])(.*?)\1\s*$""", v or "", re.S)
    return m.group(2) if m else None


def line_of(text: str, off: int) -> int:
    return text.count("\n", 0, max(0, off)) + 1


# ── imports ────────────────────────────────────────────────────────────────

_IMPORT = re.compile(r"import\s*(?:type\s+)?\{([^}]*)\}\s*from\s*['\"]([^'\"]+)['\"]|"
                     r"import\s+([A-Za-z_$][\w$]*)\s*(?:,\s*\{([^}]*)\})?\s*from\s*['\"]([^'\"]+)['\"]")


def resolve_module(from_file: str, spec: str, root: str) -> Optional[str]:
    if spec.startswith("."):
        base = os.path.normpath(os.path.join(os.path.dirname(from_file), spec))
    elif spec.startswith(("src/", "app/")):
        base = os.path.normpath(os.path.join(root, spec if spec.startswith("src/") else "src/" + spec))
    elif spec.startswith("@/"):
        base = os.path.normpath(os.path.join(root, "src", spec[2:]))
    else:
        return None
    for cand in (base, base + ".ts", base + ".tsx", base + ".js", base + ".jsx", base + ".vue",
                 os.path.join(base, "index.ts"), os.path.join(base, "index.tsx"),
                 os.path.join(base, "index.js")):
        if os.path.isfile(cand):
            return cand
    return None


def imports_of(file: str, root: str) -> dict:
    """{local name: resolved file} for one source file."""
    t = _read(file)
    out = {}
    for m in _IMPORT.finditer(t):
        if m.group(2):
            names, spec = m.group(1), m.group(2)
        else:
            names, spec = (m.group(4) or ""), m.group(5)
        target = resolve_module(file, spec, root)
        if not target:
            continue
        if m.group(3):
            out[m.group(3)] = target
        for nm in (names or "").split(","):
            nm = nm.strip()
            a = re.match(r"([\w$]+)(?:\s+as\s+([\w$]+))?", nm) if nm else None
            if a:
                out[a.group(2) or a.group(1)] = target
    return out


def _declares(file: str, name: str) -> bool:
    return bool(re.search(r"\b(?:class|function|const)\s+%s\b" % re.escape(name), _read(file)))


def class_file(name: str, near: str, root: str, index: Optional[dict] = None) -> Optional[str]:
    """The file that declares a class/component: via the imports of the file that
    uses it (following one barrel re-export), else the repo index."""
    f = imports_of(near, root).get(name) if near else None
    if f and _declares(f, name):
        return f
    if f:
        for m in re.finditer(r"export\s*(?:\*|\{[^}]*\})\s*from\s*['\"]([^'\"]+)['\"]", _read(f)):
            g = resolve_module(f, m.group(1), root)
            if g and _declares(g, name):
                return g
    if near and _declares(near, name):
        return near
    if index is not None:
        return index.get(name)
    return None


def class_index(root: str) -> dict:
    idx: dict = {}
    for p in _walk(root, (".ts", ".tsx", ".js", ".jsx")):
        t = _read(p)
        for m in re.finditer(r"\bexport\s+(?:default\s+)?(?:abstract\s+)?(?:class|function|const)\s+"
                             r"([A-Za-z_$][\w$]*)", t):
            idx.setdefault(m.group(1), p)
    return idx


# ── component facts ────────────────────────────────────────────────────────

@dataclass
class ComponentMeta:
    name: str
    file: str
    line: int = 0
    selector: str = ""
    template_file: str = ""
    template: str = ""
    change_detection: str = ""          # value AS WRITTEN; '' = not set (framework default)
    change_detection_line: int = 0
    change_detection_span: list = field(default_factory=list)   # [start, end] offsets in file
    injects: list = field(default_factory=list)       # [{name, type}]
    hosts_router_outlet: bool = False
    uses_async_pipe: bool = False
    uses_signals: bool = False
    refresh_handle: str = ""            # name of an injected change-detector reference
    standalone: bool = False

    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop("template", None)
        return d


def component_meta(file: str, cls: str, root: str) -> Optional[ComponentMeta]:
    raw = _read(file)
    if not raw:
        return None
    t = strip_comments(raw)
    m = re.search(r"\b(?:class|function|const)\s+%s\b" % re.escape(cls), t)
    if not m:
        return None
    meta = ComponentMeta(name=cls, file=file, line=line_of(t, m.start()))
    dec = None
    for dm in re.finditer(r"@Component\s*\(", t[:m.start()]):
        dec = dm
    if dec is not None:
        o = t.find("{", dec.end() - 1)
        if 0 <= o < m.start():
            body = t[o + 1:match_close(t, o)]
            keys = object_keys(body)
            meta.selector = str_value(keys.get("selector", ("", 0))[0]) or ""
            tu = str_value(keys.get("templateUrl", ("", 0))[0])
            if tu:
                meta.template_file = os.path.normpath(os.path.join(os.path.dirname(file), tu))
                meta.template = _read(meta.template_file)
            elif "template" in keys:
                meta.template = str_value(keys["template"][0]) or keys["template"][0]
            if "changeDetection" in keys:
                v, off = keys["changeDetection"]
                meta.change_detection = v.strip()
                meta.change_detection_line = line_of(t, o + 1 + off)
                meta.change_detection_span = [o + 1 + off, o + 1 + off + len(v.strip())]
            meta.standalone = keys.get("standalone", ("", 0))[0].strip() == "true"
    if not meta.template and file.endswith((".vue", ".tsx", ".jsx")):
        meta.template = raw
    cm = re.search(r"\bconstructor\s*\(", t[m.end():])
    if cm:
        o = m.end() + cm.end() - 1
        params = t[o + 1:match_close(t, o)]
        for s, e in split_top(params):
            seg = re.sub(r"@\w+\([^)]*\)\s*", "", params[s:e]).strip()
            pm = re.match(r"(?:(?:public|private|protected|readonly)\s+)*([\w$]+)\s*\??:\s*([\w$.]+)", seg)
            if pm:
                meta.injects.append({"name": pm.group(1), "type": pm.group(2)})
    for im in re.finditer(r"([\w$]+)\s*=\s*inject\(\s*([\w$]+)", t[m.end():]):
        meta.injects.append({"name": im.group(1), "type": im.group(2)})
    for inj in meta.injects:
        if inj["type"] == "ChangeDetectorRef":
            meta.refresh_handle = inj["name"]
    tpl = meta.template or ""
    meta.hosts_router_outlet = bool(re.search(r"<router-outlet|<RouterOutlet|<Outlet\b|<router-view", tpl))
    meta.uses_async_pipe = bool(re.search(r"\|\s*async\b", tpl))
    meta.uses_signals = bool(re.search(r"\bsignal\s*\(|\bcomputed\s*\(|toSignal\s*\(", t[m.end():]))
    return meta


def class_body(file: str, cls: str) -> str:
    t = strip_comments(_read(file))
    m = re.search(r"\bclass\s+%s\b[^{]*\{" % re.escape(cls), t)
    if not m:
        return ""
    o = m.end() - 1
    return t[o:match_close(t, o) + 1]


# ── routes ─────────────────────────────────────────────────────────────────

@dataclass
class RouteNode:
    path: str
    component: str = ""
    component_file: str = ""
    file: str = ""
    line: int = 0
    lazy: str = ""                        # file of a lazily loaded module / component
    guards: dict = field(default_factory=dict)        # key -> [start, end] offsets in file
    redirect: str = ""
    children: list = field(default_factory=list)

    def brief(self, root: str = "") -> dict:
        rel = (lambda p: os.path.relpath(p, root) if (root and p) else p)
        return {"path": self.path, "component": self.component,
                "component_file": rel(self.component_file), "file": rel(self.file),
                "line": self.line, "guards": sorted(self.guards)}


_GUARD_KEYS = ("canActivate", "canActivateChild", "canLoad", "canMatch", "resolve", "beforeEnter",
               "loader")


class RouteTable:
    """Every route the app declares, as a tree (+ the bootstrap component)."""

    def __init__(self, root: str, framework: str = ""):
        self.root = root
        self.framework = framework or detect(root)["framework"]
        self.src = os.path.join(root, "src") if os.path.isdir(os.path.join(root, "src")) else root
        self._idx: Optional[dict] = None
        self._seen: set = set()
        self._foreign: list = []          # (file, offset, array) of route arrays defined in another file
        self.bootstrap: Optional[ComponentMeta] = None
        self.routes: list = self._root_routes()

    @property
    def index(self) -> dict:
        if self._idx is None:
            self._idx = class_index(self.src)
        return self._idx

    def _arrays_in(self, file: str) -> list:
        """[(offset, array_text)] of the route arrays a file registers."""
        t = strip_comments(_read(file))
        out = []
        for m in re.finditer(r"RouterModule\s*\.\s*for(?:Root|Child)\s*\(|provideRouter\s*\(|"
                             r"createBrowserRouter\s*\(|createHashRouter\s*\(|createRouter\s*\(", t):
            o = m.end() - 1
            inner = t[o + 1:match_close(t, o)]
            sp = split_top(inner)
            first = inner[:sp[0][1]] if sp else inner
            lead = len(first) - len(first.lstrip())
            fs = first.strip()
            if fs.startswith("["):
                s0 = o + 1 + lead
                out.append((s0, t[s0:match_close(t, s0) + 1]))
            elif fs.startswith("{"):
                rm = re.search(r"\broutes\s*:\s*(\[|[A-Za-z_$][\w$]*)", fs)
                if rm and rm.group(1) == "[":
                    s0 = o + 1 + lead + rm.start(1)
                    out.append((s0, t[s0:match_close(t, s0) + 1]))
                elif rm:
                    out += self._named_array(t, rm.group(1))
            elif re.fullmatch(r"[A-Za-z_$][\w$]*", fs):
                found = self._named_array(t, fs)
                if not found:                       # const routes imported from another file
                    other = imports_of(file, self.root).get(fs)
                    if other and other not in self._seen:
                        self._seen.add(other)
                        for o2, a2 in self._named_array(strip_comments(_read(other)), fs):
                            self._foreign.append((other, o2, a2))
                out += found
        return out

    @staticmethod
    def _named_array(t: str, name: str) -> list:
        m = re.search(r"\b(?:const|let|var)\s+%s\b[^=]*=\s*\[" % re.escape(name), t)
        if not m:
            return []
        s0 = m.end() - 1
        return [(s0, t[s0:match_close(t, s0) + 1])]

    def _parse_array(self, file: str, off: int, arr: str) -> list:
        nodes = []
        stripped = strip_comments(_read(file))
        inner = arr[1:-1]
        for s, e in split_top(inner):
            seg = inner[s:e]
            lead = len(seg) - len(seg.lstrip())
            seg = seg.strip()
            if not seg.startswith("{"):
                continue
            abs_o = off + 1 + s + lead
            body = seg[1:match_close(seg, 0)]
            keys = object_keys(body)
            path = str_value(keys.get("path", ("''", 0))[0])
            node = RouteNode(path=path if path is not None else "", file=file,
                             line=line_of(stripped, abs_o))
            comp = (keys.get("component") or keys.get("element") or keys.get("Component") or ("", 0))[0]
            cm = re.search(r"<\s*([A-Z][\w$]*)|^([A-Z][\w$]*)$", comp.strip())
            if cm:
                node.component = cm.group(1) or cm.group(2)
                node.component_file = class_file(node.component, file, self.root, self.index) or ""
            for lk in ("loadChildren", "loadComponent", "lazy"):
                if lk in keys:
                    v = keys[lk][0]
                    im = re.search(r"import\(\s*['\"]([^'\"]+)['\"]\s*\)", v) or re.match(
                        r"\s*['\"]([^'\"#]+)#?(\w*)['\"]", v)
                    if im:
                        node.lazy = resolve_module(file, im.group(1), self.root) or ""
                    mm = re.search(r"\.then\(\s*\(?\s*(\w+)\s*\)?\s*=>\s*\1\.(\w+)", v)
                    if lk == "loadComponent" and mm:
                        node.component = mm.group(2)
                        node.component_file = node.lazy
            if "redirectTo" in keys:
                node.redirect = str_value(keys["redirectTo"][0]) or "?"
            for gk in _GUARD_KEYS:
                if gk in keys:
                    v, voff = keys[gk]
                    gs = abs_o + 1 + voff
                    node.guards[gk] = [gs, gs + len(v)]
            if "children" in keys:
                v, voff = keys["children"]
                if v.startswith("["):
                    s1 = abs_o + 1 + voff
                    node.children = self._parse_array(file, s1, v[:match_close(v, 0) + 1])
            if node.lazy and not node.children and "loadComponent" not in keys \
                    and node.lazy not in self._seen:
                self._seen.add(node.lazy)
                node.children = [c for o2, a2 in self._arrays_in(node.lazy)
                                 for c in self._parse_array(node.lazy, o2, a2)]
            nodes.append(node)
        return nodes

    def _root_routes(self) -> list:
        files = [p for p in _walk(self.src, (".ts", ".tsx", ".js", ".jsx"))
                 if re.search(r"forRoot\s*\(|provideRouter\s*\(|createBrowserRouter\s*\(|"
                              r"createHashRouter\s*\(|createRouter\s*\(", _read(p))]
        if self.framework == "angular":
            self.bootstrap = self._bootstrap_component()
        routes = []
        for f in files:
            for off, arr in self._arrays_in(f):
                routes += self._parse_array(f, off, arr)
            while self._foreign:
                of, oo, oa = self._foreign.pop(0)
                routes += self._parse_array(of, oo, oa)
        if self.framework == "react" and not routes:
            routes = self._jsx_routes()
        return routes

    def _bootstrap_component(self) -> Optional[ComponentMeta]:
        for p in _walk(self.src, (".ts",)):
            t = strip_comments(_read(p))
            m = re.search(r"bootstrap\s*:\s*\[\s*([A-Z][\w$]*)", t) or re.search(
                r"bootstrapApplication\s*\(\s*([A-Z][\w$]*)", t)
            if m:
                f = class_file(m.group(1), p, self.root, self.index)
                if f:
                    return component_meta(f, m.group(1), self.root)
        return None

    def _jsx_routes(self) -> list:
        out = []
        for p in _walk(self.src, (".tsx", ".jsx", ".js")):
            t = _read(p)
            for m in re.finditer(r"<Route\s+[^>]*?path=\{?['\"]([^'\"]*)['\"]\}?[^>]*?"
                                 r"(?:element=\{\s*<\s*([A-Z][\w$]*)|component=\{\s*([A-Z][\w$]*))", t):
                comp = m.group(2) or m.group(3)
                out.append(RouteNode(path=m.group(1).strip("/"), component=comp, file=p,
                                     line=line_of(t, m.start()),
                                     component_file=class_file(comp, p, self.root, self.index) or ""))
        return out

    # ── queries ──
    def resolve(self, url_path: str) -> dict:
        """{chain:[RouteNode], params:{}, matched:bool} for a URL path."""
        segs = [s for s in (url_path or "").split("?")[0].split("#")[0].strip("/").split("/") if s]

        def walk(nodes, rest, chain, params):
            for n in nodes:
                if n.redirect:
                    continue
                psegs = [s for s in n.path.split("/") if s]
                if psegs and psegs[0] in ("**", "*"):
                    continue
                if len(psegs) > len(rest):
                    continue
                ok, p2 = True, dict(params)
                for ps, us in zip(psegs, rest):
                    if ps.startswith(":"):
                        p2[ps[1:].rstrip("?")] = us
                    elif ps.lower() != us.lower():
                        ok = False
                        break
                if not ok:
                    continue
                rest2 = rest[len(psegs):]
                c2 = chain + [n]
                if n.children:
                    sub = walk(n.children, rest2, c2, p2)
                    if sub:
                        return sub
                if not rest2 and (n.component or not n.children):
                    return c2, p2
            return None

        hit = walk(self.routes, segs, [], {})
        if hit:
            return {"chain": hit[0], "params": hit[1], "matched": True}
        return {"chain": [], "params": {}, "matched": False}

    def component_chain(self, url_path: str) -> dict:
        """The rendered component chain for a URL: bootstrap root + every routed
        component (route-less levels skipped), each with its ComponentMeta."""
        r = self.resolve(url_path)
        comps = []
        if self.bootstrap:
            comps.append({"level": "(bootstrap)", "meta": self.bootstrap, "route": None})
        for n in r["chain"]:
            if n.component and n.component_file:
                meta = component_meta(n.component_file, n.component, self.root)
                if meta:
                    comps.append({"level": n.path or "''", "meta": meta, "route": n})
        return {"matched": r["matched"], "params": r["params"], "routes": r["chain"],
                "components": comps}

    def all_paths(self) -> list:
        """[(url_pattern, chain)] for every routed component."""
        out = []

        def walk(nodes, prefix, chain):
            for n in nodes:
                p = "/".join(x for x in (prefix, n.path) if x)
                c2 = chain + [n]
                if n.children:
                    walk(n.children, p, c2)
                if n.component and not n.redirect:
                    out.append(("/" + p, c2))
        walk(self.routes, "", [])
        return out

    def find_by_text(self, texts: list) -> list:
        """[{component, file, template_file, text, url}] for routed components whose
        template contains one of the given texts."""
        want = [t.strip() for t in texts if t and len(t.strip()) >= 3]
        hits = []
        if not want:
            return hits
        cache: dict = {}
        for url, chain in self.all_paths():
            leaf = chain[-1]
            if not leaf.component_file:
                continue
            key = (leaf.component_file, leaf.component)
            if key not in cache:
                cache[key] = component_meta(leaf.component_file, leaf.component, self.root)
            meta = cache[key]
            tpl = (meta.template if meta else "") or ""
            for w in want:
                if w in tpl:
                    hits.append({"component": leaf.component, "file": leaf.component_file,
                                 "template_file": meta.template_file if meta else "",
                                 "text": w, "url": url})
        return hits


# ── HTTP calls of a component ──────────────────────────────────────────────

_HTTP = re.compile(r"\b(?:this\.)?(?:http|_http|httpClient|client|api)\s*\.\s*(get|post|put|patch|delete)\s*"
                   r"(?:<[^>(]*>)?\s*\(|\b(fetch)\s*\(|\baxios\s*\.\s*(get|post|put|patch|delete)\s*\(")
_CONST = re.compile(r"\b(?:export\s+)?(?:const|readonly|static(?:\s+readonly)?)\s+([A-Za-z_$][\w$]*)\s*"
                    r"(?::\s*string\s*)?=\s*(['\"\x60])([^'\"\x60]*)\2")


def _consts(text: str) -> dict:
    return {m.group(1): m.group(3) for m in _CONST.finditer(text)}


def url_template(expr: str, consts: dict) -> str:
    """'/api/x/{p}' from a URL expression: string literals, known constants,
    template-literal placeholders and .replace('{x}', …) → '{x}'; a leading
    base-URL variable is dropped."""
    e = expr.strip()
    e = re.sub(r"\.replace\(\s*(['\"])(\{?[\w]+\}?)\1\s*,.*$", "", e, flags=re.S)
    parts = []
    for s, en in split_top(e, "+"):
        p = e[s:en].strip()
        sv = str_value(p)
        if sv is not None:
            parts.append(re.sub(r"\$\{[^}]*\}", "{p}", sv))
        elif re.fullmatch(r"[A-Za-z_$][\w$.]*", p):
            key = p.split(".")[-1]
            if key in consts:
                parts.append(consts[key])
            elif parts:
                parts.append("{p}")
        elif parts:
            parts.append("{p}")
    u = "".join(parts)
    u = re.sub(r"^https?://[^/]+", "", u)
    if not u:
        return ""
    return u if u.startswith("/") else "/" + u


def http_calls_in(text: str, consts: dict) -> list:
    t = strip_comments(text)
    out = []
    for m in _HTTP.finditer(t):
        if m.group(2):
            method = "GET"
        else:
            method = (m.group(1) or m.group(3) or "get").upper()
        o = m.end() - 1
        args = t[o + 1:match_close(t, o)]
        sp = split_top(args)
        if not sp:
            continue
        first = args[sp[0][0]:sp[0][1]]
        if m.group(2):
            mm = re.search(r"method\s*:\s*['\"](\w+)['\"]", args)
            method = mm.group(1).upper() if mm else "GET"
        u = url_template(first, consts)
        if u:
            out.append({"method": method, "path": u, "line": line_of(t, m.start())})
    return out


def http_calls_of(meta: ComponentMeta, root: str, index: Optional[dict] = None) -> list:
    """Calls the component makes: its own http/fetch calls + the methods it calls
    on injected services (only those methods)."""
    out = []
    body = class_body(meta.file, meta.name) or _read(meta.file)
    for c in http_calls_in(body, _consts(_read(meta.file))):
        out.append({**c, "file": meta.file, "via": meta.name})
    for inj in meta.injects:
        used = set(re.findall(r"this\.%s\s*\.\s*([\w$]+)\s*\(" % re.escape(inj["name"]), body))
        if not used:
            continue
        sf = class_file(inj["type"], meta.file, root, index)
        if not sf:
            continue
        st = _read(sf)
        consts = _consts(st)
        sbody = class_body(sf, inj["type"]) or st
        for meth in sorted(used):
            mm = re.search(r"\n\s*(?:public\s+|async\s+)*%s\s*\([^)]*\)\s*(?::[^{]+)?\{" % re.escape(meth),
                           sbody)
            if not mm:
                continue
            o = mm.end() - 1
            mb = sbody[o:match_close(sbody, o) + 1]
            for c in http_calls_in(mb, consts):
                out.append({**c, "file": sf, "via": f"{inj['type']}.{meth}"})
    return out


# ── NgModule compilation scope (Angular) ───────────────────────────────────

def _names_in(arr_text: str) -> list:
    return re.findall(r"\b([A-Z][\w$]*)\b(?:\s*\.\s*for(?:Root|Child)\s*\([^)]*\))?", arr_text or "")


def ng_modules(src: str) -> dict:
    """{ModuleName: {file, declarations, imports, exports, line}} for every @NgModule."""
    out = {}
    for p in _walk(src, (".ts",)):
        raw = _read(p)
        if "@NgModule" not in raw:
            continue
        t = strip_comments(raw)
        for dm in re.finditer(r"@NgModule\s*\(\s*\{", t):
            o = dm.end() - 1
            close = match_close(t, o)
            keys = object_keys(t[o + 1:close])
            cm = re.search(r"\bexport\s+class\s+([A-Za-z_$][\w$]*)", t[close:])
            if not cm:
                continue
            arr = lambda k: keys.get(k, ("", 0))[0]
            out[cm.group(1)] = {"file": p, "line": line_of(t, dm.start()),
                                "declarations": _names_in(arr("declarations")),
                                "imports": _names_in(arr("imports")), "exports": _names_in(arr("exports"))}
    return out


def module_scope(rt: "RouteTable", component: str) -> dict:
    """Is the component declared in an NgModule that the running app actually
    loads (bootstrap module + lazily loaded route modules, through imports)?
    {declared_in:[…], loaded_modules:[…], declared_in_loaded:[…], standalone}"""
    mods = ng_modules(rt.src)
    roots = []
    for name, m in mods.items():
        if re.search(r"bootstrap\s*:", _read(m["file"])) and "bootstrap" in strip_comments(_read(m["file"])):
            roots.append(name)
    lazy = set()

    def walk(nodes):
        for n in nodes:
            if n.lazy:
                for name, m in mods.items():
                    if os.path.normpath(m["file"]) == os.path.normpath(n.lazy):
                        lazy.add(name)
            walk(n.children)
    walk(rt.routes)
    seen, stack = set(), list(roots) + sorted(lazy)
    while stack:
        x = stack.pop()
        if x in seen or x not in mods:
            continue
        seen.add(x)
        stack += mods[x]["imports"]
    declared = [n for n, m in mods.items() if component in m["declarations"]]
    return {"declared_in": [{"module": n, "file": mods[n]["file"], "line": mods[n]["line"]} for n in declared],
            "loaded_modules": sorted(seen), "declared_in_loaded": [n for n in declared if n in seen],
            "root_modules": roots, "lazy_modules": sorted(lazy)}


__all__ = ["detect", "RouteTable", "RouteNode", "ComponentMeta", "component_meta", "class_body",
           "http_calls_of", "http_calls_in", "url_template", "strip_comments", "match_close",
           "split_top", "object_keys", "imports_of", "class_file", "class_index", "ng_modules",
           "module_scope"]
