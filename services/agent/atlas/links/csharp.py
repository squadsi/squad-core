"""C# endpoint -> table linkage.

Controller action / minimal-API handler -> DI services (ctor / primary-ctor /
[FromServices] injection, interface -> implementation, DI registrations,
generic repositories with type-parameter substitution, base classes, MediatR
Send -> IRequestHandler.Handle) -> data access:
  * EF Core: DbSet<T> properties (context.Users), Set<T>(), LINQ chains,
    Include/ThenInclude navigations, Add/Update/Remove/Attach/Entry, tracked
    entity mutation + SaveChanges, ExecuteUpdate/ExecuteDelete
  * raw SQL anywhere on the path (Dapper Query/Execute, FromSqlRaw,
    ExecuteSqlRaw, SqlCommand, const string sql = ...)
Entity -> table: [Table("x")] > fluent ToTable("x") > DbSet property name > class name.
Regex + brace-index based (no Roslyn); never raises on bad source.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from dataclasses import replace as dc_replace
from typing import Optional

from ._common import (
    MAX_DEPTH,
    MAX_VISITS,
    READ,
    WRITE,
    Access,
    EndpointLinks,
    Lines,
    op_from_method_name,
    sql_tables,
)

_log = logging.getLogger("atlas.links.csharp")

_MASK_RE = re.compile(
    r'"""[\s\S]*?"""'
    r'|//[^\n]*'
    r'|/\*[\s\S]*?\*/'
    r'|\$?@\$?"(?:[^"]|"")*"'
    r'|\$?"(?:\\.|[^"\\\n])*"'
    r"|'(?:\\.|[^'\\\n])'"
)
_GEN = r"(?:<(?:[^<>;{}]|<(?:[^<>;{}]|<[^<>;{}]*>)*>)*>)"
_TYPE = r"(?:[A-Za-z_][\w.]*\s*" + _GEN + r"?(?:\[\s*\])*\??)"
_MODS = r"(?:(?:public|private|protected|internal|static|abstract|sealed|partial|readonly|virtual|override|async|new|unsafe|extern|required|volatile|const|file)\s+)*"
_TYPE_DECL_RE = re.compile(
    r"\b(class|interface|record(?:\s+class|\s+struct)?|struct)\s+([A-Za-z_]\w*)\s*(" + _GEN + r")?\s*(\((?:[^()]|\([^()]*\))*\))?\s*(?::\s*([^{;]+?))?\s*\{")
_METHOD_RE = re.compile(
    _MODS + r"(?P<ret>" + _TYPE + r")\s+(?P<name>[A-Za-z_]\w*)\s*(?P<gen>" + _GEN + r")?\s*"
    r"\((?P<params>(?:[^()]|\((?:[^()]|\([^()]*\))*\))*)\)\s*(?:where\s[^{;=]*?)?(?P<open>\{|=>)")
_FIELD_RE = re.compile(
    _MODS + r"(?P<type>" + _TYPE + r")\s+(?P<name>[A-Za-z_]\w*)\s*(?P<tail>;|=(?!>)|\{\s*(?:get|set|init|private|protected|internal|public)\b|=>)")
_KW = {"return", "new", "await", "else", "throw", "yield", "using", "var", "if", "while", "for", "foreach",
       "switch", "case", "lock", "get", "set", "init", "base", "this", "typeof", "nameof", "default", "in",
       "out", "ref", "is", "as", "operator", "implicit", "explicit", "event", "delegate", "params", "static",
       "public", "private", "protected", "internal", "class", "interface", "struct", "record", "namespace",
       "catch", "finally", "try", "do", "goto", "sizeof", "checked", "unchecked", "fixed", "when", "where"}
_DBCTX_BASE_RE = re.compile(r"DbContext\b")
_EF_WRITE = {"add", "addasync", "addrange", "addrangeasync", "update", "updaterange", "remove", "removerange",
             "attach", "attachrange", "executeupdate", "executeupdateasync", "executedelete", "executedeleteasync",
             "bulkinsert", "bulkinsertasync", "bulkupdate", "bulkupdateasync", "bulkdelete", "bulkdeleteasync",
             "bulkinsertorupdate", "bulkinsertorupdateasync", "upsert", "upsertasync"}
_EF_MATERIALIZE_ONE = {"first", "firstordefault", "single", "singleordefault", "last", "lastordefault", "find",
                       "firstasync", "firstordefaultasync", "singleasync", "singleordefaultasync", "lastasync",
                       "lastordefaultasync", "findasync", "elementat", "elementatordefault"}
_EF_QUERY_STATE = {"dbset", "iqueryable", "iorderedqueryable", "iincludablequeryable", "queryable"}
_SAVE_NAMES = {"savechanges", "savechangesasync", "save", "saveasync", "commit", "commitasync", "complete",
               "completeasync", "savechangesandcommit"}
# framework / plumbing types whose calls never reach the database
_NOISE_TYPES = re.compile(
    r"^(?:I?Logger|ILoggerFactory|IMapper|Mapper|IConfiguration|IOptions|IOptionsSnapshot|IOptionsMonitor|"
    r"IHttpContextAccessor|HttpContext|IWebHostEnvironment|IHostEnvironment|IHostingEnvironment|IMemoryCache|"
    r"IDistributedCache|IHttpClientFactory|HttpClient|IStringLocalizer|IEmailSender|IHubContext|"
    r"UserManager|SignInManager|RoleManager|ITokenService|IJwtService|IPasswordHasher|string|int|long|bool|"
    r"Guid|DateTime|decimal|double|float|object|Task|CancellationToken|IFormFile|List|IList|IEnumerable|"
    r"Dictionary|IDictionary|ClaimsPrincipal|ModelStateDictionary|IServiceProvider|IServiceScopeFactory)$")
# DbSets ASP.NET Identity contexts inherit: property -> (generic arg index, default entity, table)
_IDENTITY_SETS = {
    "Users": (0, "IdentityUser", "AspNetUsers"), "Roles": (1, "IdentityRole", "AspNetRoles"),
    "UserRoles": (99, "IdentityUserRole", "AspNetUserRoles"), "UserClaims": (99, "IdentityUserClaim", "AspNetUserClaims"),
    "UserLogins": (99, "IdentityUserLogin", "AspNetUserLogins"), "UserTokens": (99, "IdentityUserToken", "AspNetUserTokens"),
    "RoleClaims": (99, "IdentityRoleClaim", "AspNetRoleClaims"),
}
_DATAISH = re.compile(r"(?:Repository|Repo|Service|Store|Dao|Context|UnitOfWork|Uow|Query|Queries|Command|"
                      r"Handler|Manager|Provider|Mediator|Sender|Db|Data)\b", re.IGNORECASE)


# ---------------------------------------------------------------------------
# type refs
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class T:
    name: str
    args: tuple = ()

    def __str__(self) -> str:
        return self.name + (("<" + ",".join(str(a) for a in self.args) + ">") if self.args else "")


def _split_top(s: str, sep: str = ",") -> list[str]:
    out, depth, cur = [], 0, []
    for ch in s:
        if ch in "<([{":
            depth += 1
        elif ch in ">)]}":
            depth -= 1
        if ch == sep and depth == 0:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    if "".join(cur).strip():
        out.append("".join(cur))
    return out


def parse_type(s: str) -> Optional[T]:
    s = (s or "").strip().rstrip("?").strip()
    if not s:
        return None
    s = re.sub(r"\[\s*\]$", "", s).strip()
    if s.startswith("(") or s.startswith("global::"):
        s = s.replace("global::", "")
        if s.startswith("("):
            return None
    i = s.find("<")
    if i < 0:
        nm = s.rsplit(".", 1)[-1].strip()
        return T(nm) if re.match(r"^[A-Za-z_]\w*$", nm) else None
    nm = s[:i].rsplit(".", 1)[-1].strip()
    inner = s[i + 1: s.rfind(">")] if ">" in s else s[i + 1:]
    args = tuple(a for a in (parse_type(x) for x in _split_top(inner)) if a is not None)
    return T(nm, args) if re.match(r"^[A-Za-z_]\w*$", nm) else None


def _unwrap_task(t: Optional[T]) -> Optional[T]:
    while t is not None and t.name in ("Task", "ValueTask", "ActionResult", "Nullable", "IAsyncEnumerable") and t.args:
        t = t.args[0]
    return t


def _subst(t: Optional[T], sub: dict) -> Optional[T]:
    if t is None:
        return None
    if not t.args and t.name in sub:
        return sub[t.name]
    if t.args:
        return T(t.name, tuple(_subst(a, sub) or a for a in t.args))
    return t


# ---------------------------------------------------------------------------
# index
# ---------------------------------------------------------------------------

@dataclass
class _Method:
    name: str
    ret: Optional[T]
    params: dict
    file: str
    body: tuple          # (start, end) in file text
    owner: "_Type"
    generic_params: tuple = ()


@dataclass
class _Type:
    name: str
    kind: str
    file: str
    line: int
    gparams: tuple
    bases: list
    members: dict = field(default_factory=dict)      # name -> T
    methods: dict = field(default_factory=dict)      # name -> [_Method]
    consts: dict = field(default_factory=dict)       # name -> str literal
    attrs_text: str = ""
    span: tuple = (0, 0)


@dataclass
class _File:
    rel: str
    text: str
    masked: str
    strings: list        # [(start, end, value)]
    lines: Lines


def _mask(text: str) -> tuple[str, list]:
    strings = []

    def rep(m: re.Match) -> str:
        s = m.group(0)
        if s.startswith("//") or s.startswith("/*"):
            return re.sub(r"[^\n]", " ", s)
        if s.startswith("'"):
            return "'" + " " * (len(s) - 2) + "'"
        q = s.index('"')
        if s.startswith('"""'):
            val = s[3:-3]
        else:
            val = s[q + 1:-1]
            if "@" in s[:q]:
                val = val.replace('""', '"')
        strings.append((m.start(), m.end(), val, s[:q]))
        body = re.sub(r"[^\n]", " ", s[q + 1:-1])
        return s[:q + 1] + body + '"'
    return _MASK_RE.sub(rep, text), strings


class _Blocks:
    def __init__(self, masked: str):
        self.opens, self.closes, self.parent = [], [], []
        stack: list[int] = []
        for m in re.finditer(r"[{}]", masked):
            if m.group(0) == "{":
                idx = len(self.opens)
                self.opens.append(m.start())
                self.closes.append(len(masked))
                self.parent.append(stack[-1] if stack else -1)
                stack.append(idx)
            elif stack:
                self.closes[stack.pop()] = m.start()
        self.by_open = {o: i for i, o in enumerate(self.opens)}

    def innermost(self, pos: int) -> int:
        import bisect
        i = bisect.bisect_left(self.opens, pos) - 1
        while i >= 0 and self.closes[i] < pos:
            i = self.parent[i]
        return i


def _parse_params(s: str) -> dict:
    out = {}
    for p in _split_top(s):
        p = re.sub(r"\[[^\]]*\]", " ", p)
        p = p.split("=", 1)[0].strip()
        p = re.sub(r"^(?:this|ref|out|in|params|scoped|readonly)\s+", "", p)
        m = re.match(r"^(.*\S)\s+([A-Za-z_]\w*)$", p)
        if m:
            t = parse_type(m.group(1))
            if t:
                out[m.group(2)] = t
    return out


def _expr_end(masked: str, pos: int) -> int:
    depth = 0
    i = pos
    n = len(masked)
    while i < n:
        c = masked[i]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            if depth == 0:
                return i
            depth -= 1
        elif c == ";" and depth == 0:
            return i
        i += 1
    return n


class CsIndex:
    def __init__(self, files: dict):
        self.files: dict[str, _File] = {}
        self.types: dict[str, list[_Type]] = {}
        self.impls: dict[str, list[_Type]] = {}
        self.registrations: dict[str, set] = {}
        self.entity_table: dict[str, str] = {}
        self.dbset_name: dict[str, str] = {}
        self.entities: set = set()
        self.contexts: set = set()
        for rel, text in files.items():
            if not rel.endswith(".cs") or not isinstance(text, str):
                continue
            try:
                self._scan(rel, text)
            except (RecursionError, ValueError, IndexError) as e:
                _log.debug("atlas.links cs scan skipped %s: %s", rel, e)
                continue
        self._post()

    # -- scanning ---------------------------------------------------------
    def _scan(self, rel: str, text: str) -> None:
        masked, strings = _mask(text)
        f = _File(rel, text, masked, strings, Lines(text))
        self.files[rel] = f
        blocks = _Blocks(masked)
        for m in _TYPE_DECL_RE.finditer(masked):
            kind, name = m.group(1).split()[0], m.group(2)
            bi = blocks.by_open.get(m.end() - 1)
            if bi is None:
                continue
            gparams = tuple(x.strip() for x in _split_top((m.group(3) or "<>")[1:-1]) if x.strip())
            bases_s = (m.group(5) or "")
            bases_s = re.split(r"\bwhere\b", bases_s)[0]
            bases = [b for b in (parse_type(x) for x in _split_top(bases_s)) if b]
            pre = text[max(0, m.start() - 600):m.start()]
            attrs_text = pre[pre.rfind("}") + 1:] if "}" in pre else pre
            ty = _Type(name, kind, rel, f.lines(m.start()), gparams, bases, attrs_text=attrs_text,
                       span=(m.end(), blocks.closes[bi]))
            if m.group(4):                       # primary constructor / record params
                ty.members.update(_parse_params(m.group(4)[1:-1]))
            body_start, body_end = m.end(), blocks.closes[bi]
            self._members(f, blocks, bi, body_start, body_end, ty)
            self.types.setdefault(name, []).append(ty)

    def _members(self, f: _File, blocks: _Blocks, bi: int, start: int, end: int, ty: _Type) -> None:
        masked = f.masked
        for m in _METHOD_RE.finditer(masked, start, end):
            if blocks.innermost(m.start("name")) != bi:
                continue
            name = m.group("name")
            ret_s = m.group("ret")
            if ret_s in _KW or name in _KW or ret_s.split(".")[-1] in ("return", "new", "await"):
                continue
            params = _parse_params(m.group("params"))
            if m.group("open") == "{":
                obi = blocks.by_open.get(m.end() - 1)
                if obi is None:
                    continue
                body = (m.end(), blocks.closes[obi])
            else:
                body = (m.end(), _expr_end(masked, m.end()))
            gp = tuple(x.strip() for x in _split_top((m.group("gen") or "<>")[1:-1]) if x.strip())
            ty.methods.setdefault(name, []).append(
                _Method(name, parse_type(ret_s), params, f.rel, body, ty, gp))
        # constructors (params become injectable members when assigned / used)
        for m in re.finditer(r"\b" + re.escape(ty.name) + r"\s*\(((?:[^()]|\([^()]*\))*)\)\s*(?::\s*(?:base|this)\s*\((?:[^()]|\([^()]*\))*\))?\s*\{", masked[start:end]):
            pos = start + m.start()
            if blocks.innermost(pos) != bi:
                continue
            params = _parse_params(m.group(1))
            obi = blocks.by_open.get(start + m.end() - 1)
            if obi is None:
                continue
            body = masked[start + m.end(): blocks.closes[obi]]
            for am in re.finditer(r"(?:this\.)?([A-Za-z_]\w*)\s*=\s*([A-Za-z_]\w*)\s*(?:\?\?[^;]*)?;", body):
                if am.group(2) in params and am.group(1) not in ty.members:
                    ty.members[am.group(1)] = params[am.group(2)]
            ty.methods.setdefault(".ctor", []).append(
                _Method(".ctor", None, params, f.rel, (start + m.end(), blocks.closes[obi]), ty))
        for m in _FIELD_RE.finditer(masked, start, end):
            if blocks.innermost(m.start("name")) != bi:
                continue
            tn = m.group("type")
            if tn in _KW or m.group("name") in _KW or tn.split(".")[-1] in ("return", "new", "await"):
                continue
            t = parse_type(tn)
            if t is None:
                continue
            ty.members.setdefault(m.group("name"), t)
            if "const" in masked[max(start, m.start() - 1):m.start("type")] or m.group("tail").startswith("="):
                if t.name.lower() == "string" and m.group("tail").startswith("="):
                    vend = _expr_end(masked, m.end())
                    vals = [s[2] for s in f.strings if m.end() <= s[0] < vend]
                    if vals:
                        ty.consts[m.group("name")] = " ".join(vals)

    def _post(self) -> None:
        for name, tys in self.types.items():
            for ty in tys:
                for b in ty.bases:
                    if b.name != name:
                        self.impls.setdefault(b.name, []).append(ty)
        # DbContexts + DbSet<T>
        for name in list(self.types):
            if self._is_context(name):
                self.contexts.add(name)
        for name in self.contexts:
            for ty in self.types.get(name, []):
                for mname, t in ty.members.items():
                    if t.name in ("DbSet", "IDbSet") and t.args:
                        e = t.args[0].name
                        self.entities.add(e)
                        self.dbset_name.setdefault(e, mname)
        # interfaces of contexts expose DbSet too (IAppDbContext)
        for tys in self.types.values():
            for ty in tys:
                for mname, t in ty.members.items():
                    if t.name in ("DbSet", "IDbSet") and t.args:
                        self.entities.add(t.args[0].name)
                        self.dbset_name.setdefault(t.args[0].name, mname)
        # [Table("x")] + fluent ToTable("x") + IEntityTypeConfiguration<T>
        for name, tys in self.types.items():
            for ty in tys:
                tm = re.search(r"\[\s*(?:[\w.]*\.)?Table(?:Attribute)?\s*\(\s*(?:Name\s*=\s*)?@?\"([^\"]+)\"", ty.attrs_text)
                if tm and ty.kind in ("class", "record"):
                    self.entity_table[name] = tm.group(1).split(".")[-1].strip("[]")
                    self.entities.add(name)
                for b in ty.bases:
                    if b.name == "IEntityTypeConfiguration" and b.args:
                        f = self.files.get(ty.file)
                        if f:
                            m2 = re.search(r"\.ToTable\s*\(\s*@?\"([^\"]+)\"", f.text[ty.span[0]:ty.span[1]])
                            if m2:
                                self.entity_table.setdefault(b.args[0].name, m2.group(1))
                                self.entities.add(b.args[0].name)
        for f in self.files.values():
            if "ToTable" not in f.text or "Entity<" not in f.text:
                continue
            starts = [m for m in re.finditer(r"\bEntity\s*<\s*([A-Za-z_][\w.]*)\s*>", f.text)]
            for i, m in enumerate(starts):
                end = starts[i + 1].start() if i + 1 < len(starts) else min(len(f.text), m.end() + 4000)
                seg = f.text[m.end():end]
                t2 = re.search(r"\.ToTable\s*\(\s*@?\"([^\"]+)\"", seg)
                ent = m.group(1).split(".")[-1]
                if t2:
                    self.entity_table.setdefault(ent, t2.group(1))
                self.entities.add(ent)
        # DI registrations: AddScoped<IFoo, Foo>() / AddScoped(typeof(IRepo<>), typeof(Repo<>))
        for f in self.files.values():
            if "Add" not in f.text:
                continue
            for m in re.finditer(r"\.(?:Add|TryAdd)(?:Scoped|Transient|Singleton)\s*<\s*([A-Za-z_][\w.]*)\s*(?:<[^<>]*>)?\s*,\s*([A-Za-z_][\w.]*)", f.masked):
                self.registrations.setdefault(m.group(1).split(".")[-1], set()).add(m.group(2).split(".")[-1])
            for m in re.finditer(r"\.(?:Add|TryAdd)(?:Scoped|Transient|Singleton)\s*\(\s*typeof\s*\(\s*([A-Za-z_][\w.]*)\s*<[^)]*\)\s*,\s*typeof\s*\(\s*([A-Za-z_][\w.]*)", f.masked):
                self.registrations.setdefault(m.group(1).split(".")[-1], set()).add(m.group(2).split(".")[-1])

    def _is_context(self, name: str, seen=None) -> bool:
        seen = seen or set()
        if name in seen:
            return False
        seen.add(name)
        for ty in self.types.get(name, []):
            for b in ty.bases:
                if _DBCTX_BASE_RE.search(b.name) and b.name not in self.types:
                    return True
                if b.name in self.types and self._is_context(b.name, seen):
                    return True
            if any(t.name in ("DbSet", "IDbSet") for t in ty.members.values()) and ty.kind in ("class", "interface"):
                return True
        return False

    # -- lookups ----------------------------------------------------------
    def table_of(self, entity: str) -> str:
        return self.entity_table.get(entity) or self.dbset_name.get(entity) or entity

    def is_entity(self, name: str) -> bool:
        return name in self.entities

    def class_chain(self, t: T, sub: dict, depth: int = 0) -> list[tuple[_Type, dict]]:
        """t's declarations (partials) + base classes, each with generic substitution."""
        out = []
        if depth > 6:
            return out
        for ty in self.types.get(t.name, []):
            s = dict(sub)
            for i, gp in enumerate(ty.gparams):
                if i < len(t.args):
                    s[gp] = _subst(t.args[i], sub) or t.args[i]
            out.append((ty, s))
            for b in ty.bases:
                if b.name in self.types and b.name != t.name:
                    out.extend(self.class_chain(_subst(b, s) or b, s, depth + 1))
        return out

    def member_type(self, t: T, name: str, sub: dict) -> Optional[T]:
        for ty, s in self.class_chain(t, sub):
            if name in ty.members:
                return _subst(ty.members[name], s)
        if name in _IDENTITY_SETS and t.name in self.contexts:
            for ty, s in self.class_chain(t, sub):
                for b in ty.bases:
                    if b.name.startswith(("IdentityDbContext", "IdentityUserContext", "ApiAuthorizationDbContext")):
                        idx_arg, default, table = _IDENTITY_SETS[name]
                        ent = b.args[idx_arg].name if len(b.args) > idx_arg else default
                        self.entities.add(ent)
                        self.entity_table.setdefault(ent, table)
                        return T("DbSet", (T(ent),))
        return None

    def implementations(self, t: T) -> list[T]:
        """Concrete types for an interface/abstract type (with generic args mapped)."""
        out: list[T] = []
        regs = self.registrations.get(t.name)
        cands = self.impls.get(t.name, [])
        if regs:
            reg_c = [c for c in cands if c.name in regs]
            if reg_c:
                cands = reg_c
        seen = set()
        for c in cands:
            if c.kind == "interface" or c.name in seen:
                continue
            seen.add(c.name)
            args = []
            base = next((b for b in c.bases if b.name == t.name), None)
            m: dict = {}
            if base is not None:
                for i, ba in enumerate(base.args):
                    if i < len(t.args) and not ba.args and ba.name in c.gparams:
                        m[ba.name] = t.args[i]
            for gp in c.gparams:
                args.append(m.get(gp, T(gp)))
            out.append(T(c.name, tuple(args)))
        return out

    def methods_of(self, t: T, name: str, sub: dict) -> list[tuple[_Method, dict]]:
        res = []
        for ty, s in self.class_chain(t, sub):
            for m in ty.methods.get(name, []):
                if ty.kind == "interface" and m.body[1] - m.body[0] < 2:
                    continue
                res.append((m, s))
        return res


# ---------------------------------------------------------------------------
# body analysis
# ---------------------------------------------------------------------------

_CHAIN_START_RE = re.compile(r"(?<![\w.$@])(?:await\s+)?(new\s+)?([A-Za-z_]\w*)")
_DECL_RE = re.compile(r"(?<![\w.])(?:(?:using|await\s+using|const)\s+)?(var|" + _TYPE + r")\s+([A-Za-z_]\w*)\s*=(?![=>])\s*")
_FOREACH_RE = re.compile(r"\bforeach\s*\(\s*(?:var|" + _TYPE + r")\s+([A-Za-z_]\w*)\s+in\s+")
_ASSIGN_PROP_RE = re.compile(r"(?<![\w.])([A-Za-z_]\w*)\s*\.\s*[A-Za-z_]\w*\s*(?:[+\-*/|&]?=)(?![=>])")


@dataclass
class _Seg:
    name: str
    call: bool
    gargs: tuple
    args: tuple          # (start, end) inside parens, file offsets
    pos: int


class _Q:
    """Query state: an EF query over entity E (DbSet / IQueryable chain)."""
    __slots__ = ("entity", "projected", "nav")

    def __init__(self, entity: str, projected: bool = False, nav: str = ""):
        self.entity = entity
        self.projected = projected
        self.nav = nav            # last Include()d navigation type (for ThenInclude)


class _Analyzer:
    def __init__(self, idx: CsIndex):
        self.idx = idx
        self._memo: dict = {}

    # -- chain parsing ----------------------------------------------------
    def _parse_chain(self, masked: str, pos: int, end: int) -> tuple[list[_Seg], int]:
        segs: list[_Seg] = []
        i = pos
        m = re.compile(r"[A-Za-z_]\w*").match(masked, i)
        if not m:
            return segs, i
        name, i = m.group(0), m.end()
        while True:
            j = i
            while j < end and masked[j] in " \t\r\n":
                j += 1
            gargs: tuple = ()
            if j < end and masked[j] == "<":
                gm = re.compile(_GEN).match(masked, j)
                if gm:
                    k = gm.end()
                    while k < end and masked[k] in " \t\r\n":
                        k += 1
                    if k < end and masked[k] == "(":
                        gargs = tuple(x for x in (parse_type(a) for a in _split_top(gm.group(0)[1:-1])) if x)
                        j = k
            if j < end and masked[j] == "(":
                close = self._match(masked, j, end)
                segs.append(_Seg(name, True, gargs, (j + 1, close), pos if not segs else i))
                i = close + 1
            else:
                segs.append(_Seg(name, False, (), (0, 0), pos if not segs else i))
                i = j if j > i else i
            k = i
            while k < end and masked[k] in " \t\r\n":
                k += 1
            while k < end and masked[k] == "[":
                k = self._match(masked, k, end, "[", "]") + 1
            if k < end and masked[k] == "!":
                k += 1
            if k + 1 < end and masked[k] == "?" and masked[k + 1] == ".":
                k += 1
            if k < end and masked[k] == ".":
                k += 1
                while k < end and masked[k] in " \t\r\n":
                    k += 1
                nm = re.compile(r"[A-Za-z_]\w*").match(masked, k)
                if not nm:
                    return segs, k
                name, i = nm.group(0), nm.end()
                continue
            return segs, i

    @staticmethod
    def _match(masked: str, j: int, end: int, o: str = "(", c: str = ")") -> int:
        depth = 0
        for k in range(j, end):
            ch = masked[k]
            if ch == o:
                depth += 1
            elif ch == c:
                depth -= 1
                if depth == 0:
                    return k
        return end

    # -- per-endpoint driver ----------------------------------------------
    def analyse(self, start_methods: list[tuple[_Method, dict]], res: EndpointLinks, handler: str) -> None:
        work = [(m, s, 0, (f"{m.owner.name}.{m.name}",)) for m, s in start_methods]
        seen = set()
        visits = 0
        while work and visits < MAX_VISITS:
            m, sub, depth, via = work.pop(0)
            key = (m.file, m.body, tuple(sorted((k, str(v)) for k, v in sub.items())))
            if key in seen:
                continue
            seen.add(key)
            visits += 1
            cached = self._memo.get(key)
            if cached is None:
                # a method body's accesses / calls do not depend on the endpoint:
                # analyse once per (method, generic substitution), replay with via
                tmp = EndpointLinks()
                got = self._body(m, sub, tmp, ())
                cached = (list(tmp.accesses), list(tmp.unresolved), got)
                self._memo[key] = cached
            for a in cached[0]:
                res.add(dc_replace(a, via=via))
            for u in cached[1]:
                res.note_unresolved(u)
            calls = cached[2]
            if depth >= MAX_DEPTH:
                if calls:
                    res.note_unresolved(f"depth>{MAX_DEPTH}:{calls[0][0].name}")
                continue
            for cm, cs in calls:
                work.append((cm, cs, depth + 1, via + (f"{cm.owner.name}.{cm.name}",)))

    def _body(self, meth: _Method, sub: dict, res: EndpointLinks, via: tuple) -> list:
        idx = self.idx
        f = idx.files.get(meth.file)
        if f is None:
            return []
        b0, b1 = meth.body
        masked = f.masked
        owner_t = T(meth.owner.name, tuple(T(g) for g in meth.owner.gparams))
        owner_t = _subst(owner_t, sub) or owner_t
        locals_decl: dict[str, tuple] = {}
        decl_rhs: set = set()
        for dm in _DECL_RE.finditer(masked, b0, b1):
            tn, vn = dm.group(1), dm.group(2)
            if vn in _KW or tn in ("return", "else", "new", "await", "throw", "case", "in", "out", "is", "as"):
                continue
            locals_decl.setdefault(vn, (tn, dm.end()))
            decl_rhs.add(dm.end())
        foreach_src: dict[str, int] = {}
        for fm in _FOREACH_RE.finditer(masked, b0, b1):
            foreach_src.setdefault(fm.group(1), fm.end())
        calls: list = []
        cache: dict[str, object] = {}
        evaluating: set = set()
        saves = [False]
        tracked: dict[str, str] = {}     # local -> entity bound from a query

        def type_of_name(name: str):
            if name in cache:
                return cache[name]
            if name in evaluating:
                return None
            evaluating.add(name)
            r = None
            if name in locals_decl:
                tn, epos = locals_decl[name]
                if tn != "var":
                    r = _subst(parse_type(tn), sub)
                    if r is not None and r.name in ("IQueryable", "DbSet", "IOrderedQueryable") and r.args and idx.is_entity(r.args[0].name):
                        r = _Q(r.args[0].name)
                else:
                    r = eval_at(epos, record=False)
                if isinstance(r, _Q) and not r.projected and _is_materialized_one(masked, epos if name in locals_decl else 0, b1):
                    tracked[name] = r.entity
            elif name in foreach_src:
                r = eval_at(foreach_src[name], record=False)
                if isinstance(r, _Q):
                    tracked[name] = r.entity
                    r = T(r.entity)
                elif isinstance(r, T) and r.args:
                    r = r.args[0]
            elif name in meth.params:
                r = _subst(meth.params[name], sub)
            else:
                mt = idx.member_type(owner_t, name, sub)
                if mt is not None:
                    r = mt
                elif name in idx.types:
                    r = ("static", T(name))
            evaluating.discard(name)
            cache[name] = r
            return r

        def eval_at(pos: int, record: bool):
            mm = _CHAIN_START_RE.match(masked, pos)
            if not mm:
                return None
            if mm.group(1):           # new T(...)
                tm = re.compile(_TYPE).match(masked, mm.start(2))
                return _subst(parse_type(tm.group(0)), sub) if tm else None
            segs, _ = self._parse_chain(masked, mm.start(2), b1)
            return run_chain(segs, record=record, decl_rhs=False)

        def run_chain(segs: list[_Seg], record: bool, decl_rhs: bool):
            if not segs:
                return None
            root = segs[0]
            cur: object
            rest = segs[1:]
            if root.name in ("this", "base"):
                cur = owner_t
            elif root.call:
                # bare call -> method on this class (or static helper / Set<T>())
                cur = owner_t
                rest = segs
            else:
                cur = type_of_name(root.name)
            if cur is None:
                return None
            q_evidence = None
            if isinstance(cur, T) and cur.args and (cur.name in ("DbSet", "IDbSet") or (
                    cur.name in ("IQueryable", "IOrderedQueryable") and idx.is_entity(cur.args[0].name))):
                cur = _Q(cur.args[0].name)
                q_evidence = root.pos
            had_call_after_q = False
            for si, seg in enumerate(rest):
                if isinstance(cur, tuple) and cur and cur[0] == "static":
                    cur = cur[1]
                if isinstance(cur, _Q):
                    lname = seg.name.lower()
                    if seg.call:
                        had_call_after_q = True
                        if lname in _EF_WRITE:
                            if record:
                                emit(cur.entity, WRITE, seg.pos, "ef", 1.0)
                                q_evidence = "done"
                            cur = _Q(cur.entity, True)
                            continue
                        if lname in ("include", "theninclude"):
                            on = cur.nav if (lname == "theninclude" and cur.nav) else cur.entity
                            got = self._include(f, seg, on, sub, emit if record else None)
                            cur.nav = got or ""
                            continue
                        if lname in ("fromsqlraw", "fromsqlinterpolated", "fromsql", "sqlquery", "sqlqueryraw"):
                            if record:
                                self._sql_in_args(f, seg, res, via, meth)
                            continue
                        if lname in ("select", "selectmany", "groupby", "count", "countasync", "any", "anyasync",
                                     "sum", "sumasync", "max", "min", "average", "longcount", "all", "allasync",
                                     "maxasync", "minasync", "averageasync"):
                            cur = _Q(cur.entity, True)
                            continue
                        if lname in _EF_MATERIALIZE_ONE or lname.startswith("tolist") or lname.startswith("toarray"):
                            cur = _Q(cur.entity, cur.projected)
                            continue
                        continue
                    # property on a query (e.g. .Local) -> keep
                    continue
                if isinstance(cur, T):
                    if seg.call:
                        cur = call_on(cur, seg, record)
                    else:
                        mt = idx.member_type(cur, seg.name, sub)
                        if mt is None:
                            cur = None
                        elif mt.name in ("DbSet", "IDbSet") and mt.args:
                            cur = _Q(mt.args[0].name)
                            q_evidence = seg.pos
                        elif mt.name in ("IQueryable", "IOrderedQueryable") and mt.args and idx.is_entity(mt.args[0].name):
                            cur = _Q(mt.args[0].name)
                            q_evidence = seg.pos
                        else:
                            cur = mt
                    if isinstance(cur, _Q) and q_evidence is None:
                        q_evidence = seg.pos
                    if cur is None:
                        return None
                    continue
                return None
            if isinstance(cur, _Q) and record and q_evidence not in (None, "done"):
                if had_call_after_q or not decl_rhs:
                    emit(cur.entity, READ, q_evidence if isinstance(q_evidence, int) else segs[0].pos, "ef", 1.0)
            return cur

        def call_on(t: T, seg: _Seg, record: bool):
            lname = seg.name.lower()
            # EF context-level API
            if t.name in idx.contexts or t.name in ("DbContext",) or _DBCTX_BASE_RE.search(t.name):
                if lname == "set" and seg.gargs:
                    e = _subst(seg.gargs[0], sub) or seg.gargs[0]
                    return _Q(e.name)
                if lname in ("add", "addasync", "update", "remove", "attach", "addrange", "addrangeasync",
                             "removerange", "updaterange", "entry"):
                    if record:
                        for e in self._arg_entities(f, seg, type_of_name, sub):
                            emit(e, WRITE, seg.pos, "ef", 0.95)
                    return None
                if lname in _SAVE_NAMES:
                    saves[0] = True
                    return None
            if t.name == "DatabaseFacade" or seg.name in ("ExecuteSqlRaw", "ExecuteSqlRawAsync", "ExecuteSqlInterpolated",
                                                            "ExecuteSqlInterpolatedAsync", "ExecuteSql", "ExecuteSqlAsync",
                                                            "SqlQuery", "SqlQueryRaw"):
                return None    # literals handled by the body-wide SQL scan
            if lname in _SAVE_NAMES:
                saves[0] = True
            # MediatR
            if lname in ("send", "publish") and re.search(r"Mediator|Sender|Bus", t.name, re.IGNORECASE):
                for rt in self._arg_types(f, seg, type_of_name, sub):
                    hs = self._mediatr_handlers(rt)
                    for hm, hs_sub in hs:
                        calls.append((hm, hs_sub))
                    if not hs and record:
                        res.note_unresolved(f"{t.name}.{seg.name}({rt.name})")
                return None
            cands = idx.methods_of(t, seg.name, sub)
            impl_types: list[T] = []
            if not cands:
                for it in idx.implementations(t):
                    got = idx.methods_of(it, seg.name, sub)
                    if got:
                        impl_types.append(it)
                        cands.extend(got)
            if cands:
                ret = None
                for cm, cs in cands:
                    if cm.body[1] - cm.body[0] > 1:
                        calls.append((cm, cs))
                    if ret is None and cm.ret is not None:
                        ret = _unwrap_task(_subst(cm.ret, cs))
                if ret is not None:
                    if ret.name in ("IQueryable", "DbSet", "IOrderedQueryable") and ret.args and idx.is_entity(ret.args[0].name):
                        return _Q(ret.args[0].name)
                    return ret
                return None
            # generic repository heuristic: Repo<Entity>.Method() with no visible body
            ent = self._repo_entity(t, sub)
            if ent and record:
                op = op_from_method_name(seg.name)
                if op:
                    emit(ent, op, seg.pos, "repo", 0.8)
                    return T(ent)
            if record and not _NOISE_TYPES.match(t.name) and t.name not in idx.contexts:
                if t.name in idx.types or _DATAISH.search(t.name):
                    if t.name not in idx.types or idx.types[t.name][0].kind == "interface":
                        res.note_unresolved(f"{t.name}.{seg.name}")
            return None

        def emit(entity: str, op: str, pos: int, source: str, conf: float):
            if not entity:
                return
            res.add(Access(table=idx.table_of(entity), op=op, file=f.rel, line=f.lines(pos), confidence=conf,
                           entity=entity, source=source, via=via))

        # main pass over chains in the body
        pos = b0
        while pos < b1:
            mm = _CHAIN_START_RE.search(masked, pos, b1)
            if not mm:
                break
            if mm.group(1):
                pos = mm.end()
                continue
            name = mm.group(2)
            if name in _KW and name not in ("this", "base"):
                pos = mm.end()
                continue
            segs, nxt = self._parse_chain(masked, mm.start(2), b1)
            if segs and (len(segs) > 1 or segs[0].call):
                is_rhs = mm.start() in decl_rhs
                run_chain(segs, record=True, decl_rhs=is_rhs)
                # keep scanning INSIDE call args (nested chains, lambdas)
                pos = segs[0].pos + len(segs[0].name)
            else:
                pos = max(nxt, mm.end())
        # tracked-entity mutation + SaveChanges -> write
        if saves[0] or re.search(r"\bSaveChanges(?:Async)?\s*\(", masked[b0:b1]):
            for am in _ASSIGN_PROP_RE.finditer(masked, b0, b1):
                v = am.group(1)
                if v not in tracked and v in locals_decl:
                    type_of_name(v)
                if v in tracked:
                    emit(tracked[v], WRITE, am.start(), "ef", 0.9)
        # raw SQL anywhere in the body (Dapper, ADO.NET, FromSqlRaw, ExecuteSqlRaw)
        self._sql_in_span(f, b0, b1, res, via, owner_t, sub)
        return calls

    # -- helpers ----------------------------------------------------------
    def _include(self, f: _File, seg: _Seg, entity: str, sub: dict, emit) -> str:
        txt = f.masked[seg.args[0]:seg.args[1]]
        m = re.search(r"([A-Za-z_]\w*)\s*=>\s*\1\s*\.\s*([A-Za-z_]\w*)", txt)
        names = []
        if m:
            names = [m.group(2)]
        else:
            s = " ".join(v for a, b, v, _ in f.strings if seg.args[0] <= a < seg.args[1])
            names = [x for x in s.split(".") if x][:1]
        for nm in names:
            t = self.idx.member_type(T(entity), nm, sub)
            if t is None:
                continue
            if t.args and t.name in ("ICollection", "List", "IList", "IEnumerable", "HashSet", "ISet", "Collection",
                                     "IReadOnlyCollection", "IReadOnlyList"):
                t = t.args[0]
            if self.idx.is_entity(t.name) or self.idx.types.get(t.name):
                if emit is not None:
                    emit(t.name, READ, seg.pos, "ef", 0.9)
                return t.name
        return ""

    def _arg_types(self, f: _File, seg: _Seg, type_of_name, sub: dict) -> list[T]:
        txt = f.masked[seg.args[0]:seg.args[1]]
        out = []
        for a in _split_top(txt):
            a = a.strip()
            m = re.match(r"^new\s+(" + _TYPE + r")", a)
            if m:
                t = parse_type(m.group(1))
                if t:
                    out.append(_subst(t, sub) or t)
                continue
            m = re.match(r"^([A-Za-z_]\w*)$", a)
            if m:
                t = type_of_name(m.group(1))
                if isinstance(t, _Q):
                    t = T(t.entity)
                if isinstance(t, T):
                    out.append(t)
        return out

    def _arg_entities(self, f: _File, seg: _Seg, type_of_name, sub: dict) -> list[str]:
        out = []
        for t in self._arg_types(f, seg, type_of_name, sub):
            if t.args and t.name in ("List", "IList", "IEnumerable", "ICollection", "HashSet") and t.args:
                t = t.args[0]
            if self.idx.is_entity(t.name) or t.name in self.idx.types:
                out.append(t.name)
        if seg.gargs:
            out.extend(g.name for g in seg.gargs if self.idx.is_entity(g.name))
        return out

    def _mediatr_handlers(self, req: T) -> list[tuple[_Method, dict]]:
        out = []
        for c in self.idx.impls.get("IRequestHandler", []) + self.idx.impls.get("INotificationHandler", []) + \
                self.idx.impls.get("ICommandHandler", []) + self.idx.impls.get("IQueryHandler", []):
            for b in c.bases:
                if b.name in ("IRequestHandler", "INotificationHandler", "ICommandHandler", "IQueryHandler") and b.args and b.args[0].name == req.name:
                    for m in c.methods.get("Handle", []):
                        out.append((m, {}))
        return out

    def _repo_entity(self, t: T, sub: dict) -> Optional[str]:
        if t.args:
            a = _subst(t.args[0], sub) or t.args[0]
            if self.idx.is_entity(a.name) and re.search(r"Repo|Repository|Store|Dao|Service|Manager|Set|Query|Crud|Data", t.name, re.IGNORECASE):
                return a.name
        for ty, s in self.idx.class_chain(t, sub):
            for b in ty.bases:
                bb = _subst(b, s) or b
                if bb.args and self.idx.is_entity(bb.args[0].name) and re.search(r"Repo|Repository|Store|Dao|Service|Crud|Data", bb.name, re.IGNORECASE):
                    return bb.args[0].name
        for it in self.idx.implementations(t):
            if it.name != t.name:
                for ty, s in self.idx.class_chain(it, sub):
                    for b in ty.bases:
                        bb = _subst(b, s) or b
                        if bb.args and self.idx.is_entity(bb.args[0].name) and re.search(r"Repo|Repository|Store|Dao|Crud", bb.name, re.IGNORECASE):
                            return bb.args[0].name
        return None

    def _sql_in_args(self, f: _File, seg: _Seg, res: EndpointLinks, via: tuple, meth: _Method) -> None:
        return  # handled by _sql_in_span over the whole body

    def _sql_in_span(self, f: _File, b0: int, b1: int, res: EndpointLinks, via: tuple, owner_t: T, sub: dict) -> None:
        idx = self.idx
        for a, _b, val, prefix in f.strings:
            if a < b0 or a >= b1:
                continue
            # adjacent "..." + "..." concatenations are joined by the scan below
            for table, op in sql_tables(self._joined_literal(f, a, b1) or val):
                res.add(Access(table=table, op=op, file=f.rel, line=f.lines(a), confidence=0.95,
                               entity=self._entity_for_table(table), source="sql", via=via))
        # const string sql members referenced by name
        for name in set(re.findall(r"(?<![\w.\"])([A-Za-z_]\w*)(?![\w(])", f.masked[b0:b1])):
            for ty, _s in idx.class_chain(owner_t, sub):
                v = ty.consts.get(name)
                if v:
                    for table, op in sql_tables(v):
                        res.add(Access(table=table, op=op, file=ty.file, line=ty.line, confidence=0.9,
                                       entity=self._entity_for_table(table), source="sql", via=via))
                    break

    def _joined_literal(self, f: _File, a: int, b1: int) -> str:
        parts = []
        i = a
        strs = {s[0]: s for s in f.strings}
        while i in strs and i < b1:
            s = strs[i]
            parts.append(s[2])
            m = re.compile(r"\s*\+\s*").match(f.masked, s[1])
            if not m:
                break
            i = m.end()
        return " ".join(parts) if len(parts) > 1 else ""

    def _entity_for_table(self, table: str) -> str:
        tl = table.lower()
        for e, t in self.idx.entity_table.items():
            if t.lower() == tl:
                return e
        for e, n in self.idx.dbset_name.items():
            if n.lower() == tl:
                return e
        if table in self.idx.entities:
            return table
        return ""


def _is_materialized_one(masked: str, epos: int, end: int) -> bool:
    if not epos:
        return False
    stmt = masked[epos:_expr_end(masked, epos)]
    return bool(re.search(r"\.\s*(?:First|FirstOrDefault|Single|SingleOrDefault|Last|LastOrDefault|Find)(?:Async)?\s*\(", stmt))


# ---------------------------------------------------------------------------
# entry
# ---------------------------------------------------------------------------

def resolve(files: dict, routes: list, out: dict) -> None:
    """Fill out[i] = EndpointLinks for every C# route index i."""
    cs_routes = [(i, r) for i, r in enumerate(routes) if r.stack == "csharp"]
    if not cs_routes:
        return
    idx = CsIndex(files)
    an = _Analyzer(idx)
    for i, r in cs_routes:
        res = EndpointLinks()
        try:
            starts = _handler_methods(idx, r)
            if not starts:
                res.reason = "handler not found"
            else:
                an.analyse(starts, res, r.handler)
        except (RecursionError, ValueError, IndexError, KeyError) as e:
            _log.debug("atlas.links cs analysis failed %s %s: %s", r.method, r.path, e)
            res.reason = f"analysis error: {type(e).__name__}"
        out[i] = res.finish()


def _handler_methods(idx: CsIndex, r) -> list[tuple[_Method, dict]]:
    f = idx.files.get(r.file)
    if f is None:
        return []
    if r.style == "minimal":
        return _minimal_handler(idx, f, r)
    owner = T(r.owner) if r.owner else None
    out = []
    if owner is not None and r.owner in idx.types:
        for m, s in idx.methods_of(owner, r.handler, {}):
            if m.file == r.file and abs(f.lines(m.body[0]) - r.line) <= 40:
                out.append((m, s))
        if not out:
            out = [(m, s) for m, s in idx.methods_of(owner, r.handler, {}) if m.file == r.file]
        if not out:
            out = idx.methods_of(owner, r.handler, {})
    if not out:
        for tys in idx.types.values():
            for ty in tys:
                if ty.file != r.file:
                    continue
                for m in ty.methods.get(r.handler, []):
                    out.append((m, {}))
    return out


def _minimal_handler(idx: CsIndex, f: _File, r) -> list[tuple[_Method, dict]]:
    """app.MapGet("/x", async (AppDb db, int id) => ...) or MapGet("/x", Handlers.GetX)."""
    if r.line - 2 >= len(f.lines.nl):
        return []
    line_start = 0 if r.line <= 1 else f.lines.nl[r.line - 2] + 1
    m = re.compile(r"\bMap(?:Get|Post|Put|Delete|Patch|Methods)\s*\(").search(f.masked, line_start)
    if not m:
        return []
    close = _Analyzer._match(f.masked, m.end() - 1, len(f.masked))
    args = _split_top(f.masked[m.end():close])
    if len(args) < 2:
        return []
    h = args[-1].strip()
    hpos = f.masked.find(h, m.end())
    lm = re.match(r"^(?:async\s+)?(?:static\s+)?\(([^()]*(?:\([^()]*\)[^()]*)*)\)\s*=>\s*", h) or re.match(r"^(?:async\s+)?([A-Za-z_]\w*)\s*=>\s*", h)
    if lm:
        params = _parse_params(lm.group(1)) if "(" in h[:lm.end()] else {}
        owner = _Type("<minimal>", "class", f.rel, r.line, (), [])
        body0 = hpos + lm.end()
        if body0 < len(f.masked) and f.masked[body0] == "{":
            body = (body0 + 1, _Analyzer._match(f.masked, body0, close, "{", "}"))
        else:
            body = (body0, close)
        return [(_Method("<lambda>", None, params, f.rel, body, owner), {})]
    hm = re.match(r"^([A-Za-z_][\w.]*)$", h)
    if hm:
        parts = hm.group(1).split(".")
        out = []
        if len(parts) >= 2 and parts[-2] in idx.types:
            out = idx.methods_of(T(parts[-2]), parts[-1], {})
        if not out:
            for tys in idx.types.values():
                for ty in tys:
                    for mm in ty.methods.get(parts[-1], []):
                        out.append((mm, {}))
        return out
    return []
