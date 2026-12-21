"""C# / ASP.NET Core route resolution: attribute routes (class + action,
inherited from base controllers, partial classes, const templates), conventional
+ area routes, minimal APIs (MapGet/MapGroup/MapMethods)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Mapping, Optional

from ._common import _VERB_SET, Route, _blank, _Blocks, _join, _Lines

# ---------------------------------------------------------------------------
# C# / ASP.NET Core
# ---------------------------------------------------------------------------

_CS_MASK_RE = re.compile(
    r'"""[\s\S]*?"""'                     # raw string literal (C# 11)
    r'|//[^\n]*'                          # line comment (incl. /// docs)
    r'|/\*[\s\S]*?\*/'                    # block comment
    r'|\$?@\$?"(?:[^"]|"")*"'             # verbatim / interpolated verbatim
    r'|\$?"(?:\\.|[^"\\\n])*"'            # regular / interpolated
    r"|'(?:\\.|[^'\\\n])'"                # char literal
)
_CS_STR_RE = re.compile(r'\$?@\$?"((?:[^"]|"")*)"|\$?"((?:\\.|[^"\\\n])*)"')
_CS_TYPE_RE = re.compile(
    r"(?<![\w.])((?:(?:public|private|protected|internal|static|sealed|abstract|partial|new|unsafe|file|readonly)\s+)*)"
    r"\b(class|record|struct|interface)\s+(?:class\s+|struct\s+)?([A-Za-z_]\w*)"
)
_CS_METHOD_RE = re.compile(
    r"(?m)^[ \t]*(?:\[[^\n]*?\][ \t]*)*((?:(?:public|private|protected|internal|static|virtual|override|async|sealed|new|abstract|extern|unsafe|partial)[ \t]+)+)"
    r"(?:[\w<>\[\],\.\?: \t]|\([^()\n]*\))+?[ \t]+([A-Za-z_]\w*)[ \t]*(?:<[^<>()\n]*(?:<[^<>()\n]*>[^<>()\n]*)*>)?[ \t]*\("
)
_CS_CONST_RE = re.compile(r'\bconst\s+string\s+([A-Za-z_]\w*)\s*=\s*"((?:\\.|[^"\\\n])*)"\s*;')
_CS_MAP_RE = re.compile(
    r"\.\s*Map(Get|Post|Put|Delete|Patch|Methods|Group|ControllerRoute|AreaControllerRoute|Route|"
    r"DefaultControllerRoute|Fallback)\s*(?:<[^<>()]*>)?\s*\("
)
_CS_NOT_METHODS = {"if", "for", "foreach", "while", "switch", "catch", "using", "lock", "return", "throw",
                   "new", "this", "base", "nameof", "typeof", "sizeof", "default", "when", "get", "set"}
_CS_CONTROLLER_BASES = {"Controller", "ControllerBase"}


@dataclass
class _CsAttr:
    name: str
    args: str      # raw original text inside the parens ('' when none)


@dataclass
class _CsMethod:
    name: str
    line: int
    attrs: list
    public: bool
    file: str


@dataclass
class _CsClass:
    name: str
    file: str
    line: int
    bases: list
    attrs: list
    abstract: bool
    kind: str
    methods: list = field(default_factory=list)


def _cs_split_top(s: str, masked: str, sep: str = ",") -> list[tuple[str, str]]:
    """Split s at top-level sep, using the masked twin for structure."""
    out, depth, start = [], 0, 0
    for i, ch in enumerate(masked):
        if ch in "([{<":
            depth += 1
        elif ch in ")]}>":
            depth -= 1
        elif ch == sep and depth == 0:
            out.append((s[start:i], masked[start:i]))
            start = i + 1
    out.append((s[start:], masked[start:]))
    return out


def _cs_parse_attr_block(orig: str, masked: str) -> list[_CsAttr]:
    """orig/masked = the text INSIDE one [...] attribute block."""
    head = masked.split("(", 1)[0]
    if ":" in head:
        tgt = head.split(":", 1)[0].strip()
        if tgt in ("assembly", "module"):
            return []
        if tgt in ("return", "type", "method", "field", "property", "param", "typevar", "event"):
            off = masked.index(":") + 1
            orig, masked = orig[off:], masked[off:]
    attrs = []
    for o, m in _cs_split_top(orig, masked):
        mm = re.match(r"\s*([A-Za-z_][\w\.]*)\s*(\(([\s\S]*)\))?\s*$", m)
        if not mm:
            continue
        name = mm.group(1).rsplit(".", 1)[-1]
        if name.endswith("Attribute") and name != "Attribute":
            name = name[: -len("Attribute")]
        args = o[mm.start(3):mm.end(3)] if mm.group(2) else ""
        attrs.append(_CsAttr(name=name, args=args))
    return attrs


def _cs_attrs_before(text: str, masked: str, pos: int) -> list[_CsAttr]:
    """Attribute blocks immediately preceding pos (comments are masked away)."""
    out: list[_CsAttr] = []
    i = pos - 1
    while True:
        while i >= 0 and masked[i].isspace():
            i -= 1
        if i < 0 or masked[i] != "]":
            break
        depth, j = 0, i
        while j >= 0:
            c = masked[j]
            if c == "]":
                depth += 1
            elif c == "[":
                depth -= 1
                if depth == 0:
                    break
            j -= 1
        if j < 0:
            break
        k = j - 1
        while k >= 0 and masked[k] in " \t":
            k -= 1
        # indexer / array type ('x[0]', 'int[] y') - not an attribute block
        if k >= 0 and (masked[k].isalnum() or masked[k] in "_>)?"):
            break
        out[:0] = _cs_parse_attr_block(text[j + 1:i], masked[j + 1:i])
        i = j - 1
    return out


def _cs_strings(args: str) -> list[str]:
    out = []
    for m in _CS_STR_RE.finditer(args or ""):
        if m.group(1) is not None:
            out.append(m.group(1).replace('""', '"'))
        else:
            out.append(m.group(2))
    return out


def _cs_template(args: str, consts: Mapping[str, str]) -> Optional[str]:
    """Route template from attribute args: first positional string literal, or
    template: / Template = ; a const-string reference (or a +-concatenation of
    literals/consts) resolves through the repo const map. None = no template."""
    if not args or not args.strip():
        return None
    masked = _CS_MASK_RE.sub(_blank, args)
    for o, m in _cs_split_top(args, masked):
        nm = re.match(r"\s*([A-Za-z_]\w*)\s*(:|=)(?!=)\s*([\s\S]*)$", m)
        if nm:
            if nm.group(1).lower() == "template":
                ss = _cs_strings(o[nm.start(3):])
                return ss[0] if ss else None
            continue
        pieces = [p.strip() for p, _ in _cs_split_top(o, m, "+")]
        vals = []
        for piece in pieces:
            ss = _cs_strings(piece)
            if ss:
                vals.append(ss[0])
                continue
            ident = re.sub(r"^nameof\((.*)\)$", r"\1", piece).rsplit(".", 1)[-1]
            if re.fullmatch(r"[A-Za-z_]\w*", ident or "") and ident in consts:
                vals.append(consts[ident])
                continue
            return None
        return "".join(vals) if vals else None
    return None


def _cs_base_name(b: str) -> str:
    b = re.sub(r"<[\s\S]*$", "", b.strip())
    return b.rsplit(".", 1)[-1].strip()


def _cs_scan_file(rel: str, text: str, consts: dict, classes: dict, conv: list, minimal: list) -> None:
    masked = _CS_MASK_RE.sub(_blank, text)
    blocks = _Blocks(masked)
    line_of = _Lines(text)
    for m in _CS_CONST_RE.finditer(text):
        if masked[m.start()] != " ":
            consts.setdefault(m.group(1), m.group(2))
    by_block: dict[int, _CsClass] = {}
    for m in _CS_TYPE_RE.finditer(masked):
        kind, name = m.group(2), m.group(3)
        k, depth = m.end(), 0
        while k < len(masked):
            c = masked[k]
            if c in "(<[":
                depth += 1
            elif c in ")>]":
                depth -= 1
            elif c in "{;" and depth <= 0:
                break
            k += 1
        if k >= len(masked) or masked[k] != "{":
            continue
        header = masked[m.end():k]
        hb = re.sub(r"\bwhere\b[\s\S]*$", "", header)
        hb = re.sub(r"^\s*<[^{]*?>", "", hb)
        hb = re.sub(r"^\s*\([^)]*\)", "", hb)
        bases: list[str] = []
        if ":" in hb:
            base_str = hb.split(":", 1)[1]
            bases = [_cs_base_name(b) for b, _ in _cs_split_top(base_str, base_str) if b.strip()]
        cls = _CsClass(
            name=name, file=rel, line=line_of(m.start(3)), bases=bases,
            attrs=_cs_attrs_before(text, masked, m.start()),
            abstract="abstract" in (m.group(1) or ""), kind=kind,
        )
        bi = blocks.by_open.get(k, -1)
        if bi >= 0:
            by_block[bi] = cls
        classes.setdefault(name, []).append(cls)
    if by_block:
        for mm in _CS_METHOD_RE.finditer(masked):
            name = mm.group(2)
            if name in _CS_NOT_METHODS:
                continue
            pos = mm.start(1)
            owner = by_block.get(blocks.innermost(pos))
            if owner is None or owner.name == name:
                continue
            mods = mm.group(1)
            owner.methods.append(_CsMethod(
                name=name, line=line_of(mm.start(2)),
                attrs=_cs_attrs_before(text, masked, pos),
                public="public" in mods and "static" not in mods and "abstract" not in mods,
                file=rel,
            ))
    # Minimal APIs + conventional route registrations.
    groups: dict[str, str] = {}
    for m in _CS_MAP_RE.finditer(masked):
        kind = m.group(1)
        args_open = m.end() - 1
        depth, k = 0, args_open
        while k < len(masked):
            if masked[k] == "(":
                depth += 1
            elif masked[k] == ")":
                depth -= 1
                if depth == 0:
                    break
            k += 1
        args = text[args_open + 1:k]
        lits = _cs_strings(args)
        if kind in ("ControllerRoute", "Route", "AreaControllerRoute"):
            named = re.search(r'pattern\s*:\s*\$?@?"((?:[^"\\]|\\.)*)"', args)
            if named:
                pat = named.group(1)
            elif kind == "AreaControllerRoute":
                pat = lits[2] if len(lits) > 2 else None
            else:
                pat = lits[1] if len(lits) > 1 else None
            area = None
            if kind == "AreaControllerRoute":
                am = re.search(r'areaName\s*:\s*"([^"]*)"', args)
                area = am.group(1) if am else (lits[1] if len(lits) > 1 else None)
            if pat is not None:
                conv.append((pat, area))
            continue
        if kind == "DefaultControllerRoute":
            conv.append(("{controller=Home}/{action=Index}/{id?}", None))
            continue
        if kind == "Fallback":
            continue
        rp = _cs_receiver_prefix(masked, text, m.start(), groups, consts)
        first_arg = _cs_split_top(args, masked[args_open + 1:k])[0][0]
        first = _cs_template(first_arg, consts)
        if first is None:
            continue
        if kind == "Group":
            tail = masked[max(0, m.start() - 300):m.start()]
            av = re.search(r"([A-Za-z_]\w*)\s*=\s*[\w\.\s]*$", tail)
            if av:
                groups[av.group(1)] = _join(rp, first)
            continue
        if kind == "Methods":
            verbs = [s.upper() for s in lits[1:] if s.upper() in _VERB_SET] or ["ANY"]
        else:
            verbs = [kind.upper()]
        hm = re.search(r",\s*([A-Za-z_][\w\.]*)\s*$", args)
        handler = hm.group(1).rsplit(".", 1)[-1] if hm else ""
        for v in verbs:
            minimal.append(Route(method=v, path=_join(rp, first), file=rel,
                                 line=line_of(m.start()), handler=handler,
                                 stack="csharp", style="minimal"))


def _cs_receiver_prefix(masked: str, text: str, dot_pos: int, groups: dict, consts: dict, depth: int = 0) -> str:
    if depth > 8:
        return ""
    i = dot_pos - 1
    while i >= 0 and masked[i].isspace():
        i -= 1
    if i >= 0 and masked[i] == ")":
        d, j = 0, i
        while j >= 0:
            if masked[j] == ")":
                d += 1
            elif masked[j] == "(":
                d -= 1
                if d == 0:
                    break
            j -= 1
        lo = max(0, j - 80)
        head = masked[lo:j]
        gm = re.search(r"\.\s*MapGroup\s*$", head)
        if gm:
            inner = _cs_template(text[j + 1:i], consts)
            return _join(_cs_receiver_prefix(masked, text, lo + gm.start(), groups, consts, depth + 1), inner or "")
        hm = re.search(r"\.\s*[A-Za-z_]\w*\s*(?:<[^<>]*>)?\s*$", head)
        if hm:
            return _cs_receiver_prefix(masked, text, lo + hm.start(), groups, consts, depth + 1)
        return ""
    m = re.search(r"([A-Za-z_]\w*)$", masked[max(0, i - 80):i + 1])
    return groups.get(m.group(1), "") if m else ""


def _cs_is_controller(cls: _CsClass, classes: dict, seen: Optional[set] = None) -> bool:
    if cls.kind != "class":
        return False
    names = {a.name for a in cls.attrs}
    if "NonController" in names:
        return False
    if cls.name.endswith("Controller") and cls.name not in _CS_CONTROLLER_BASES:
        return True
    if "ApiController" in names or "Controller" in names:
        return True
    seen = seen if seen is not None else set()
    for b in cls.bases:
        if b in _CS_CONTROLLER_BASES:
            return True
        if b in seen:
            continue
        seen.add(b)
        for bc in classes.get(b, []):
            if _cs_is_controller(bc, classes, seen):
                return True
    return False


def _cs_class_chain(name: str, classes: dict) -> list[list[_CsClass]]:
    """[partials of cls, partials of its repo-defined base, ...]."""
    chain, seen, cur = [], set(), name
    while cur and cur not in seen and cur in classes:
        seen.add(cur)
        parts = [p for p in classes[cur] if p.kind == "class"]
        if not parts:
            break
        chain.append(parts)
        nxt = None
        for p in parts:
            for b in p.bases:
                if b in classes and any(c.kind == "class" for c in classes[b]):
                    nxt = b
                    break
            if nxt:
                break
        cur = nxt
    return chain


def _cs_attr_vals(attrs: list, name: str) -> list[_CsAttr]:
    return [a for a in attrs if a.name == name]


def _cs_tokens(path: str, ctrl: str, action: str, area: str) -> str:
    out = re.sub(r"\[controller\]", ctrl, path, flags=re.IGNORECASE)
    out = re.sub(r"\[action\]", action, out, flags=re.IGNORECASE)
    if area:
        out = re.sub(r"\[area\]", area, out, flags=re.IGNORECASE)
    return out


def _cs_conventional_path(pat: str, ctrl: str, action: str, area: str) -> Optional[str]:
    segs = []
    for seg in pat.strip("/").split("/"):
        mm = re.fullmatch(r"\{(\w+)(?::[^=?}]*)?(?:=[^}?]*)?\??\}", seg)
        if mm:
            n = mm.group(1).lower()
            if n == "controller":
                segs.append(ctrl)
                continue
            if n == "action":
                segs.append(action)
                continue
            if n == "area":
                if not area:
                    return None
                segs.append(area)
                continue
        segs.append(seg)
    return "/".join(segs)


def _cs_resolve(classes: dict, conv: list, consts: dict) -> list[Route]:
    routes: list[Route] = []
    for name, parts in classes.items():
        cparts = [p for p in parts if p.kind == "class"]
        if not cparts or not any(_cs_is_controller(p, classes) for p in cparts):
            continue
        if any(p.abstract for p in cparts):
            continue
        chain = _cs_class_chain(name, classes)
        ctrl = name[: -len("Controller")] if name.endswith("Controller") and name != "Controller" else name
        ctrl_tok = ctrl.lower()
        cls_templates: list[str] = []
        area = ""
        for lvl in chain:     # own [Route]/[Area] first, else nearest base (Inherited=true)
            lvl_attrs = [a for p in lvl for a in p.attrs]
            if not area:
                for a in _cs_attr_vals(lvl_attrs, "Area"):
                    area = _cs_template(a.args, consts) or ""
                    break
            if not cls_templates:
                for a in _cs_attr_vals(lvl_attrs, "Route"):
                    t = _cs_template(a.args, consts)
                    if t is not None:
                        cls_templates.append(t)
        area_tok = area.lower()
        seen_names: set[str] = set()
        methods: list[_CsMethod] = []
        for lvl in chain:     # own actions first; inherited ones unless overridden
            lvl_names = set()
            for p in lvl:
                for mth in p.methods:
                    if mth.name in seen_names:
                        continue
                    methods.append(mth)
                    lvl_names.add(mth.name)
            seen_names |= lvl_names
        for mth in methods:
            anames = {a.name for a in mth.attrs}
            if "NonAction" in anames or not mth.public:
                continue
            action_tok = mth.name[:-5] if mth.name.endswith("Async") and len(mth.name) > 5 else mth.name
            for a in _cs_attr_vals(mth.attrs, "ActionName"):
                action_tok = _cs_template(a.args, consts) or action_tok
            action_tok = action_tok.lower()
            http: list[tuple[str, Optional[str]]] = []
            for a in mth.attrs:
                hm = re.fullmatch(r"Http(Get|Post|Put|Delete|Patch|Options|Head)", a.name)
                if hm:
                    http.append((hm.group(1).upper(), _cs_template(a.args, consts)))
                elif a.name == "AcceptVerbs":
                    vs = [s.upper() for s in _cs_strings(a.args) if s.upper() in _VERB_SET]
                    rm = re.search(r'Route\s*=\s*"([^"]*)"', a.args)
                    for v in vs or ["ANY"]:
                        http.append((v, rm.group(1) if rm else None))
            m_routes = [t for t in (_cs_template(a.args, consts) for a in _cs_attr_vals(mth.attrs, "Route")) if t is not None]
            verbs = sorted({v for v, _ in http}) or ["ANY"]
            pairs: list[tuple[str, str, bool]] = []   # (verb, template, attribute-routed)
            for v, t in http:
                if t is not None:
                    pairs.append((v, t, True))
            for t in m_routes:
                for v in verbs:
                    pairs.append((v, t, True))
            if not pairs:
                attr_routed = bool(cls_templates)
                pairs = [(v, "", attr_routed) for v in verbs]
            for v, t, attr_routed in pairs:
                if attr_routed:
                    if t.startswith("/") or t.startswith("~/"):
                        full = [t.lstrip("~").lstrip("/")]
                    elif cls_templates:
                        full = [_join(c, t) for c in cls_templates]
                    else:
                        full = [t]
                    for f in full:
                        f = _cs_tokens(f, ctrl_tok, action_tok, area_tok).strip("/")
                        routes.append(Route(method=v, path=f, file=mth.file, line=mth.line, handler=mth.name,
                                            owner=name, stack="csharp", style="attribute"))
                else:
                    for pat, parea in conv:
                        if parea and parea.lower() != area_tok:
                            continue
                        if area_tok and not parea and "{area" not in pat:
                            continue
                        p = _cs_conventional_path(pat, ctrl_tok, action_tok, area_tok)
                        if p is None:
                            continue
                        routes.append(Route(method=v, path=p, file=mth.file, line=mth.line, handler=mth.name,
                                            owner=name, stack="csharp", style="conventional"))
    return routes
