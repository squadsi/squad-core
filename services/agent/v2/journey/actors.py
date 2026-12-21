"""v2/journey/actors.py — stdlib only: the tenant's END-USER role (member / student / trainee /
customer …) and its OWNER role, read from the project's CODE, so the journey seed can add a
member next to the owner and a journey can be walked as the actor the request implies
(sq-journey-reach-actors, 2026-11-18).

Where the roles come from (general, no per-tenant names):
  * enums whose name says role / type / kind / level (C# "enum AcademyRoles { Owner = 1, Trainee = 3 }",
    TS "enum Role { Admin = 'admin', Customer = 'customer' }", Python "class Role(IntEnum)",
    Prisma "enum Role { OWNER MEMBER }") with an owner-like AND a member-like member;
    an enum that is the type of a role / type property wins (that is the column the seed fills);
  * otherwise role names in authorization checks (IsInRole("Student"), [Authorize(Roles = "Customer")],
    hasRole('member'), role === 'student').
-> {"owner": {"name", "value"}, "member": {"name", "value"}, "enum", "source", "string_values"}
   or {} when the code names no member role (the seed still adds a plain member user).
"""
from __future__ import annotations

import os
import re
import sys

OWNER_WORDS = ("owner", "admin", "administrator", "founder", "creator", "manager", "superadmin")
MEMBER_WORDS = ("member", "trainee", "student", "learner", "customer", "client", "subscriber", "buyer", "participant",
                "attendee", "patient", "pupil", "enrollee", "user")
_SKIP_DIRS = {"node_modules", "bin", "obj", ".git", "dist", "build", "out", "vendor", "wwwroot", "__pycache__",
              ".next", "coverage", "migrations", "Migrations"}
_ROLEISH = re.compile(r"(?i)role|type|kind|level|permission|access")
_CS_ENUM = re.compile(r"\benum\s+(\w+)\s*(?::\s*\w+\s*)?\{([^{}]*)\}")
_TS_ENUM = re.compile(r"\benum\s+(\w+)\s*\{([^{}]*)\}")
_PY_ENUM = re.compile(r"^class\s+(\w+)\s*\(([^)]*Enum[^)]*)\)\s*:\s*\n((?:[ \t]+.*\n?)+)", re.M)
_PRISMA_ENUM = re.compile(r"^enum\s+(\w+)\s*\{([^{}]*)\}", re.M)
_ROLE_STR = re.compile(r"""(?:IsInRole|hasRole|HasRole|hasAnyRole|requireRole|RequireRole)\(\s*['"]([A-Za-z_][\w-]{1,40})['"]"""
                       r"""|Roles\s*=\s*"([^"]{2,120})"|\brole\s*(?:===?|!==?)\s*['"]([A-Za-z_][\w-]{1,40})['"]""")


def debug(msg: str) -> None:
    sys.stderr.write("actors: %s\n" % msg)


def _word(name: str) -> str:
    return re.sub(r"[^a-z]", "", name.lower())


def _owner_rank(name: str) -> int:
    w = _word(name)
    for i, k in enumerate(OWNER_WORDS):
        if w == k or w == k + "s":
            return i
    return -1


def _member_rank(name: str) -> int:
    w = _word(name)
    for i, k in enumerate(MEMBER_WORDS):
        if w == k or w == k + "s":
            return i
    return -1


def _members_cs(body: str) -> list:
    """[(name, value)] of a C# / TS enum body; implicit values count up from the last one."""
    out, nxt = [], 0
    for part in re.sub(r"//[^\n]*|/\*.*?\*/|\[[^\]]*\]", "", body, flags=re.S).split(","):
        m = re.match(r"\s*([A-Za-z_]\w*)\s*(?:=\s*(.+?))?\s*$", part.strip(), re.S)
        if not m:
            continue
        raw = (m.group(2) or "").strip()
        if raw:
            if re.fullmatch(r"-?\d+", raw):
                v = int(raw)
                nxt = v + 1
            elif re.fullmatch(r"""(['"]).*\1""", raw):
                v = raw[1:-1]
            else:
                continue
        else:
            v = nxt
            nxt += 1
        out.append((m.group(1), v))
    return out


def _members_py(body: str) -> list:
    out = []
    for m in re.finditer(r"""^[ \t]+([A-Za-z_]\w*)\s*=\s*(-?\d+|(['"])[^'"]*\3)""", body, re.M):
        raw = m.group(2)
        out.append((m.group(1), int(raw) if re.fullmatch(r"-?\d+", raw) else raw[1:-1]))
    return out


def _files(root: str, limit: int = 6000) -> list:
    out = []
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in _SKIP_DIRS and not d.startswith(".")]
        for f in fns:
            if f.endswith((".cs", ".ts", ".js", ".py", ".prisma")) and not re.search(r"(?i)test|spec\.|\.d\.ts$", f):
                out.append(os.path.join(dp, f))
                if len(out) >= limit:
                    return out
    return out


def _read(p: str) -> str:
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            return f.read(400_000)
    except OSError:
        debug("ignored %s (actors.py:_read)" % sys.exc_info()[0].__name__)
        return ""


def enums_of(text: str, path: str = "") -> list:
    """PURE. [(enum name, [(member, value)])] in one source file."""
    out = []
    if path.endswith(".py"):
        for m in _PY_ENUM.finditer(text):
            out.append((m.group(1), _members_py(m.group(3))))
        return out
    rx = _PRISMA_ENUM if path.endswith(".prisma") else (_CS_ENUM if path.endswith(".cs") else _TS_ENUM)
    for m in rx.finditer(text):
        body = m.group(2)
        if path.endswith(".prisma"):
            members = [(w, w) for w in re.findall(r"^\s*([A-Za-z_]\w*)\s*$", body, re.M)]
        else:
            members = _members_cs(body)
        out.append((m.group(1), members))
    return out


def pick(enums: list, typed: set) -> dict:
    """PURE. The best (owner, member) pair among [(enum, members, file)]; typed = enum names used as
    the type of a role / type property (the column the seed fills)."""
    best, best_score = {}, None
    for name, members, src in enums:
        owners = sorted(((_owner_rank(n), n, v) for n, v in members if _owner_rank(n) >= 0), key=lambda x: x[0])
        mems = sorted(((_member_rank(n), n, v) for n, v in members if _member_rank(n) >= 0), key=lambda x: x[0])
        if not owners or not mems:
            continue
        score = (name in typed, bool(_ROLEISH.search(name)), -mems[0][0], -len(members))
        if best_score is None or score > best_score:
            best_score = score
            best = {"enum": name, "source": src, "owner": {"name": owners[0][1], "value": owners[0][2]},
                    "member": {"name": mems[0][1], "value": mems[0][2]},
                    "string_values": isinstance(mems[0][2], str)}
    return best


def from_code(root: str) -> dict:
    """The owner + member roles the code defines (see the module doc). {} when none."""
    if not root or not os.path.isdir(root):
        return {}
    enums, typed, names = [], set(), []
    for p in _files(root):
        t = _read(p)
        if not t:
            continue
        rel = os.path.relpath(p, root)
        for name, members in enums_of(t, p):
            enums.append((name, members, rel))
        for m in re.finditer(r"\b(\w+)\??\s+(?:[Rr]ole|[Rr]oleId|[Uu]ser[Tt]ype|[Aa]ccount[Tt]ype|[Mm]ember[Tt]ype)\s*\{", t):
            typed.add(m.group(1))
        for m in re.finditer(r"\b(?:role|userType|accountType)\s*[?!]?:\s*(\w+)\b", t):
            typed.add(m.group(1))
        for m in _ROLE_STR.finditer(t):
            for g in m.groups():
                if g:
                    names += [x.strip() for x in g.split(",") if x.strip()]
    got = pick(enums, typed)
    if got:
        return got
    owners = sorted({(_owner_rank(n), n) for n in names if _owner_rank(n) >= 0})
    mems = sorted({(_member_rank(n), n) for n in names if _member_rank(n) >= 0})
    if mems:
        return {"enum": "", "source": "authorization checks", "string_values": True,
                "owner": {"name": owners[0][1], "value": owners[0][1]} if owners else {},
                "member": {"name": mems[0][1], "value": mems[0][1]}}
    return {}


__all__ = ["from_code", "enums_of", "pick", "OWNER_WORDS", "MEMBER_WORDS"]
