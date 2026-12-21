"""TypeScript / JavaScript endpoint -> table linkage.

Express (inline handlers, controller functions / objects / class instances,
asyncHandler(...) wrappers), Next.js route handlers + pages/api, NestJS
controllers (constructor injection, @InjectRepository) -> services (bounded
depth) -> data access:
  * Prisma: prisma.<model>.<op>(...) (schema.prisma @@map -> table)
  * TypeORM: Repository<E> / getRepository(E) / EntityManager / BaseEntity
    active record / QueryBuilder (@Entity('name') -> table)
  * Sequelize: Model.findAll / create / ... + instance save/destroy
    (define(..., {tableName}) / init(..., {tableName}) / @Table)
  * knex: knex('table') / db('table') builders
  * raw SQL literals anywhere on the path (pool.query, $queryRaw, ...)
Regex + brace-index based; never raises on bad source.
"""
from __future__ import annotations

import logging
import posixpath
import re
from dataclasses import dataclass, field
from typing import Optional

from ..routes.typescript import _TS_EXTS, _TS_MASK_RE
from ._common import MAX_DEPTH, MAX_VISITS, READ, WRITE, Access, EndpointLinks, Lines, snake, sql_tables

_log = logging.getLogger("atlas.links.typescript")

_ID = r"[A-Za-z_$][\w$]*"
_PRISMA_READ = {"findmany", "findunique", "findfirst", "finduniqueorthrow", "findfirstorthrow", "count",
                "aggregate", "groupby"}
_PRISMA_WRITE = {"create", "createmany", "createmanyandreturn", "update", "updatemany", "updatemanyandreturn",
                 "upsert", "delete", "deletemany"}
_TYPEORM_READ = {"find", "findone", "findby", "findoneby", "findandcount", "findandcountby", "findoneorfail",
                 "findonebyorfail", "findbyids", "count", "countby", "exist", "exists", "existsby", "sum", "average",
                 "minimum", "maximum", "query"}
_TYPEORM_WRITE = {"save", "insert", "update", "upsert", "delete", "remove", "softdelete", "softremove", "restore",
                  "increment", "decrement", "clear", "deleteall", "updateall", "preload"}
_QB_WRITE = {"insert", "update", "delete", "softdelete", "restore"}
_SEQ_READ = {"findall", "findone", "findbypk", "findandcountall", "count", "max", "min", "sum", "aggregate",
             "findbyid", "find"}
_SEQ_WRITE = {"create", "bulkcreate", "update", "destroy", "upsert", "increment", "decrement", "truncate",
              "findorcreate", "findcreatefind", "restore"}
_KNEX_WRITE = {"insert", "update", "del", "delete", "truncate", "upsert", "increment", "decrement", "merge"}
_KW = {"if", "for", "while", "switch", "catch", "return", "await", "new", "typeof", "function", "async", "const",
       "let", "var", "else", "throw", "yield", "in", "of", "instanceof", "delete", "void", "case", "default",
       "import", "export", "class", "extends", "super", "true", "false", "null", "undefined"}


@dataclass
class _Fn:
    name: str
    file: str
    params: dict          # name -> type text
    body: tuple           # (start, end)
    owner: Optional[str] = None     # class name


@dataclass
class _Cls:
    name: str
    file: str
    extends: str
    span: tuple
    methods: dict = field(default_factory=dict)     # name -> _Fn
    members: dict = field(default_factory=dict)     # name -> ("type", text) | ("expr", pos)
    decorators: str = ""


@dataclass
class _TFile:
    rel: str
    text: str
    masked: str
    lines: Lines
    strings: list
    imports: dict = field(default_factory=dict)     # local -> (file|None, exported name | '*' | 'default', spec)
    funcs: dict = field(default_factory=dict)       # top-level name -> _Fn
    classes: dict = field(default_factory=dict)
    objs: dict = field(default_factory=dict)        # name -> {member: _Fn | ("ref", name)}
    consts: dict = field(default_factory=dict)      # name -> (type text, expr pos)
    exports: dict = field(default_factory=dict)     # exported name -> local name


def _mask(text: str) -> tuple[str, list]:
    strings = []

    def rep(m: re.Match) -> str:
        s = m.group(0)
        if s[0] in "'\"\x60" and len(s) >= 2:
            strings.append((m.start(), m.end(), s[1:-1], s[0]))
            return s[0] + re.sub(r"[^\n]", " ", s[1:-1]) + s[-1]
        return re.sub(r"[^\n]", " ", s)
    return _TS_MASK_RE.sub(rep, text), strings


def _match(masked: str, j: int, end: int, o: str = "(", c: str = ")") -> int:
    depth = 0
    for k in range(j, min(end, len(masked))):
        ch = masked[k]
        if ch == o:
            depth += 1
        elif ch == c:
            depth -= 1
            if depth == 0:
                return k
    return min(end, len(masked))


def _split_top(s: str) -> list[str]:
    out, depth, cur = [], 0, []
    for ch in s:
        if ch in "<([{":
            depth += 1
        elif ch in ">)]}":
            depth -= 1
        if ch == "," and depth == 0:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    if "".join(cur).strip():
        out.append("".join(cur))
    return out


def _params(s: str) -> dict:
    out = {}
    for p in _split_top(s):
        p = re.sub(r"@\w+\s*\((?:[^()]|\([^()]*\))*\)\s*", "", p).strip()
        p = re.sub(r"^(?:(?:public|private|protected|readonly|override)\s+)+", "", p)
        p = p.split("=", 1)[0].strip()
        m = re.match(r"^(" + _ID + r")\s*[?!]?\s*(?::\s*(.+))?$", p, re.S)
        if m:
            out[m.group(1)] = (m.group(2) or "").strip()
    return out


def _expr_end(masked: str, pos: int) -> int:
    depth = 0
    for i in range(pos, len(masked)):
        c = masked[i]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            if depth == 0:
                return i
            depth -= 1
        elif c in ";" and depth == 0:
            return i
        elif c == "\n" and depth == 0 and i > pos and not masked[pos:i].rstrip().endswith((".", "=", "(", ",", "?", ":", "&&", "||", "+")):
            nxt = masked[i + 1:i + 200].lstrip()
            if not nxt.startswith((".", "?", ":", "&&", "||", "+", ")")):
                return i
    return len(masked)


_FN_DECL_RE = re.compile(r"(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*(" + _ID + r")?\s*(?:<[^>]*>)?\s*\(")
_CONST_RE = re.compile(r"(?:export\s+)?(?:const|let|var)\s+(" + _ID + r")\s*(?::\s*([^=;]+?))?\s*=(?![=>])\s*")
_ARROW_RE = re.compile(r"(?:async\s+)?(?:\(((?:[^()]|\([^()]*\))*)\)|(" + _ID + r"))\s*(?::\s*[^=;{]+?)?\s*=>\s*")
_CLASS_RE = re.compile(r"(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+(" + _ID + r")\s*(?:<[^{]*?>)?\s*(?:extends\s+([\w$.]+)\s*(?:<[^{]*?>)?)?\s*(?:implements\s+[^{]+)?\{")
_METHOD_RE = re.compile(r"(?:(?:public|private|protected|static|async|readonly|override|abstract|get|set)\s+)*(" + _ID + r")\s*(?:<[^()]*?>)?\s*\(((?:[^()]|\((?:[^()]|\([^()]*\))*\))*)\)\s*(?::\s*[^{;]+?)?\s*\{")
_PROP_RE = re.compile(r"(?:(?:public|private|protected|static|readonly|override|declare)\s+)*(" + _ID + r")\s*[?!]?\s*(?::\s*([^=;\n]+?))?\s*(=(?!=)|;|\n)")
_IMPORT_RE = re.compile(
    r"import\s+(?:type\s+)?(?:(" + _ID + r")\s*,?\s*)?(?:\{([^}]*)\}|\*\s+as\s+(" + _ID + r"))?\s*from\s*['\"]([^'\"]+)['\"]"
    r"|(?:const|let|var)\s+(?:(" + _ID + r")|\{([^}]*)\})\s*=\s*require\(\s*['\"]([^'\"]+)['\"]\s*\)")


class TsIndex:
    def __init__(self, files: dict):
        self.files: dict[str, _TFile] = {}
        self.all_paths = set(files)
        self.prisma_models: dict[str, str] = {}     # accessor (lowerFirst) -> table
        self.prisma_names: dict[str, str] = {}      # accessor -> Model name
        self.entities: dict[str, str] = {}          # TypeORM / sequelize-ts class -> table
        self.seq_models: dict[str, str] = {}        # sequelize model identifier -> table
        self.active_record: set = set()
        self.knex_names: set = set()
        self.prisma_names_vars: set = set()
        for rel, text in files.items():
            if rel.endswith(".prisma"):
                self._prisma(text)
        for rel, text in files.items():
            if rel.endswith(_TS_EXTS) and not rel.endswith(".d.ts") and isinstance(text, str):
                try:
                    self._scan(rel, text)
                except (RecursionError, ValueError, IndexError) as e:
                    _log.debug("atlas.links ts scan skipped %s: %s", rel, e)
                    continue
        self._resolve_imports()

    # -- data models ------------------------------------------------------
    def _prisma(self, text: str) -> None:
        for m in re.finditer(r"^\s*model\s+(\w+)\s*\{([\s\S]*?)^\s*\}", text, re.M):
            name, body = m.group(1), m.group(2)
            mm = re.search(r"@@map\(\s*(?:name\s*:\s*)?\"([^\"]+)\"", body)
            acc = name[0].lower() + name[1:]
            self.prisma_models[acc] = mm.group(1) if mm else name
            self.prisma_names[acc] = name

    def _scan(self, rel: str, text: str) -> None:
        masked, strings = _mask(text)
        f = _TFile(rel, text, masked, Lines(text), strings)
        self.files[rel] = f
        depth_at = self._depths(masked)
        # imports
        for m in _IMPORT_RE.finditer(text):
            if masked[m.start()] == " ":
                continue
            if m.group(4) is not None:
                spec = m.group(4)
                if m.group(1):
                    f.imports[m.group(1)] = (None, "default", spec)
                if m.group(2):
                    for piece in m.group(2).split(","):
                        pp = [x.strip() for x in re.split(r"\s+as\s+", piece.replace("type ", "").strip())]
                        if pp[0]:
                            f.imports[pp[-1]] = (None, pp[0], spec)
                if m.group(3):
                    f.imports[m.group(3)] = (None, "*", spec)
            else:
                spec = m.group(7)
                if m.group(5):
                    f.imports[m.group(5)] = (None, "*", spec)
                if m.group(6):
                    for piece in m.group(6).split(","):
                        pp = [x.strip() for x in piece.split(":")]
                        if pp[0]:
                            f.imports[pp[-1]] = (None, pp[0], spec)
        # classes
        for m in _CLASS_RE.finditer(masked):
            if depth_at(m.start()) != 0:
                continue
            open_ = m.end() - 1
            close = _match(masked, open_, len(masked), "{", "}")
            pre = text[max(0, m.start() - 400):m.start()]
            cut = max(pre.rfind("\n}"), pre.rfind(";\n"))
            c = _Cls(m.group(1), rel, (m.group(2) or "").split(".")[-1], (open_ + 1, close),
                     decorators=pre[cut + 2:] if cut >= 0 else pre)
            self._class_members(f, c)
            f.classes[c.name] = c
            if re.search(r"\bdefault\s+class\b", masked[m.start():m.end()]):
                f.exports["default"] = c.name
            em = re.search(r"@Entity\s*\(\s*(?:['\"]([^'\"]+)['\"]|\{[^}]*?name\s*:\s*['\"]([^'\"]+)['\"][^}]*\})?", c.decorators)
            if em:
                self.entities[c.name] = em.group(1) or em.group(2) or snake(c.name)
            tm = re.search(r"@Table\s*\(\s*(?:\{[^}]*?tableName\s*:\s*['\"]([^'\"]+)['\"][^}]*\}|['\"]([^'\"]+)['\"])?", c.decorators)
            if tm and (c.extends == "Model" or "sequelize" in text):
                self.seq_models[c.name] = tm.group(1) or tm.group(2) or c.name + ("" if c.name.endswith("s") else "s")
            if c.extends == "BaseEntity" and c.name in self.entities:
                self.active_record.add(c.name)
            if c.extends == "Model" and ("sequelize" in text) and c.name not in self.seq_models:
                im = re.search(re.escape(c.name) + r"\s*\.\s*init\s*\(", masked)
                tn = None
                if im:
                    seg = text[im.end(): _match(masked, im.end() - 1, len(masked))]
                    t2 = re.search(r"tableName\s*:\s*['\"]([^'\"]+)['\"]", seg)
                    tn = t2.group(1) if t2 else None
                self.seq_models[c.name] = tn or c.name + ("" if c.name.endswith("s") else "s")
            if c.extends in ("PrismaClient",):
                self.prisma_names_vars.add("class:" + c.name)
        # top-level functions
        for m in _FN_DECL_RE.finditer(masked):
            if depth_at(m.start()) != 0:
                continue
            p_open = m.end() - 1
            p_close = _match(masked, p_open, len(masked))
            bm = re.compile(r"\s*(?::\s*[^{]+?)?\s*\{").match(masked, p_close + 1)
            if not bm:
                continue
            b_open = bm.end() - 1
            name = m.group(1) or "default"
            fn = _Fn(name, rel, _params(masked[p_open + 1:p_close]), (b_open + 1, _match(masked, b_open, len(masked), "{", "}")))
            f.funcs[name] = fn
            if re.match(r"export\s+default", masked[m.start():m.end()]):
                f.exports["default"] = name
        # top-level consts: arrow fns, object literals, values
        for m in _CONST_RE.finditer(masked):
            if depth_at(m.start()) != 0:
                continue
            name, typ, pos = m.group(1), (m.group(2) or "").strip(), m.end()
            if re.match(r"(?:await\s+)?require\s*\(\s*['\"][^'\"]+['\"]\s*\)\s*(?:;|$|\n|\.)", masked[pos:pos + 300]) and \
                    not re.match(r"require\s*\(\s*['\"]knex['\"]\s*\)\s*\(", text[pos:pos + 300]):
                continue
            fn = self._fn_at(f, pos, name)
            if fn is not None:
                f.funcs[name] = fn
                continue
            if masked[pos:pos + 1] == "{":
                f.objs[name] = self._obj_literal(f, pos)
                continue
            f.consts[name] = (typ, pos)
            vm = masked[pos:pos + 200]
            if re.match(r"(?:await\s+)?(?:new\s+)?(?:knex|Knex|require\(\s*['\"]knex['\"]\s*\))\s*\(", text[pos:pos + 200]):
                self.knex_names.add(rel + ":" + name)
            if re.match(r"new\s+PrismaClient\b", vm):
                self.prisma_names_vars.add(rel + ":" + name)
            dm = re.match(r"(?:\w+)\.define\s*\(\s*['\"]([^'\"]+)['\"]", text[pos:pos + 300])
            if dm:
                seg_end = _match(masked, pos + text[pos:].find("("), len(masked))
                t2 = re.search(r"tableName\s*:\s*['\"]([^'\"]+)['\"]", text[pos:seg_end])
                mn = dm.group(1)
                self.seq_models[name] = t2.group(1) if t2 else mn + ("" if mn.endswith("s") else "s")
        # exports
        for m in re.finditer(r"export\s+default\s+(?!class|function|async)", masked):
            if depth_at(m.start()) != 0:
                continue
            pos = m.end()
            im = re.compile(_ID + r"\s*;?\s*$", re.M).match(masked, pos)
            if masked[pos:pos + 1] == "{":
                f.objs["default"] = self._obj_literal(f, pos)
                f.exports["default"] = "default"
            elif re.match(r"new\s+(" + _ID + ")", masked[pos:]):
                f.consts["default"] = ("", pos)
                f.exports["default"] = "default"
            elif im:
                f.exports["default"] = im.group(0).strip().rstrip(";").strip()
            else:
                fn = self._fn_at(f, pos, "default")
                if fn is not None:
                    f.funcs["default"] = fn
                    f.exports["default"] = "default"
                else:
                    f.consts["default"] = ("", pos)
                    f.exports["default"] = "default"
        for m in re.finditer(r"module\.exports\s*=\s*", masked):
            pos = m.end()
            if masked[pos:pos + 1] == "{":
                f.objs["module.exports"] = self._obj_literal(f, pos)
                f.exports["*cjs"] = "module.exports"
            else:
                im = re.compile(_ID).match(masked, pos)
                if im:
                    f.exports["default"] = im.group(0)
                    f.exports["*cjs1"] = im.group(0)
        for m in re.finditer(r"(?:module\.)?exports\.(" + _ID + r")\s*=\s*", masked):
            fn = self._fn_at(f, m.end(), m.group(1))
            if fn is not None:
                f.funcs[m.group(1)] = fn
            else:
                im = re.compile(_ID).match(masked, m.end())
                if im:
                    f.exports[m.group(1)] = im.group(0)

    @staticmethod
    def _depths(masked: str):
        import bisect
        pts, d = [], 0
        vals = []
        for m in re.finditer(r"[{}]", masked):
            d += 1 if m.group(0) == "{" else -1
            pts.append(m.start())
            vals.append(d)

        def at(pos: int) -> int:
            i = bisect.bisect_right(pts, pos) - 1
            return vals[i] if i >= 0 else 0
        return at

    def _fn_at(self, f: _TFile, pos: int, name: str, owner: Optional[str] = None) -> Optional[_Fn]:
        masked = f.masked
        # unwrap wrappers: asyncHandler(async (req, res) => {...}) / catchAsync(function ...)
        wm = re.compile(r"(" + _ID + r")\s*\(\s*(?=(?:async\s*)?(?:\(|function\b|" + _ID + r"\s*=>))").match(masked, pos)
        if wm and wm.group(1) not in ("function",) and not masked[pos:].startswith("async"):
            pos = wm.end()
        am = _ARROW_RE.match(masked, pos)
        if am:
            params = _params(am.group(1) or am.group(2) or "")
            b = am.end()
            if masked[b:b + 1] == "{":
                return _Fn(name, f.rel, params, (b + 1, _match(masked, b, len(masked), "{", "}")), owner)
            return _Fn(name, f.rel, params, (b, _expr_end(masked, b)), owner)
        fm = re.compile(r"(?:async\s+)?function\s*\*?\s*(?:" + _ID + r")?\s*\(").match(masked, pos)
        if fm:
            p_close = _match(masked, fm.end() - 1, len(masked))
            bm = re.compile(r"\s*(?::\s*[^{]+?)?\s*\{").match(masked, p_close + 1)
            if bm:
                return _Fn(name, f.rel, _params(masked[fm.end():p_close]),
                           (bm.end(), _match(masked, bm.end() - 1, len(masked), "{", "}")), owner)
        return None

    def _obj_literal(self, f: _TFile, pos: int) -> dict:
        masked = f.masked
        close = _match(masked, pos, len(masked), "{", "}")
        out = {}
        i = pos + 1
        for part in _split_top(masked[pos + 1:close]):
            start = masked.find(part, i)
            i = start + len(part) if start >= 0 else i
            p = part.strip()
            if not p:
                continue
            km = re.match(r"(?:async\s+)?(" + _ID + r")\s*\(", p)
            if km and start >= 0:
                op = masked.find("(", start)
                pc = _match(masked, op, close)
                bm = re.compile(r"\s*(?::\s*[^{]+?)?\s*\{").match(masked, pc + 1)
                if bm:
                    out[km.group(1)] = _Fn(km.group(1), f.rel, _params(masked[op + 1:pc]),
                                           (bm.end(), _match(masked, bm.end() - 1, close + 1, "{", "}")))
                continue
            km = re.match(r"(" + _ID + r")\s*:\s*", p)
            if km and start >= 0:
                vpos = masked.find(":", start) + 1
                while masked[vpos] in " \t\n":
                    vpos += 1
                fn = self._fn_at(f, vpos, km.group(1))
                if fn is not None:
                    out[km.group(1)] = fn
                else:
                    rm = re.match(r"(" + _ID + r")(?:\.(" + _ID + r"))?\s*$", p[km.end():].strip())
                    if rm:
                        out[km.group(1)] = ("ref", rm.group(0))
                continue
            sm = re.match(r"(" + _ID + r")$", p)
            if sm:
                out[sm.group(1)] = ("ref", sm.group(1))
        return out

    def _class_members(self, f: _TFile, c: _Cls) -> None:
        masked = f.masked
        b0, b1 = c.span
        # member-level positions: depth 0 relative to the class body
        rel_depth = self._depths(masked[b0:b1])
        for m in _METHOD_RE.finditer(masked, b0, b1):
            if rel_depth(m.start() - b0) != 0:
                continue
            name = m.group(1)
            if name in _KW:
                continue
            body = (m.end(), _match(masked, m.end() - 1, b1 + 1, "{", "}"))
            params = _params(m.group(2))
            if name == "constructor":
                for pm_ in re.finditer(r"(?:@\w+\s*\(((?:[^()]|\([^()]*\))*)\)\s*)?(?:public|private|protected|readonly)\s+(?:readonly\s+)?(" + _ID + r")\s*[?!]?\s*:\s*([^,)=]+(?:<[^>]*>)?)", m.group(2)):
                    c.members[pm_.group(2)] = ("type", pm_.group(3).strip(), pm_.group(1) or "")
                for am in re.finditer(r"this\.(" + _ID + r")\s*=\s*(" + _ID + r")\s*;", masked[body[0]:body[1]]):
                    if am.group(2) in params and params[am.group(2)]:
                        c.members.setdefault(am.group(1), ("type", params[am.group(2)], ""))
                    elif am.group(2) not in params:
                        pass
                for am in re.finditer(r"this\.(" + _ID + r")\s*=\s*(?!=)", masked[body[0]:body[1]]):
                    c.members.setdefault(am.group(1), ("expr", body[0] + am.end(), ""))
            c.methods.setdefault(name, _Fn(name, f.rel, params, body, c.name))
        for m in _PROP_RE.finditer(masked, b0, b1):
            if rel_depth(m.start() - b0) != 0:
                continue
            name = m.group(1)
            if name in _KW or name in c.methods:
                continue
            line_start = masked.rfind("\n", b0, m.start()) + 1
            if masked[line_start:m.start()].strip() not in ("",) and not re.match(r"^(?:@\w+\s*\((?:[^()]|\([^()]*\))*\)\s*)+$", masked[line_start:m.start()].strip()):
                continue
            pre = f.text[max(b0, line_start - 200):m.start()]
            inj = re.findall(r"@Inject\w*\s*\(((?:[^()]|\([^()]*\))*)\)", pre[pre.rfind(";") + 1:] if ";" in pre else pre)
            if m.group(3).startswith("="):
                fn = self._fn_at(f, m.end() + len(re.match(r"\s*", masked[m.end():]).group(0)), name, c.name)
                if fn is not None:
                    c.methods[name] = fn
                    continue
                c.members.setdefault(name, ("expr", m.end(), inj[-1] if inj else ""))
            elif m.group(2):
                c.members.setdefault(name, ("type", m.group(2).strip(), inj[-1] if inj else ""))

    def _resolve_imports(self) -> None:
        for f in self.files.values():
            for local, (tgt, name, spec) in list(f.imports.items()):
                f.imports[local] = (self.resolve_spec(f.rel, spec), name, spec)

    def resolve_spec(self, rel: str, spec: str) -> Optional[str]:
        if spec.startswith("."):
            base = posixpath.normpath(posixpath.join(posixpath.dirname(rel), spec))
        elif spec.startswith(("@/", "~/", "src/", "@src/", "@app/")):
            base = spec.split("/", 1)[1] if not spec.startswith("src/") else spec
        else:
            return None
        stem, ext = posixpath.splitext(base)
        cands = [base] if ext in _TS_EXTS else []
        if ext in (".js", ".mjs", ".cjs"):
            cands += [stem + e for e in (".ts", ".tsx")]
        cands += [base + e for e in _TS_EXTS] + [base + "/index" + e for e in _TS_EXTS]
        for c in cands:
            if c in self.files:
                return c
        for c in cands:
            for p in self.files:
                if p.endswith("/" + c) or p.endswith("src/" + c):
                    return p
        return None


# ---------------------------------------------------------------------------
# analysis
# ---------------------------------------------------------------------------

_CHAIN_START_RE = re.compile(r"(?<![\w$.])(new\s+)?(" + _ID + r")")
_DECL_RE = re.compile(r"(?<![\w$.])(?:const|let|var)\s+(" + _ID + r")\s*(?::\s*([^=;]+?))?\s*=(?![=>])\s*")


@dataclass
class _Seg:
    name: str
    call: bool
    args: tuple
    pos: int


class _Analyzer:
    def __init__(self, idx: TsIndex):
        self.idx = idx

    def parse_chain(self, masked: str, pos: int, end: int) -> list[_Seg]:
        segs: list[_Seg] = []
        m = re.compile(_ID).match(masked, pos)
        if not m:
            return segs
        name, i = m.group(0), m.end()
        seg_pos = pos
        while True:
            j = i
            while j < end and masked[j] in " \t\r\n":
                j += 1
            if j < end and masked[j] == "<":
                gm = re.compile(r"<[\w$<>,\s\[\]|.]*>").match(masked, j)
                if gm and masked[gm.end():gm.end() + 1] == "(":
                    j = gm.end()
            if j < end and masked[j] == "(":
                close = _match(masked, j, end)
                segs.append(_Seg(name, True, (j + 1, close), seg_pos))
                i = close + 1
                k = i
                while k < end and masked[k] in " \t\r\n":
                    k += 1
                while k < end and masked[k] == "(":          # curried call fn(a)(b)
                    k = _match(masked, k, end) + 1
                i = k
            elif j < end and masked[j] == "\x60":            # tagged template prisma.$queryRaw\x60...\x60
                close = masked.find("\x60", j + 1)
                segs.append(_Seg(name, True, (j, close + 1 if close > 0 else end), seg_pos))
                i = (close + 1) if close > 0 else end
            else:
                segs.append(_Seg(name, False, (0, 0), seg_pos))
            k = i
            while k < end and masked[k] in " \t\r\n":
                k += 1
            while k < end and masked[k] == "[":
                k = _match(masked, k, end, "[", "]") + 1
            if k < end and masked[k] == "!":
                k += 1
            if k + 1 < end and masked[k] == "?" and masked[k + 1] == ".":
                k += 1
            if k < end and masked[k] == ".":
                k += 1
                while k < end and masked[k] in " \t\r\n":
                    k += 1
                nm = re.compile(r"#?" + _ID).match(masked, k)
                if not nm:
                    return segs
                name, i, seg_pos = nm.group(0).lstrip("#"), nm.end(), k
                continue
            return segs

    def analyse(self, starts: list, res: EndpointLinks) -> None:
        work = [(fn, cls, 0, (f"{cls.name + '.' if cls else ''}{fn.name}",)) for fn, cls in starts]
        seen = set()
        visits = 0
        while work and visits < MAX_VISITS:
            fn, cls, depth, via = work.pop(0)
            key = (fn.file, fn.body)
            if key in seen:
                continue
            seen.add(key)
            visits += 1
            calls = self.body(fn, cls, res, via)
            if depth >= MAX_DEPTH:
                if calls:
                    res.note_unresolved(f"depth>{MAX_DEPTH}:{calls[0][0].name}")
                continue
            for cfn, ccls in calls:
                work.append((cfn, ccls, depth + 1, via + (f"{ccls.name + '.' if ccls else ''}{cfn.name}",)))

    # value kinds: ("prisma",) ("pmodel", acc) ("repo", E) ("qb", E) ("em",) ("ar", E) ("smodel", M) ("sinst", M)
    # ("knex",) ("kq", table) ("obj", file, cls) ("cls", file, cls) ("fn", file, fn) ("objlit", file, name) ("module", file)
    def body(self, fn: _Fn, cls: Optional[_Cls], res: EndpointLinks, via: tuple) -> list:
        return _Body(self, fn, cls, res, via).execute()

    @staticmethod
    def _first_str(f: _TFile, seg: _Seg) -> str:
        for a, _b, val, _q in f.strings:
            if seg.args[0] <= a < seg.args[1]:
                if f.masked[seg.args[0]:a].strip() == "":
                    return val.split(" ")[0].split(".")[-1]
                return ""
        return ""

    def _knex_chain(self, f: _TFile, segs: list, table: str, emit, is_decl: bool) -> None:
        wrote = False
        for seg in segs[1:]:
            ln = seg.name.lower()
            if seg.call and ln in _KNEX_WRITE:
                emit(table, WRITE, seg.pos, "knex", 1.0)
                wrote = True
            if seg.call and ln in ("join", "leftjoin", "innerjoin", "rightjoin", "leftouterjoin", "fulljoin"):
                t = self._first_str(f, seg)
                if t:
                    emit(t, READ, seg.pos, "knex", 0.95)
        if not wrote:
            emit(table, READ, segs[0].pos, "knex", 1.0)


class _Body:
    """One function body analysed for data access (state shared by the helpers)."""

    def __init__(self, an: "_Analyzer", fn: _Fn, cls: Optional[_Cls], res: EndpointLinks, via: tuple):
        self.an = an
        self.fn, self.cls, self.res, self.via = fn, cls, res, via
        self.ok = True
        self.idx = an.idx
        self.f = self.idx.files.get(self.fn.file)
        if self.f is None:
            self.ok = False
            return
        self.masked = self.f.masked
        self.b0, self.b1 = self.fn.body
        self.calls = []
        self.locals_decl = {}
        self.decl_rhs = set()
        for dm in _DECL_RE.finditer(self.masked, self.b0, self.b1):
            self.locals_decl.setdefault(dm.group(1), ((dm.group(2) or "").strip(), dm.end()))
            self.decl_rhs.add(dm.end())
        self.cache = {}
        self.evaluating = set()


    def emit(self, table: str, op: str, pos: int, source: str, conf: float = 1.0, entity: str = ""):
        if table:
            self.res.add(Access(table=table, op=op, file=self.f.rel, line=self.f.lines(pos), confidence=conf, entity=entity,
                           source=source, via=self.via))

    def type_value(self, tt: str, inj: str = "", file: Optional[_TFile] = None):
        file = file if file is not None else self.f
        tt = (tt or "").strip()
        m = re.match(r"(?:Repository|MongoRepository|TreeRepository)\s*<\s*(" + _ID + r")\s*>", tt)
        if m:
            return ("repo", m.group(1))
        if inj and re.match(r"\s*(" + _ID + r")", inj):
            e = re.match(r"\s*(" + _ID + r")", inj).group(1)
            if e in self.idx.entities and "Repository" in tt:
                return ("repo", e)
            if e in self.idx.seq_models:
                return ("smodel", e)
        m = re.match(r"typeof\s+(" + _ID + r")", tt)
        if m and m.group(1) in self.idx.seq_models:
            return ("smodel", m.group(1))
        m = re.match(r"(?:ModelStatic|ModelCtor)\s*<\s*(" + _ID + r")", tt)
        if m and m.group(1) in self.idx.seq_models:
            return ("smodel", m.group(1))
        base = re.match(r"(" + _ID + r")", tt)
        if not base:
            return None
        b = base.group(1)
        if b in ("PrismaClient", "PrismaService", "Prisma") or b.endswith("PrismaService"):
            return ("prisma",)
        if b in ("EntityManager", "DataSource", "Connection"):
            return ("em",)
        if b in ("Knex",):
            return ("knex",)
        if b in self.idx.seq_models:
            return ("sinst", b)
        if b in self.idx.entities:
            return ("ent", b)
        return self.lookup_class(file, b)

    def lookup_class(self, file: _TFile, name: str, depth: int = 0):
        if depth > 6:
            return None
        if name in file.classes:
            c = file.classes[name]
            if c.extends == "PrismaClient":
                return ("prisma",)
            return ("obj", file.rel, c)
        if name in file.imports:
            tgt, ex, _spec = file.imports[name]
            tf = self.idx.files.get(tgt) if tgt else None
            if tf:
                if ex == "default":
                    ex = tf.exports.get("default", "")
                if ex in tf.classes:
                    return self.lookup_class(tf, ex, depth + 1)
                ex2 = tf.exports.get(ex)
                if ex2:
                    return self.lookup_class(tf, ex2, depth + 1)
        return None

    def symbol(self, file: _TFile, name: str, depth: int = 0):
        """file-level symbol -> value (functions, classes, objects, consts, imports)."""
        if depth > 6:
            return None
        if file.rel + ":" + name in self.idx.prisma_names_vars:
            return ("prisma",)
        if file.rel + ":" + name in self.idx.knex_names:
            return ("knex",)
        if name in self.idx.seq_models and (name in file.consts or name in file.classes):
            return ("smodel", name)
        if name in file.funcs:
            return ("self.fn", file.rel, file.funcs[name])
        if name in file.classes:
            c = file.classes[name]
            if c.name in self.idx.active_record:
                return ("ar", c.name)
            if c.name in self.idx.seq_models:
                return ("smodel", c.name)
            if c.name in self.idx.entities:
                return ("entcls", c.name)
            return ("self.cls", file.rel, c)
        if name in file.objs:
            return ("objlit", file.rel, name)
        if name in file.consts:
            typ, pos = file.consts[name]
            if typ:
                v = self.type_value(typ, file=file)
                if v:
                    return v
            return self.eval_expr(file, pos, depth + 1)
        if name in file.imports:
            tgt, ex, spec = file.imports[name]
            if spec in ("knex",) and ex in ("*", "default", "knex"):
                return ("knexfactory",)
            if spec == "@prisma/client" and ex == "PrismaClient":
                return ("prismacls",)
            tf = self.idx.files.get(tgt) if tgt else None
            if tf is None:
                return None
            if ex == "*":
                if "*cjs" in tf.exports:
                    return ("objlit", tf.rel, "module.exports")
                if "*cjs1" in tf.exports:
                    return self.symbol(tf, tf.exports["*cjs1"], depth + 1)
                return ("module", tf.rel)
            if ex == "default":
                ex = tf.exports.get("default", "default")
                if ex == "module.exports":
                    return ("objlit", tf.rel, "module.exports")
            if ex in tf.exports and tf.exports[ex] != ex:
                return self.symbol(tf, tf.exports[ex], depth + 1)
            if "*cjs" in tf.exports and ex in tf.objs.get("module.exports", {}):
                v = tf.objs["module.exports"][ex]
                if isinstance(v, _Fn):
                    return ("self.fn", tf.rel, v)
                return self.symbol(tf, v[1], depth + 1)
            return self.symbol(tf, ex, depth + 1)
        return None

    def eval_expr(self, file: _TFile, pos: int, depth: int = 0):
        m = re.compile(r"\s*(?:await\s+)?(new\s+)?(" + _ID + r")").match(file.masked, pos)
        if not m:
            return None
        if m.group(1):
            nm = m.group(2)
            if nm == "PrismaClient":
                return ("prisma",)
            v = self.lookup_class(file, nm)
            if v:
                return v
            return None
        if file is self.f:
            segs = self.an.parse_chain(self.masked, m.start(2), self.b1 if self.b0 <= pos < self.b1 else len(self.masked))
            return self.run(segs, record=False, decl=False, file=file)
        segs = self.an.parse_chain(file.masked, m.start(2), len(file.masked))
        return self.run(segs, record=False, decl=False, file=file, depth=depth)

    def name_value(self, nm: str, file: _TFile):
        if file is self.f:
            if nm in self.cache:
                return self.cache[nm]
            if nm in self.evaluating:
                return None
            self.evaluating.add(nm)
            v = None
            if nm == "this" and self.cls is not None:
                v = ("obj", self.cls.file, self.cls)
            elif nm in self.locals_decl:
                typ, pos = self.locals_decl[nm]
                v = self.type_value(typ) if typ else None
                if v is None:
                    v = self.eval_expr(self.f, pos)
            elif nm in self.fn.params:
                v = self.type_value(self.fn.params[nm]) if self.fn.params[nm] else None
                if v is None and nm in ("prisma",):
                    v = ("prisma",)
                if v is None and nm in ("trx", "knex"):
                    v = ("knex",)
                if v is None and nm in ("manager", "em", "entityManager", "transactionalEntityManager"):
                    v = ("em",)
                if v is None and nm == "tx" and self.idx.prisma_models:
                    v = ("prisma",)
            else:
                v = self.symbol(self.f, nm)
                if v is None and nm == "prisma" and self.idx.prisma_models:
                    v = ("prisma",)
            self.evaluating.discard(nm)
            self.cache[nm] = v
            return v
        return self.symbol(file, nm)

    def member_value(self, c: _Cls, file_rel: str, name: str, depth: int = 0):
        cf = self.idx.files.get(file_rel)
        if cf is None or depth > 5:
            return None
        if name in c.members:
            kind, val, inj = c.members[name]
            if kind == "type":
                return self.type_value(val, inj, cf)
            return self.eval_expr(cf, val)
        if name in c.methods:
            return ("method", file_rel, c, c.methods[name])
        if c.extends:
            bv = self.lookup_class(cf, c.extends)
            if bv and bv[0] == "obj":
                return self.member_value(bv[2], bv[1], name, depth + 1)
        return None

    def method_of(self, c: _Cls, file_rel: str, name: str, depth: int = 0):
        if name in c.methods:
            return (c.methods[name], c)
        cf = self.idx.files.get(file_rel)
        if c.extends and cf is not None and depth < 6:
            bv = self.lookup_class(cf, c.extends)
            if bv and bv[0] == "obj":
                return self.method_of(bv[2], bv[1], name, depth + 1)
        return None

    def args_text(self, seg: _Seg, file: _TFile) -> str:
        return file.text[seg.args[0]:seg.args[1]]

    def first_ident_arg(self, seg: _Seg, file: _TFile) -> str:
        m = re.match(r"\s*(" + _ID + r")", file.masked[seg.args[0]:seg.args[1]])
        return m.group(1) if m else ""

    def run(self, segs: list, record: bool, decl: bool, file: Optional[_TFile] = None, depth: int = 0):
        file = file if file is not None else self.f
        if not segs:
            return None
        root = segs[0]
        rest = segs[1:]
        if root.call:
            cur = self.name_value(root.name, file)
            rest = segs[1:]
            cur = self.call(cur, root, record, file, None)
        else:
            cur = self.name_value(root.name, file)
        pending = None          # (table, pos, source, entity) read pending until chain end
        wrote = False
        for seg in rest:
            if cur is None:
                break
            k = cur[0]
            ln = seg.name.lower()
            if k == "prisma":
                if not seg.call:
                    acc = seg.name
                    if acc in self.idx.prisma_models:
                        cur = ("pmodel", acc)
                    elif not self.idx.prisma_models and not acc.startswith("$") and acc[:1].islower():
                        cur = ("pmodel", acc)
                    else:
                        cur = None
                else:
                    cur = None
                continue
            if k == "pmodel":
                if seg.call and record:
                    table = self.idx.prisma_models.get(cur[1], cur[1])
                    ent = self.idx.prisma_names.get(cur[1], cur[1])
                    conf = 1.0 if cur[1] in self.idx.prisma_models else 0.85
                    if ln in _PRISMA_WRITE:
                        self.emit(table, WRITE, seg.pos, "prisma", conf, ent)
                    elif ln in _PRISMA_READ:
                        self.emit(table, READ, seg.pos, "prisma", conf, ent)
                cur = None
                continue
            if k in ("repo", "ar"):
                ent = cur[1]
                table = self.idx.entities.get(ent, snake(ent))
                if seg.call:
                    if ln == "createquerybuilder":
                        cur = ("qb", ent)
                        pending = (table, seg.pos, "typeorm", ent)
                        continue
                    if record:
                        if ln in _TYPEORM_WRITE:
                            self.emit(table, WRITE, seg.pos, "typeorm", 1.0, ent)
                        elif ln in _TYPEORM_READ:
                            self.emit(table, READ, seg.pos, "typeorm", 1.0, ent)
                    cur = ("ent", ent) if ln.startswith("findone") else None
                else:
                    cur = None
                continue
            if k == "qb":
                if seg.call and ln in _QB_WRITE:
                    if record:
                        self.emit(pending[0], WRITE, seg.pos, "typeorm", 1.0, pending[3])
                    wrote = True
                    pending = None
                continue
            if k == "em":
                if seg.call:
                    if ln == "getrepository":
                        e = self.first_ident_arg(seg, file)
                        cur = ("repo", e) if e else None
                        continue
                    e = self.first_ident_arg(seg, file)
                    if record and e:
                        ev = self.name_value(e, file)
                        ent = e if e in self.idx.entities else (ev[1] if ev and ev[0] == "ent" else "")
                        if ent:
                            table = self.idx.entities.get(ent, snake(ent))
                            if ln in _TYPEORM_WRITE:
                                self.emit(table, WRITE, seg.pos, "typeorm", 0.95, ent)
                            elif ln in _TYPEORM_READ:
                                self.emit(table, READ, seg.pos, "typeorm", 0.95, ent)
                    cur = None
                elif ln == "manager":
                    cur = ("em",)
                else:
                    cur = None
                continue
            if k == "smodel":
                m_ = cur[1]
                if seg.call:
                    if record:
                        table = self.idx.seq_models.get(m_, m_)
                        if ln in _SEQ_WRITE:
                            self.emit(table, WRITE, seg.pos, "sequelize", 1.0, m_)
                            if ln.startswith("findorcreate"):
                                self.emit(table, READ, seg.pos, "sequelize", 1.0, m_)
                        elif ln in _SEQ_READ:
                            self.emit(table, READ, seg.pos, "sequelize", 1.0, m_)
                        if ln in _SEQ_READ or ln in _SEQ_WRITE:
                            at = self.args_text(seg, file)
                            for im in re.finditer(r"\binclude\s*:\s*\[?([^\]}]*)", at):
                                for nm in re.findall(r"(?:model\s*:\s*)?\b(" + _ID + r")\b", im.group(1)):
                                    if nm in self.idx.seq_models and nm != m_:
                                        self.emit(self.idx.seq_models[nm], READ, seg.pos, "sequelize", 0.9, nm)
                    cur = ("sinst", m_) if ln in ("findone", "findbypk", "create", "findorcreate", "findbyid") else None
                else:
                    cur = None
                continue
            if k == "sinst":
                if seg.call and record and ln in ("save", "update", "destroy", "increment", "decrement", "restore"):
                    self.emit(self.idx.seq_models.get(cur[1], cur[1]), WRITE, seg.pos, "sequelize", 0.95, cur[1])
                if seg.call and record and ln == "reload":
                    self.emit(self.idx.seq_models.get(cur[1], cur[1]), READ, seg.pos, "sequelize", 0.95, cur[1])
                cur = None
                continue
            if k == "ent":
                if seg.call and record and ln in ("save", "remove", "softremove", "reload"):
                    ent = cur[1]
                    if ent in self.idx.active_record:
                        self.emit(self.idx.entities.get(ent, snake(ent)), WRITE if ln != "reload" else READ, seg.pos, "typeorm", 0.95, ent)
                cur = None
                continue
            if k == "knex":
                if seg.call and ln in ("table", "from", "into", "withschema") or (seg.call and ln == "select"):
                    t = self.an._first_str(file, seg)
                    if t:
                        cur = ("kq", t)
                        pending = (t, seg.pos, "knex", "")
                    continue
                if seg.call and ln in ("transaction", "raw"):
                    cur = None
                    continue
                cur = None if seg.call else cur
                continue
            if k == "kq":
                if seg.call and ln in ("from", "into", "table"):
                    t = self.an._first_str(file, seg)
                    if t:
                        cur = ("kq", t)
                        pending = (t, seg.pos, "knex", "")
                if seg.call and ln in _KNEX_WRITE:
                    if record:
                        self.emit(cur[1], WRITE, seg.pos, "knex", 1.0)
                    wrote = True
                    pending = None
                if seg.call and ln in ("join", "leftjoin", "innerjoin", "rightjoin", "leftouterjoin", "fulljoin") and record:
                    t = self.an._first_str(file, seg)
                    if t:
                        self.emit(t.split(" ")[0], READ, seg.pos, "knex", 0.95)
                continue
            cur = self.step(cur, seg, record, file)
        if pending and record and not wrote and (not decl or len(segs) > 1 and any(s.call for s in segs[1:])):
            if cur is not None and cur[0] in ("qb", "kq") or True:
                if not (decl and cur is not None and cur[0] in ("qb", "kq") and segs[-1].pos == pending[1]):
                    self.emit(pending[0], READ, pending[1], pending[2], 1.0, pending[3])
        return cur

    def step(self, cur, seg: _Seg, record: bool, file: _TFile):
        k = cur[0]
        if k == "obj":
            c = cur[2]
            if seg.call:
                got = self.method_of(c, cur[1], seg.name)
                if got is not None:
                    self.calls.append(got)
                    return None
                v = self.member_value(c, cur[1], seg.name)
                if v and v[0] == "method":
                    self.calls.append((v[3], v[2]))
                elif record and re.search(r"service|repo|repository|dao|store|model", c.name, re.I):
                    self.res.note_unresolved(f"{c.name}.{seg.name}")
                return None
            v = self.member_value(c, cur[1], seg.name)
            if v and v[0] == "method":
                return None
            return v
        if k == "self.cls":
            c = cur[2]
            if seg.call:
                got = self.method_of(c, cur[1], seg.name)
                if got is not None:
                    self.calls.append(got)
                return None
            return None
        if k == "objlit":
            of = self.idx.files.get(cur[1])
            obj = of.objs.get(cur[2], {}) if of else {}
            v = obj.get(seg.name)
            if isinstance(v, _Fn):
                if seg.call:
                    self.calls.append((v, None))
                return None
            if isinstance(v, tuple) and v[0] == "ref" and of is not None:
                parts = v[1].split(".")
                sv = self.symbol(of, parts[0])
                if sv and len(parts) == 2:
                    sv = self.step(sv, _Seg(parts[1], seg.call, seg.args, seg.pos), record, of)
                    return sv
                if sv and sv[0] == "self.fn" and seg.call:
                    self.calls.append((sv[2], None))
                    return None
                return sv if not seg.call else None
            return None
        if k == "module":
            mf = self.idx.files.get(cur[1])
            if mf is None:
                return None
            v = self.symbol(mf, seg.name)
            if v is None:
                return None
            if seg.call:
                return self.call(v, seg, record, mf, None)
            return v
        if k == "knexfactory":
            return ("knex",) if seg.call else None
        if k in ("prismacls",):
            return None
        return None

    def call(self, v, seg: _Seg, record: bool, file: _TFile, recv):
        if v is None:
            ln = seg.name.lower()
            if ln in ("getrepository",) or ln == "getcustomrepository":
                e = self.first_ident_arg(seg, file)
                return ("repo", e) if e else None
            if ln in ("getmanager", "getconnection"):
                return ("em",)
            return None
        k = v[0]
        if k == "self.fn":
            self.calls.append((v[2], None))
            return None
        if k == "knexfactory":
            return ("knex",)
        if k == "knex":
            t = self.an._first_str(file, seg)
            return ("kq", t) if t else None
        return None

    def execute(self) -> list:
        if not self.ok:
            return []
        b0, b1, masked, f = self.b0, self.b1, self.masked, self.f
        # main pass
        pos = b0
        while pos < b1:
            mm = _CHAIN_START_RE.search(masked, pos, b1)
            if not mm:
                break
            nm = mm.group(2)
            if mm.group(1) or (nm in _KW and nm != "this"):
                pos = mm.end()
                continue
            segs = self.an.parse_chain(masked, mm.start(2), b1)
            if segs and (len(segs) > 1 or segs[0].call):
                is_decl = mm.start() in self.decl_rhs
                # knex query started at root call: db('users')...
                if segs[0].call:
                    rv = self.name_value(segs[0].name, f)
                    if rv is not None and rv[0] == "knex":
                        t = self.an._first_str(f, segs[0])
                        if t:
                            self.an._knex_chain(f, segs, t, self.emit, is_decl)
                            pos = segs[0].pos + len(segs[0].name)
                            continue
                self.run(segs, record=True, decl=is_decl)
                pos = segs[0].pos + len(segs[0].name)
            else:
                pos = mm.end()
        # raw SQL anywhere in the body
        for a, _b, val, q in f.strings:
            if b0 <= a < b1 and len(val) >= 12:
                sql = re.sub(r"\$\{[^}]*\}", "x", val) if q == "\x60" else val
                for table, op in sql_tables(sql):
                    self.res.add(Access(table=table, op=op, file=f.rel, line=f.lines(a), confidence=0.95,
                                   entity="", source="sql", via=self.via))
        return self.calls



# ---------------------------------------------------------------------------
# routes -> handlers
# ---------------------------------------------------------------------------

def resolve(files: dict, routes: list, out: dict) -> None:
    ts_routes = [(i, r) for i, r in enumerate(routes) if r.stack == "typescript"]
    if not ts_routes:
        return
    idx = TsIndex(files)
    an = _Analyzer(idx)
    for i, r in ts_routes:
        res = EndpointLinks()
        try:
            starts = _handlers(idx, an, r)
            if not starts:
                res.reason = "handler not found"
            else:
                an.analyse(starts, res)
        except (RecursionError, ValueError, IndexError, KeyError, AttributeError, TypeError) as e:
            _log.debug("atlas.links ts analysis failed %s %s: %s", r.method, r.path, e)
            res.reason = f"analysis error: {type(e).__name__}"
        out[i] = res.finish()


def _handlers(idx: TsIndex, an: _Analyzer, r) -> list:
    f = idx.files.get(r.file)
    if f is None:
        return []
    if r.style == "nest":
        c = f.classes.get(r.owner)
        if c and r.handler in c.methods:
            return [(c.methods[r.handler], c)]
        return []
    if r.style == "next":
        fn = f.funcs.get(r.handler) or f.funcs.get(f.exports.get(r.handler, ""), None)
        if fn is None and r.handler == "default":
            d = f.exports.get("default")
            fn = f.funcs.get(d) if d else None
        if fn is None:
            m = re.search(r"export\s+(?:const|let)\s+" + re.escape(r.handler) + r"\s*=\s*", f.masked)
            if m:
                fn = idx._fn_at(f, m.end(), r.handler)
        return [(fn, None)] if fn else []
    # express-style: locate the route call on r.line and take its LAST argument
    if r.line - 2 >= len(f.lines.nl):
        return []
    ls = 0 if r.line <= 1 else f.lines.nl[r.line - 2] + 1
    verb = r.method.lower() if r.method != "ANY" else "(?:all|use)"
    m = re.compile(r"\.\s*" + verb + r"\s*\(").search(f.masked, ls)
    if not m:
        return []
    close = _match(f.masked, m.end() - 1, len(f.masked))
    args = _split_top(f.masked[m.end():close])
    if not args:
        return []
    last = args[-1]
    lpos = f.masked.rfind(last, m.end(), close + 1)
    fn = idx._fn_at(f, lpos + (len(last) - len(last.lstrip())), "<handler>")
    if fn is not None:
        return [(fn, None)]
    ref = last.strip()
    wm = re.match(r"(" + _ID + r")\s*\(\s*([\w$.]+)\s*\)$", ref)          # asyncHandler(ctrl.list)
    if wm:
        ref = wm.group(2)
    parts = ref.split(".")
    if not re.match(r"^" + _ID + r"$", parts[0]):
        return []
    # plain reference (not invoked in the route): resolve symbol -> function
    return _resolve_ref(idx, an, f, parts)


def _resolve_ref(idx: TsIndex, an: _Analyzer, f: _TFile, parts: list) -> list:
    # tiny symbol walk mirroring the analyzer's resolution (imports / objects / instances / classes)
    def sym(file: _TFile, name: str, depth: int = 0):
        if depth > 6:
            return None
        if name in file.funcs:
            return ("fn", file.funcs[name], None)
        if name in file.objs:
            return ("obj", file, name)
        if name in file.classes:
            return ("cls", file, file.classes[name])
        if name in file.consts and name not in file.imports:
            _t, pos = file.consts[name]
            nm = re.compile(r"\s*new\s+(" + _ID + r")").match(file.masked, pos)
            if nm:
                v = sym(file, nm.group(1), depth + 1)
                if v and v[0] == "cls":
                    return ("inst", v[1], v[2])
            im = re.compile(r"\s*(" + _ID + r")\s*;").match(file.masked, pos)
            if im:
                return sym(file, im.group(1), depth + 1)
            return None
        if name in file.imports:
            tgt, ex, _spec = file.imports[name]
            tf = idx.files.get(tgt) if tgt else None
            if tf is None:
                return None
            if ex == "*":
                if "*cjs" in tf.exports:
                    return ("obj", tf, "module.exports")
                if "*cjs1" in tf.exports:
                    return sym(tf, tf.exports["*cjs1"], depth + 1)
                return ("mod", tf, None)
            if ex == "default":
                ex = tf.exports.get("default", "default")
                if ex == "module.exports":
                    return ("obj", tf, "module.exports")
            if ex in tf.exports and tf.exports[ex] != ex:
                return sym(tf, tf.exports[ex], depth + 1)
            if "*cjs" in tf.exports and ex in tf.objs.get("module.exports", {}):
                v = tf.objs["module.exports"][ex]
                return ("fn", v, None) if isinstance(v, _Fn) else sym(tf, v[1], depth + 1)
            return sym(tf, ex, depth + 1)
        return None

    v = sym(f, parts[0])
    for p in parts[1:]:
        if v is None:
            return []
        if v[0] == "obj":
            m = v[1].objs.get(v[2], {}).get(p)
            if isinstance(m, _Fn):
                v = ("fn", m, None)
            elif isinstance(m, tuple):
                v = sym(v[1], m[1].split(".")[0])
            else:
                return []
        elif v[0] in ("inst", "cls"):
            c = v[2]
            fn = c.methods.get(p)
            v = ("fn", fn, c) if fn else None
        elif v[0] == "mod":
            v = sym(v[1], p)
        else:
            return []
    if v and v[0] == "fn" and v[1] is not None:
        return [(v[1], v[2])]
    return []


__all__ = ["resolve", "TsIndex"]
