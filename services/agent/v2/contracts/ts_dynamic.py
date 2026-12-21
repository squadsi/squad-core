"""Dynamic-but-resolvable TS/JS consumer paths (contract-engine P2b,
contract-dynamic-paths, default ON).

Prod replay GREY came from calls whose URL IS knowable from the diff but went
through one indirection the literal extractor did not follow:
  * a path-param helper around a route constant
      this.http.patch(BASE + withModelId(AGENT_MODELS_UPDATE, id), body)
  * a URL-builder member of an endpoints map
      nextLecture: (id) => template of BASE_URL + NEXT_LECTURE.replace('{lectureId}', ..)
  * a local built from a constant and handed to the call as a bare identifier
      const url = this.apiUrl + GRANTED.replace('{certificateId}', id); this.http.get(url, opts)
Each resolves to the route CONSTANT's path (its {param} stays the static
route). Anything not route-shaped stays unresolved (UNKNOWN), never guessed.
Pure, never raises; OFF = the P2 extractor exactly.
"""
from __future__ import annotations

import re

_TRUTHY = {"1", "true", "on", "yes", "enabled"}


def helper_path_arg(call: str, const_map: dict | None, local_map: dict | None) -> str:
    """withModelId(AGENT_MODELS_UPDATE, id) -> the route constant's path when the
    helper's FIRST argument is a known route constant; '' otherwise
    (encodeURIComponent(x) / buildUrl(section, id) stay params)."""
    from . import typescript as ts  # noqa: PLC0415
    full = ts._REPLACE_CALL_RE.sub("", call or "").strip()
    k = full.find("(")
    if k <= 0 or full.startswith(("encodeURI", "String(", "Number(")):
        return ""
    first = ts._first_arg(full, k + 1).strip()
    if not first or "(" in first or not re.fullmatch(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*", first):
        return ""
    val = ts._resolve_token(first, const_map, local_map)
    return val if val.startswith("/") and ts._is_route_fact(val) else ""


# key: (args) => template-or-quoted - [^()] / [^\x60] runs are delimited -> linear.
_ARROW_MEMBER_RE = re.compile(
    r"(?P<key>\b[A-Za-z_]\w*)\s*:\s*\([^()]{0,200}\)\s*=>\s*(?P<body>\x60[^\x60]{0,400}\x60|'[^'\n]{0,300}')")


def arrow_members(diff_files: dict, cmap: dict) -> None:
    """Add URL-builder members to the member map (second pass, so a builder in
    one file can use a route constant exported by another)."""
    from . import typescript as ts  # noqa: PLC0415
    for file_path, diff_text in (diff_files or {}).items():
        if not ts._is_typescript_file(file_path) or ts._is_test_path(file_path):
            continue
        text = "\n".join(t for _n, t in ts.added_lines_for(file_path, diff_text or "")
                         if not ts._is_comment_line(t))
        for m in _ARROW_MEMBER_RE.finditer(text):
            key, body = m.group("key"), m.group("body")
            raw = body[1:-1]
            path = ts._resolve_url_constants(raw, cmap) if body.startswith("\x60") else raw
            path = ts._strip_scheme_host(path or "")
            if path.startswith("/") and ts._is_route_fact(path):
                cmap[key] = "" if (key in cmap and cmap[key] != path) else path


_LOCAL_EXPR_DECL_RE = re.compile(
    r"\b(?:const|let|var)\s+(?P<key>[A-Za-z_$][\w$]*)\s*(?::\s*[A-Za-z_$][\w$]*\s*)?=\s*(?P<expr>[^;\n]{1,400})")
_URLISH_EXPR_RE = re.compile(r"\b[A-Z][A-Z0-9_]{2,}\b|['\"\x60]/")


# get twofactorCheckUrl(): string { return this.baseUrl.replace(/\/$/, '') + TWOFACTOR_CHECK_LOGIN_SOURCE; }
_GETTER_RE = re.compile(
    r"\bget\s+(?P<key>[A-Za-z_$][\w$]*)\s*\(\s*\)\s*(?::\s*[\w<>\[\]| ]{1,60})?\s*\{\s*return\s+(?P<expr>[^;{}]{1,300});")
_IDENT_RE = re.compile(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*")


def getter_members(diff_files: dict, cmap: dict) -> None:
    """a URL getter whose return names exactly ONE route constant is that route
    (Website auth.service.ts: this.http.post(this.twofactorCheckUrl, …) = POST /account/2facheck)."""
    try:
        from . import pr_scope as _ps  # noqa: PLC0415
        if not _ps.enabled():
            return
        from . import typescript as ts  # noqa: PLC0415
        for file_path, diff_text in (diff_files or {}).items():
            if not ts._is_typescript_file(file_path) or ts._is_test_path(file_path):
                continue
            text = "\n".join(t for _n, t in ts.added_lines_for(file_path, diff_text or "") if not ts._is_comment_line(t))
            for m in _GETTER_RE.finditer(text):
                paths = set()
                for tok in _IDENT_RE.findall(m.group("expr")):
                    last = tok.split(".")[-1]
                    v = cmap.get(ts._EXPORT_KEY + tok) if "." not in tok else cmap.get(last)
                    if v and v.startswith("/") and ts._is_route_fact(v):
                        paths.add(v)
                if len(paths) == 1:
                    key, path = m.group("key"), paths.pop()
                    cmap[key] = "" if (key in cmap and cmap[key] != path) else path
    except Exception as e:  # noqa: BLE001
        import logging  # noqa: PLC0415
        logging.getLogger(__name__).debug("ts_dynamic.getter_failed %s", type(e).__name__)


def local_expr_decls(diff_text: str, const_map: dict, local_map: dict) -> None:
    """Add same-file locals whose initializer EVALUATES to a route; a name bound
    to two different routes resolves to nothing."""
    from . import typescript as ts  # noqa: PLC0415
    found: dict = {}
    for kind, text, _no in ts.diff_lines(diff_text or ""):
        if kind in "-@" or ts._is_comment_line(text):
            continue
        for m in _LOCAL_EXPR_DECL_RE.finditer(text):
            key, expr = m.group("key"), m.group("expr").strip()
            if key in local_map or expr[:1] in "'\"" or not _URLISH_EXPR_RE.search(expr):
                continue
            val = ts._strip_scheme_host(ts._eval_url_expr(expr, const_map, local_map) or "")
            if val.startswith("/") and ts._is_route_fact(val):
                found[key] = "" if (key in found and found[key] != val) else val
    for k, v in found.items():
        local_map.setdefault(k, v)


__all__ = ["arrow_members", "helper_path_arg", "local_expr_decls"]
