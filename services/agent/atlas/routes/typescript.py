"""TypeScript / JavaScript route resolution: Next.js app + pages routers,
Express-style routers (+ app.use mounts across files), NestJS controllers."""
from __future__ import annotations

import posixpath
import re
from typing import Mapping, Optional

from ._common import Route, _blank, _Blocks, _join, _Lines, _slash

# ---------------------------------------------------------------------------
# TypeScript / JavaScript: Next.js (app + pages), Express-style routers, NestJS
# ---------------------------------------------------------------------------

_TS_MASK_RE = re.compile(r"//[^\n]*|/\*[\s\S]*?\*/|\x60(?:\\.|[^\x60\\])*\x60|'(?:\\.|[^'\\\n])*'|\"(?:\\.|[^\"\\\n])*\"")
_TS_EXTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
_Q = "['\"\x60]"
_NEXT_EXPORT_RE = re.compile(
    r"export\s+(?:async\s+)?function\s+(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b"
    r"|export\s+(?:const|let|var)\s+(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b"
    r"|export\s*\{([^}]*)\}"
)
_TS_VARDEF_RE = re.compile(
    r"(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::\s*[\w.<>\[\]]+\s*)?=\s*(?:await\s+)?"
    r"(express\s*\(\s*\)|express\.Router\s*\([^)]*\)|Router\s*\([^)]*\)|new\s+(?:Koa)?Router\s*\(([^)]*)\)|"
    r"(?:Fastify|fastify)\s*\([^)]*\)|new\s+Hono\s*\([^)]*\)|new\s+Elysia\s*\([^)]*\))"
)
_TS_ROUTE_CALL_RE = re.compile(
    r"([A-Za-z_$][\w$]*)\s*\.\s*(get|post|put|delete|patch|all|options|head)\s*\(\s*([\x27\x22\x60])([^\x27\x22\x60]*)\3\s*,"
)
_TS_ROUTE_CHAIN_RE = re.compile(r"([A-Za-z_$][\w$]*)\s*\.\s*route\s*\(\s*([\x27\x22\x60])([^\x27\x22\x60]*)\2\s*\)")
_TS_USE_RE = re.compile(r"([A-Za-z_$][\w$]*)\s*\.\s*(use|register|route)\s*\(\s*([\x27\x22\x60])([^\x27\x22\x60]*)\3\s*,([^;]*?)\)\s*;?", re.S)
_TS_IMPORT_RE = re.compile(
    r"import\s+([A-Za-z_$][\w$]*)\s*(?:,\s*\{[^}]*\})?\s+from\s+['\"]([^'\"]+)['\"]"
    r"|import\s*\{([^}]*)\}\s*from\s*['\"]([^'\"]+)['\"]"
    r"|(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*require\(\s*['\"]([^'\"]+)['\"]\s*\)(?:\.([A-Za-z_$][\w$]*))?"
)
_TS_EXPORT_DEFAULT_RE = re.compile(r"export\s+default\s+([A-Za-z_$][\w$]*)\s*;?|module\.exports\s*=\s*([A-Za-z_$][\w$]*)\s*;?")
_NEST_CTRL_RE = re.compile(
    r"@Controller\s*\(\s*(?:([\x27\x22\x60])([^\x27\x22\x60]*)\1|\{[^}]*?path\s*:\s*([\x27\x22\x60])([^\x27\x22\x60]*)\3[^}]*\}|\[([^\]]*)\])?\s*[^)]*\)"
)
_NEST_VERB_RE = re.compile(r"@(Get|Post|Put|Delete|Patch|All|Options|Head)\s*\(\s*(?:([\x27\x22\x60])([^\x27\x22\x60]*)\2|\[([^\]]*)\])?\s*\)")
_STR_LIT_RE = re.compile(r"[\x27\x22\x60]([^\x27\x22\x60]*)[\x27\x22\x60]")


def _ts_mask(text: str) -> str:
    def rep(m: re.Match) -> str:
        s = m.group(0)
        if s[0] in "'\"\x60" and len(s) >= 2:      # keep the quotes, blank the body
            return s[0] + re.sub(r"[^\n]", " ", s[1:-1]) + s[-1]
        return re.sub(r"[^\n]", " ", s)
    return _TS_MASK_RE.sub(rep, text)


def _next_seg(seg: str) -> str:
    if (seg.startswith("(") and seg.endswith(")")) or seg.startswith("@"):
        return ""
    m = re.fullmatch(r"\[\[?\.\.\.(\w+)\]?\]", seg)
    if m:
        return "{" + m.group(1) + "}"
    m = re.fullmatch(r"\[(\w+)\]", seg)
    if m:
        return "{" + m.group(1) + "}"
    return seg


def _next_routes(rel: str, text: str) -> list[Route]:
    parts = rel.split("/")
    out: list[Route] = []
    stem, ext = posixpath.splitext(parts[-1])
    if ext not in _TS_EXTS:
        return out
    if stem == "route" and "app" in parts[:-1]:
        i = parts.index("app")
        segs = parts[i + 1:-1]
        if any(s.startswith("_") for s in segs):
            return out
        verbs = []
        for m in _NEXT_EXPORT_RE.finditer(text):
            if m.group(1) or m.group(2):
                verbs.append(m.group(1) or m.group(2))
            elif m.group(3):
                for piece in m.group(3).split(","):
                    am = re.search(r"\bas\s+(GET|POST|PUT|PATCH|DELETE)\b|^\s*(GET|POST|PUT|PATCH|DELETE)\s*$", piece)
                    if am:
                        verbs.append(am.group(1) or am.group(2))
        path = "/" + "/".join(x for x in (_next_seg(s) for s in segs) if x)
        line_of = _Lines(text)
        for v in sorted(set(verbs)):
            if v in ("HEAD", "OPTIONS"):
                continue
            out.append(Route(method=v, path=path, file=rel, line=line_of(max(0, text.find(v))), handler=v,
                             stack="typescript", style="next"))
        return out
    if "pages" in parts[:-1]:
        i = len(parts) - 1 - parts[::-1].index("pages")
        segs = parts[i + 1:-1] + ([] if stem == "index" else [stem])
        if not segs or segs[0] != "api" or stem.startswith("_"):
            return out
        if not re.search(r"export\s+default|module\.exports", text):
            return out
        ms = set(re.findall(r"req\.method\s*===?\s*['\"](GET|POST|PUT|PATCH|DELETE)['\"]", text))
        ms |= set(re.findall(r"case\s+['\"](GET|POST|PUT|PATCH|DELETE)['\"]\s*:", text))
        path = "/" + "/".join(x for x in (_next_seg(s) for s in segs) if x)
        for v in sorted(ms) or ["ANY"]:
            out.append(Route(method=v, path=path, file=rel, line=1, handler="default",
                             stack="typescript", style="next"))
    return out


def _ts_resolve_import(rel: str, spec: str, files: Mapping[str, str]) -> Optional[str]:
    if not spec.startswith("."):
        return None
    base = posixpath.normpath(posixpath.join(posixpath.dirname(rel), spec))
    stem, ext = posixpath.splitext(base)
    cands = [base] if ext in _TS_EXTS else []
    if ext in (".js", ".mjs", ".cjs"):
        cands += [stem + e for e in (".ts", ".tsx")]
    cands += [base + e for e in _TS_EXTS] + [base + "/index" + e for e in _TS_EXTS]
    for c in cands:
        if c in files:
            return c
    return None


def _ts_resolve(files: Mapping[str, str]) -> list[Route]:
    routes: list[Route] = []
    nodes: dict[tuple[str, str], dict] = {}
    texts: dict[str, tuple[str, str]] = {}
    for rel, text in files.items():
        if not rel.endswith(_TS_EXTS) or rel.endswith(".d.ts") or ".min." in rel:
            continue
        routes.extend(_next_routes(rel, text))
        if not re.search(r"express|Router|\.use\s*\(|@Controller|koa|fastify|Hono|Elysia", text):
            continue
        masked = _ts_mask(text)
        texts[rel] = (text, masked)
        for m in _TS_VARDEF_RE.finditer(text):
            if masked[m.start()] == " ":
                continue
            pref = ""
            if m.group(3):
                pm = re.search(r"prefix\s*:\s*" + _Q + r"([^\x27\x22\x60]*)" + _Q, m.group(3))
                pref = pm.group(1) if pm else ""
            nodes[(rel, m.group(1))] = {"prefix": pref}
    if not texts:
        return routes
    imports: dict[str, dict[str, tuple[str, str]]] = {}
    default_export: dict[str, str] = {}
    for rel, (text, _masked) in texts.items():
        imp: dict[str, tuple[str, str]] = {}
        for m in _TS_IMPORT_RE.finditer(text):
            if m.group(1):
                tgt = _ts_resolve_import(rel, m.group(2), files)
                if tgt:
                    imp[m.group(1)] = (tgt, "default")
            elif m.group(3):
                tgt = _ts_resolve_import(rel, m.group(4), files)
                if tgt:
                    for piece in m.group(3).split(","):
                        pp = [x.strip() for x in piece.split(" as ")]
                        if pp[0]:
                            imp[pp[-1]] = (tgt, pp[0])
            elif m.group(5):
                tgt = _ts_resolve_import(rel, m.group(6), files)
                if tgt:
                    imp[m.group(5)] = (tgt, m.group(7) or "default")
        imports[rel] = imp
        for m in _TS_EXPORT_DEFAULT_RE.finditer(text):
            default_export[rel] = m.group(1) or m.group(2)

    def node_for(rel: str, name: str, depth: int = 0) -> Optional[tuple[str, str]]:
        if depth > 5 or not name:
            return None
        if (rel, name) in nodes:
            return (rel, name)
        if name in imports.get(rel, {}):
            tgt, attr = imports[rel][name]
            if tgt not in texts:
                return None
            if attr == "default":
                attr = default_export.get(tgt, "")
            return node_for(tgt, attr, depth + 1)
        return None

    parents: dict[tuple, list[tuple[tuple, str]]] = {}
    for rel, (text, masked) in texts.items():
        for m in _TS_USE_RE.finditer(text):
            if masked[m.start()] == " ":
                continue
            par = node_for(rel, m.group(1))
            if par is None:
                continue
            args = m.group(5)
            child = None
            inline = re.search(r"require\(\s*['\"]([^'\"]+)['\"]", args)
            if inline:
                tgt = _ts_resolve_import(rel, inline.group(1), files)
                if tgt and tgt in texts:
                    child = node_for(tgt, default_export.get(tgt, ""))
            else:
                for ident in reversed(re.findall(r"[A-Za-z_$][\w$]*", args)):
                    child = node_for(rel, ident)
                    if child:
                        break
            if child and child != par:
                parents.setdefault(child, []).append((par, m.group(4)))

    memo: dict[tuple, list[str]] = {}

    def mounts(key, stack=()):
        if key in memo:
            return memo[key]
        own = nodes[key]["prefix"]
        res = []
        for par, edge in parents.get(key, []):
            if par in stack or par == key:
                continue
            for pp in mounts(par, stack + (key,)):
                res.append(_join(_join(pp, edge), own))
        res = sorted(set(res or [own]))[:16]
        if not stack:
            memo[key] = res
        return res

    for rel, (text, masked) in texts.items():
        line_of = _Lines(text)
        for m in _TS_ROUTE_CALL_RE.finditer(text):
            if masked[m.start()] == " ":
                continue
            key = node_for(rel, m.group(1))
            path = m.group(4)
            if key is None or not (path.startswith("/") or path in ("*", "")):
                continue
            verb = m.group(2).upper()
            for pre in mounts(key):
                routes.append(Route(method="ANY" if verb == "ALL" else verb, path=_slash(_join(pre, path)),
                                    file=rel, line=line_of(m.start()), owner=m.group(1),
                                    stack="typescript", style="express"))
        for m in _TS_ROUTE_CHAIN_RE.finditer(text):
            if masked[m.start()] == " ":
                continue
            key = node_for(rel, m.group(1))
            if key is None:
                continue
            tail = masked[m.end():m.end() + 6000]
            depth, verbs, i = 0, [], 0
            while i < len(tail):
                c = tail[i]
                if c in "([{":
                    depth += 1
                elif c in ")]}":
                    depth -= 1
                    if depth < 0:
                        break
                elif c == ";" and depth == 0:
                    break
                elif c == "." and depth == 0:
                    vm = re.match(r"\.\s*(get|post|put|delete|patch|all)\s*\(", tail[i:i + 20])
                    if vm:
                        verbs.append(vm.group(1).upper())
                i += 1
            for v in verbs:
                for pre in mounts(key):
                    routes.append(Route(method="ANY" if v == "ALL" else v, path=_slash(_join(pre, m.group(3))),
                                        file=rel, line=line_of(m.start()), owner=m.group(1),
                                        stack="typescript", style="express"))
    # NestJS
    global_prefix = ""
    for rel, text in files.items():
        if not rel.endswith(_TS_EXTS) or "setGlobalPrefix" not in text:
            continue
        gm = re.search(r"\.setGlobalPrefix\s*\(\s*" + _Q + r"([^\x27\x22\x60]*)" + _Q, text)
        if gm:
            global_prefix = gm.group(1)
    for rel, (text, masked) in texts.items():
        if "@Controller" not in text:
            continue
        blocks = _Blocks(masked)
        line_of = _Lines(text)
        for cm in _NEST_CTRL_RE.finditer(text):
            if masked[cm.start()] == " ":
                continue
            prefixes = [cm.group(2) or cm.group(4) or ""]
            if cm.group(5):
                prefixes = _STR_LIT_RE.findall(cm.group(5)) or [""]
            km = re.compile(r"\bclass\s+([A-Za-z_$][\w$]*)[^{]*\{").search(masked, cm.end())
            if not km:
                continue
            bi = blocks.by_open.get(km.end() - 1, -1)
            if bi < 0:
                continue
            for vm in _NEST_VERB_RE.finditer(text, km.end(), blocks.closes[bi]):
                if masked[vm.start()] == " " or blocks.innermost(vm.start()) != bi:
                    continue
                paths = [vm.group(3) or ""]
                if vm.group(4):
                    paths = _STR_LIT_RE.findall(vm.group(4)) or [""]
                hm = re.search(r"(?:async\s+)?([A-Za-z_$][\w$]*)\s*\(", masked[vm.end():vm.end() + 800])
                verb = vm.group(1).upper()
                for pf in prefixes:
                    for p in paths:
                        routes.append(Route(method="ANY" if verb == "ALL" else verb,
                                            path=_slash(_join(_join(global_prefix, pf), p)),
                                            file=rel, line=line_of(vm.start()),
                                            handler=hm.group(1) if hm else "", owner=km.group(1),
                                            stack="typescript", style="nest"))
    return routes
