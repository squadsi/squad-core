"""Shared types + helpers for the atlas route resolver (see atlas/routes/__init__.py)."""
from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field
from typing import Iterable

HTTP_VERBS = ("GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD")
_VERB_SET = set(HTTP_VERBS)


@dataclass
class Route:
    method: str          # GET/POST/... or ANY
    path: str            # composed path as the framework spells it
    file: str            # repo-relative file of the HANDLER declaration
    line: int
    handler: str = ""
    owner: str = ""      # controller / router / blueprint / urls module
    stack: str = ""      # csharp | python | typescript
    style: str = ""      # attribute | conventional | minimal | django | drf | fastapi | flask | express | next | nest
    attrs: dict = field(default_factory=dict)

    @property
    def name(self) -> str:
        return f"{self.method} {self.path}".strip()


# ---------------------------------------------------------------------------
# Normalisation + matching (shared by the bench, coverage measurement)
# ---------------------------------------------------------------------------

_PARAM_RE = re.compile(r"\{[^{}]*\}|<[^<>]*>|(?<=/):[A-Za-z_]\w*\??|^:[A-Za-z_]\w*\??")


def norm_path(p: str) -> str:
    """Canonical comparison form: lowercase, no leading ~/ or /, no trailing /,
    every path parameter ({id:int}, <int:pk>, :id, {*rest}) collapsed to {}."""
    s = (p or "").strip()
    s = s.split("?", 1)[0].split("#", 1)[0]
    s = s.lstrip("~")
    s = _PARAM_RE.sub("{}", s)
    s = re.sub(r"/{2,}", "/", s)
    return s.strip("/").lower()


def route_key(method: str, path: str) -> tuple[str, str]:
    m = (method or "ANY").upper()
    return (m if m in _VERB_SET else "ANY", norm_path(path))


def _keys_match(a: tuple[str, str], b: tuple[str, str]) -> bool:
    return a[1] == b[1] and (a[0] == b[0] or a[0] == "ANY" or b[0] == "ANY")


def compare(truth: Iterable[tuple[str, str]], got: Iterable[tuple[str, str]]) -> dict:
    """Recall/precision of got against truth (sets of route_key tuples).
    ANY on either side matches any verb on the same normalised path."""
    t = set(truth)
    g = set(got)
    t_by_path: dict[str, set] = {}
    for k in t:
        t_by_path.setdefault(k[1], set()).add(k)
    g_by_path: dict[str, set] = {}
    for k in g:
        g_by_path.setdefault(k[1], set()).add(k)
    hit_t = {k for k in t if any(_keys_match(k, x) for x in g_by_path.get(k[1], ()))}
    hit_g = {k for k in g if any(_keys_match(k, x) for x in t_by_path.get(k[1], ()))}
    return {
        "truth": len(t), "got": len(g),
        "recall": (len(hit_t) / len(t)) if t else 1.0,
        "precision": (len(hit_g) / len(g)) if g else 1.0,
        "missing": sorted(t - hit_t), "extra": sorted(g - hit_g),
    }


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

_TEST_PATH_RE = re.compile(
    r"(^|/)(tests?|__tests__|e2e|cypress|__mocks__)/|(^|/)test_[^/]*\.py$|_test\.py$|"
    r"(^|/)conftest\.py$|\.(spec|test)\.[cm]?[jt]sx?$|(^|/)[^/]*\.Tests?/|(^|/)[^/]*Tests?\.cs$",
    re.IGNORECASE,
)
_GENERATED_RE = re.compile(r"\.Designer\.cs$|ModelSnapshot\.cs$|\.g\.cs$|\.g\.i\.cs$|(^|/)Migrations/", re.IGNORECASE)
_VENDOR_RE = re.compile(r"(^|/)(node_modules|bower_components|vendor|dist|build|\.next|wwwroot/lib|bin|obj|site-packages|\.venv|venv)/")


def is_excluded(rel: str) -> bool:
    r = rel.replace("\\", "/")
    return bool(_TEST_PATH_RE.search(r) or _VENDOR_RE.search(r))


class _Lines:
    """pos -> 1-based line number via bisect over newline offsets."""

    def __init__(self, text: str):
        self.nl = [m.start() for m in re.finditer("\n", text)]

    def __call__(self, pos: int) -> int:
        return bisect.bisect_left(self.nl, pos) + 1


def _blank(m: re.Match) -> str:
    return re.sub(r"[^\n]", " ", m.group(0))


def _join(prefix: str, path: str) -> str:
    p = (prefix or "").strip()
    s = (path or "").strip()
    if not p:
        return s
    if not s:
        return p
    return p.rstrip("/") + "/" + s.lstrip("/")


def _slash(p: str) -> str:
    p = (p or "").strip()
    return p if p.startswith("/") else "/" + p


class _Blocks:
    """Brace-block index over masked source: innermost enclosing block for a position."""

    def __init__(self, masked: str):
        self.opens: list[int] = []
        self.closes: list[int] = []
        self.parent: list[int] = []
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
        i = bisect.bisect_left(self.opens, pos) - 1
        while i >= 0 and self.closes[i] < pos:
            i = self.parent[i]
        return i
