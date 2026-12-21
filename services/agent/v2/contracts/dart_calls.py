"""v2/contracts/dart_calls.py — the contract check reads Dart / Flutter HTTP calls (sq-contracts-verify, 2026-11-24).

Flutter apps (Example mainapp, example_courses) call the workspace's back-ends with package:http and dio:

    http.get(Uri.parse('$baseUrl/api/courses/$id'))      _dio.post('/api/cart', data: ...)
    client.put(Uri.parse('{ApiConfig.baseUrl}/x'))      final url = '$base/api/x'; http.get(Uri.parse(url))

route_truth read none of them, so a Flutter PR could only ever be "Couldn't verify". This module turns them into
route_truth call rows {"method", "path", "file", "line", "base"} — the leading interpolation names the setting
(baseUrl / ApiConfig.baseUrl -> key "baseUrl", its configured URL when a const in the repo holds one); a URL the
code builds at runtime is counted per file (unresolved). Generated files (*.g.dart, *.freezed.dart) are skipped.

(default on; off = Dart calls are not read). Never raises.
"""
from __future__ import annotations

import re
from typing import Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.contracts.dart_calls")

_SITE = re.compile(r"\b(_?(?:http|dio|client|httpClient|apiClient|api|_api|request|session)\w*)\s*\.\s*"
                   r"(get|post|put|patch|delete)\s*(?:<[^<>()]*(?:<[^<>()]*>[^<>()]*)*>)?\s*\(")
_STR = re.compile(r"""r?('(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")""")
_GEN = re.compile(r"\.(g|freezed|gr|config|mocks)\.dart$")


def enabled() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001 — a flag read never breaks the check
        _log.debug("dart_calls.flag_failed", error=type(e).__name__)
        return True


def _arg(text: str, start: int) -> str:
    """The first call argument from the '(' at start-1 (balanced, ≤600 chars)."""
    depth, i, out = 0, start, []
    while i < len(text) and i < start + 600:
        ch = text[i]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            if depth == 0:
                break
            depth -= 1
        elif ch == "," and depth == 0:
            break
        out.append(ch)
        i += 1
    return "".join(out).strip()


def _literal(arg: str, text: str, pos: int) -> str:
    """The URL string of the argument: Uri.parse('...'), '...', or a local final/var/String assigned above."""
    a = re.sub(r"^Uri\s*\.\s*parse\s*\(\s*", "", arg).strip()
    m = re.match(r"Uri\s*\.\s*https?\s*\(\s*(" + _STR.pattern + r")\s*,\s*(" + _STR.pattern + ")", a)
    if m:
        return "https://" + m.group(1)[1:-1] + "/" + m.group(3)[1:-1].lstrip("/")
    s = _STR.match(a)
    if s:
        return s.group(1)[1:-1]
    name = re.match(r"([A-Za-z_]\w*)\s*\)?\s*$", a)
    if name:
        window = text[max(0, pos - 2500):pos]
        hit = None
        for hit in re.finditer(r"(?:final|var|const|String|Uri)\s+" + re.escape(name.group(1))
                               + r"\s*=\s*(?:Uri\s*\.\s*parse\s*\(\s*)?(" + _STR.pattern + ")", window):
            pass
        if hit is not None:
            return hit.group(1)[1:-1]
    return ""


def _parse(url: str):
    """(path, base) of a Dart URL string. base = {"key"} / {"url"} / {}; path '' = not route-shaped."""
    s = url.strip()
    base: dict = {}
    hm = re.match(r"^\$\{\s*([\w.]+)\s*\}|^\$([A-Za-z_]\w*)", s)
    if hm:
        base = {"key": (hm.group(1) or hm.group(2)).split(".")[-1]}
        s = s[hm.end():]
    elif re.match(r"^[a-z][a-z0-9+.-]*://", s, re.I):
        base = {"url": s}
        rest = s.split("://", 1)[1]
        s = "/" + rest.split("/", 1)[1] if "/" in rest else "/"
    s = re.sub(r"\$\{[^}]*\}|\$[A-Za-z_]\w*", "{p}", s).split("?", 1)[0]
    if not s.startswith("/"):
        if base or "/" in s:
            s = "/" + s
        else:
            return "", base
    if not re.search(r"/[A-Za-z0-9_.~-]*[A-Za-z][A-Za-z0-9_.~-]*", s.replace("{p}", "")):
        return "", base
    return re.sub(r"/{2,}", "/", s), base


def consumer_calls(files: dict, *, is_test: Optional[Callable] = None) -> tuple:
    """(calls, unresolved {file: n}) of every Dart HTTP call in files (whole files)."""
    if not enabled():
        return [], {}
    calls: list = []
    unresolved: dict = {}
    try:
        from v2.contracts import service_bind as _sb  # noqa: PLC0415
        dart = {r: t for r, t in (files or {}).items() if r.endswith(".dart") and not _GEN.search(r)
                and not (is_test and is_test(r)) and not re.search(r"(^|/)test(_driver)?/", r)}
        for rel, text in dart.items():
            n_sites = 0
            for m in _SITE.finditer(text or ""):
                n_sites += 1
                lit = _literal(_arg(text, m.end()), text, m.start())
                path, base = _parse(lit) if lit else ("", {})
                if not path:
                    unresolved[rel] = unresolved.get(rel, 0) + 1
                    continue
                c = {"method": m.group(2).upper(), "path": path, "file": rel,
                     "line": text.count("\n", 0, m.start()) + 1}
                if base.get("key"):
                    url = _sb.default_url(base["key"], dart) or ""
                    base = {"key": base["key"], "how": f"setting {base['key']}", **({"url": url} if url else {})}
                elif base.get("url"):
                    base = {"url": base["url"], "how": "literal URL"}
                if base:
                    c["base"] = base
                calls.append(c)
    except Exception as e:  # noqa: BLE001
        _log.warning("dart_calls.failed", error=f"{type(e).__name__}: {str(e)[:120]}")
        return [], {}
    return calls, unresolved


__all__ = ["enabled", "consumer_calls"]
