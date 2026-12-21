"""Consumer API BASE-URL resolution — the double-prefix class (2026-09-06, S-1).

The audit shape that shipped GREEN and 404'd at runtime:

    contract  GET /api/offers
    consumer  this.http.get<Offer[]>(`${environment.apiUrl}/api/offers`)
    env file  export const environment = { apiUrl: 'https://host/api' };

The extractor folded the leading `${environment.apiUrl}` group to '' (it is
"the API root"), so the FACT was `GET /api/offers` — identical to the
contract. route_lock agreed, `verify_consumer` passed, the finalize treaty
agreed. The browser, meanwhile, sends `/api/api/offers` → 404 under a GREEN
contract-compliance status. A `double_prefix_suspect` advisory log was the
only defence, and an advisory cannot fail a todo.

The fix is to stop guessing: when the base VALUE is knowable, resolve the URL
to what the browser will actually send, so every gate judges the real route
instead of a sanitized one. This module owns that resolution:

  * `bases_from_diff`      — the base members declared in the SAME diff
                            (environment*.ts / config*.ts / apiConfig /
                             a same-file `baseUrl = '…'` literal).
  * `bases_from_workspace` — the same members read from a consumer checkout
                            when one is reachable (see `WORKSPACE_BASE_FILES`
                            for the exact list of files consulted, and
                            `roots_for` for how a root is located).
  * `head_expr` / `is_base_member` — which call arguments carry a base head.
  * `double_prefix`       — "this fact's path is the declared path with its
                            own leading segments repeated", the one shape
                            `resolve.paths_agree` cannot see: a doubled base
                            is indistinguishable from the dropped-controller-
                            prefix case its suffix tolerance exists to allow.

Pure string/file work. Never raises; an unreadable file or an absent
workspace yields no base and the caller falls back to the advisory.
"""
from __future__ import annotations

import os
import re

from observability.logging import get_logger

_log = get_logger("squadcode.contract_base_url")

# Members that name an API ROOT. Deliberately TIGHT: `url`, `base`, `api` and
# `host` alone are ambiguous (a `this.base` is just as often a route prefix a
# const map already resolves), and resolving a base we guessed wrong would
# invent a route instead of the sanitized one — the same disease, reversed.
# Normalized form: lowercase, separators removed, matched as a SUFFIX so the
# bundler prefixes (`NEXT_PUBLIC_API_URL`, `VITE_API_URL`, `REACT_APP_API_URL`)
# resolve through the same names.
_BASE_MEMBER_SUFFIXES = (
    "apiurl", "apiuri", "apibaseurl", "apibase", "apiroot", "apihost",
    "apiendpoint", "apiserver", "baseurl", "baseuri", "baseapi", "basehref",
    "backendurl", "serverurl", "rooturl", "gatewayurl",
)

# `scheme://host[:port]/path` → the path part; a root-only base has none.
_ABS_RE = re.compile(r"^[a-z][a-z0-9+.-]*://[^/]*(?P<path>/.*)?$", re.I)
# An unresolvable value (`${HOST}/api`, `process.env.X`) is NOT a base.
_OPAQUE_RE = re.compile(r"\$\{|\{\{|`|process\.env|import\.meta")

# `apiUrl: 'https://host/api'` · `export const API_URL = '/api'` ·
# `private baseUrl = "https://host/api";` — key/value with a QUOTED value.
_ASSIGN_RE = re.compile(
    r"""(?P<key>[A-Za-z_$][\w$]*)\s*(?::\s*[A-Za-z_$][\w$<>\[\]\s|]*\s*)?[:=]\s*"""
    r"""['"](?P<val>[^'"]*)['"]""")
# `.env` shape: `NEXT_PUBLIC_API_URL=https://host/api` (unquoted, one per line).
# `baseUrl = environment.apiUrl` · `baseURL: environment.apiUrl` · `= API_URL`
_ALIAS_RE = re.compile(
    r"""(?P<key>[A-Za-z_$][\w$]*)\s*(?::\s*[A-Za-z_$][\w$<>\[\]\s|]*\s*)?[:=]\s*"""
    r"""(?P<src>[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)\s*(?=[,;)}\s]|$)""")
_ENV_RE = re.compile(
    r"""^\s*(?:export\s+)?(?P<key>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*"""
    r"""(?P<val>[^\s#'"]+|['"][^'"]*['"])\s*(?:#.*)?$""")

# The leading base head of a call argument:
#   `${environment.apiUrl}/api/offers`   → environment.apiUrl
#   environment.apiUrl + '/api/offers'   → environment.apiUrl
_HEAD_RE = re.compile(
    r"^\s*(?:`\s*\$\{(?P<t>[^{}]*)\}"
    r"|(?P<c>[A-Za-z_$][\w$]*(?:\s*[.?]\s*[A-Za-z_$][\w$]*|\[[^\]]*\])*)\s*\+)")

# EXACTLY the files a workspace lookup reads, in priority order. Bounded (no
# unbounded `**` walk): a consumer checkout is a customer repo, and a contract
# gate must never turn into a full-tree scan.
WORKSPACE_BASE_FILES: tuple[str, ...] = (
    "src/environments/environment.ts",
    "src/environments/environment.*.ts",
    "environments/environment.ts",
    "environments/environment.*.ts",
    "src/config.ts",
    "src/config.js",
    "src/config/*.ts",
    "src/app/api.config.ts",
    "src/app/*/api.config.ts",
    "src/app/*/*/api.config.ts",
    ".env",
    ".env.*",
)
_MAX_BASE_FILE_BYTES = 200_000


def norm_member(name: str) -> str:
    """`API_URL` / `apiUrl` / `api-url` → `apiurl`."""
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def is_base_member(name: str) -> bool:
    """True when the identifier names an API ROOT (see `_BASE_MEMBER_SUFFIXES`)."""
    n = norm_member(name)
    return bool(n) and any(n.endswith(s) for s in _BASE_MEMBER_SUFFIXES)


def path_of(value: str) -> str:
    """The PATH the browser prepends for this base value.

    `https://host/api` → `/api` · `https://host` → '' · `/api/` → `/api` ·
    `api` → `/api` · anything interpolated/unknown → ''. A base with no path
    contributes nothing, which is exactly right: there is no prefix to repeat.
    """
    v = (value or "").strip().strip("'\"")
    if not v or _OPAQUE_RE.search(v):
        return ""
    m = _ABS_RE.match(v)
    if m:
        v = m.group("path") or ""
    elif "://" in v:
        return ""
    v = v.rstrip("/")
    if not v:
        return ""
    if not v.startswith("/"):
        v = "/" + v
    return "" if v == "/" else v


def _merge(dst: dict, key: str, val: str) -> None:
    """Two DIFFERENT values for the same base member make the name useless —
    drop it entirely rather than resolve a call through the wrong root."""
    if key in dst and dst[key] != val:
        dst[key] = None          # tombstone: known-ambiguous
        return
    dst.setdefault(key, val)


def _scan_text(text: str, out: dict, *, env_shape: bool = False,
               aliases: "dict | None" = None) -> None:
    aliases = aliases if aliases is not None else {}
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith(("//", "*", "#")):
            continue
        if env_shape:
            m = _ENV_RE.match(line)
            if m and is_base_member(m.group("key")):
                _merge(out, norm_member(m.group("key")), path_of(m.group("val")))
            continue
        for m in _ASSIGN_RE.finditer(line):
            if is_base_member(m.group("key")):
                _merge(out, norm_member(m.group("key")), path_of(m.group("val")))
        # INDIRECTION: `private baseUrl = environment.apiUrl` /
        # `axios.create({ baseURL: environment.apiUrl })` — the dominant Angular
        # and React shapes. Without this the member resolved to nothing and the
        # doubled `${this.baseUrl}/api/offers` shipped a GREEN 404 (2026-09-06
        # round-2 critic T5). Recorded as an ALIAS and resolved after the scan.
        for m in _ALIAS_RE.finditer(line):
            if is_base_member(m.group("key")):
                src = norm_member((m.group("src") or "").rsplit(".", 1)[-1])
                if src and is_base_member(src):
                    aliases.setdefault(norm_member(m.group("key")), src)


def _clean(raw: dict) -> dict:
    """Drop the ambiguous tombstones — the survivors are KNOWN bases (a value
    of '' means "known, and it is the site root")."""
    return {k: v for k, v in raw.items() if v is not None}


_TEST_FILE_RE = re.compile(
    r"(^|/)(__tests__|__mocks__|tests?|e2e|cypress|fixtures?|mocks?)/"
    r"|\.(spec|test|cy|e2e|mock|stories)\.[jt]sx?$"
    r"|(^|/)(setup|jest\.setup|test-setup)\.[jt]s$", re.IGNORECASE)


def _is_test_file(path: str) -> bool:
    """A test / mock / fixture module — never a source of PRODUCTION config."""
    return bool(_TEST_FILE_RE.search(path or ""))


def _all_lines(file_path: str, diff_text: str):
    """(kind, text, line_no) for the ADDED and CONTEXT lines of a diff."""
    from .diff_walk import diff_lines  # noqa: PLC0415
    return [(k, t, n) for k, t, n in diff_lines(diff_text or "") if k in "+ "]


def bases_from_diff(diff_files: dict) -> dict:
    """{normalized base member → base path} declared in THIS diff.

    Reads the added lines of every file in the diff — the environment /
    config file that declares `apiUrl` is part of the same change far more
    often than not (it is what a "point the frontend at the new API" todo
    edits). `.env*` files are parsed in the unquoted env shape."""
    raw: dict = {}
    aliases: dict = {}
    try:
        for file_path, diff_text in (diff_files or {}).items():
            name = os.path.basename(str(file_path))
            if _is_test_file(str(file_path)):
                # a `.spec.ts` / `.cy.ts` fixture's mock apiUrl must never
                # resolve a PRODUCTION call (2026-09-06 round-2 skeptic)
                continue
            env_shape = name == ".env" or name.startswith(".env")
            # ADDED **and CONTEXT** lines: a base declared on a context line is
            # still the truth the browser uses, and the ordinary consumer todo
            # edits the call, not the config beside it (2026-09-06 round-2
            # critic E-6). Config is read, never executed, so a context read
            # cannot invent a call — it can only make an existing one honest.
            body = "\n".join(t for _k, t, _n in _all_lines(str(file_path), diff_text or ""))
            _scan_text(body, raw, env_shape=env_shape, aliases=aliases)
    except Exception as e:  # noqa: BLE001
        _log.warning("contract_base_url_diff_scan_failed", error=str(e))
    return _clean(_resolve_aliases(raw, aliases))


_SHARED_BASE_FILE_RE = re.compile(
    r"(^|/)(environments?|config|configs)/[^/]+\.[jt]sx?$"
    r"|(^|/)(environment|config|settings|constants|endpoints|api[._-]?config|app[._-]?config)"
    r"(\.[\w-]+)*\.[jt]sx?$"
    r"|(^|/)[\w-]+\.config\.[jt]sx?$"
    r"|(^|/)\.env(\.[\w-]+)*$", re.IGNORECASE)


def shared_base_files(diff_files: dict) -> dict:
    """The files whose base members apply to EVERY other file: environment /
    config / .env modules. A base member declared in an ordinary service file (snapchat-capi.service.ts:
    `private API_URL = 'https://tr.snapchat.com/v2/conversion'`) is that file's own — read per file by
    the caller — and must never become the root of `${this.apiUrl}/v1/study/…` in study.service.ts.
    Flag off = every file, the previous behaviour."""
    try:
        from v2.contracts import pr_scope as _ps  # noqa: PLC0415
        if not _ps.enabled():
            return diff_files
    except Exception as e:  # noqa: BLE001
        _log.debug("contract_base_url_flag_failed", error=type(e).__name__)
        return diff_files
    return {k: v for k, v in (diff_files or {}).items() if _SHARED_BASE_FILE_RE.search(str(k or ""))}


def file_base_map(shared_map: dict, shared: dict, diff_files: dict, file_path: str, diff_text: str) -> dict:
    """One file's base map: the shared map, then this file's alias of a shared member
    (`private baseUrl = environment.apiUrl`), then this file's own literal bases (always win)."""
    own = bases_from_diff({file_path: diff_text})
    if shared is diff_files:          # flag off: the previous rule exactly
        return {**shared_map, **own}
    return {**shared_map, **bases_from_diff({**shared, file_path: diff_text}), **own}


def _resolve_aliases(raw: dict, aliases: dict) -> dict:
    """Give every alias its source's value (one hop of indirection, then a
    second so `a = b`, `b = c` resolves). An alias whose source is unknown stays
    unknown — never a guessed base."""
    out = dict(raw or {})
    for _ in range(2):
        for key, src in (aliases or {}).items():
            if key in out or src not in out:
                continue
            out[key] = out[src]
    return out


def bases_from_workspace(roots) -> dict:
    """{normalized base member → base path} read from a consumer CHECKOUT.

    Consults exactly `WORKSPACE_BASE_FILES` under each root, in order; the
    first root that yields a value for a member wins. Best-effort: a missing
    root, an unreadable file or a file over 200 KB is skipped (logged)."""
    import glob  # noqa: PLC0415
    out: dict = {}
    for root in (roots or []):
        r = str(root or "")
        if not r or not os.path.isdir(r):
            continue
        raw: dict = {}
        for pattern in WORKSPACE_BASE_FILES:
            for path in sorted(glob.glob(os.path.join(r, pattern))):
                try:
                    if os.path.getsize(path) > _MAX_BASE_FILE_BYTES:
                        continue
                    with open(path, encoding="utf-8", errors="replace") as fh:
                        text = fh.read()
                except OSError as e:
                    _log.warning("contract_base_url_file_read_failed",
                                 path=path[-80:], error=str(e))
                    continue
                _scan_text(text, raw,
                           env_shape=os.path.basename(path).startswith(".env"))
        for k, v in _clean(raw).items():
            out.setdefault(k, v)
    return out


def roots_for(spec_id: str, project_id: str) -> list:
    """Checkout roots for a (spec, project), or [] when none is reachable.

    The ONLY durable checkout Squad keeps is the L-heavy workspace pool
    (`v2/workspace_pool.py`, `/workspaces/spec_pool/<spec>/<project>`), and
    only while workspace-pool-enabled true`. The legacy path clones into a
    tmpdir that `claude_runner` rmtree's in its `finally`, and a milestone
    carries no directory — so with the pool off there is nothing on disk to
    read and the caller falls back to the diff map / advisory."""
    try:
        from v2 import workspace_pool as _pool  # noqa: PLC0415
        if not (spec_id and project_id):
            return []
        path = _pool.workspace_path(str(spec_id), str(project_id))
        return [path] if _pool.has_existing_checkout(path) else []
    except Exception as e:  # noqa: BLE001
        _log.warning("contract_base_url_roots_failed", error=str(e))
        return []


def head_expr(arg: str) -> str:
    """The leading base expression of a call's first argument, '' when the
    argument does not start with one (`'/api/x'`, `API.OFFERS`)."""
    m = _HEAD_RE.match(arg or "")
    if not m:
        return ""
    return (m.group("t") or m.group("c") or "").strip()


def head_base(arg: str, base_map, resolve_token) -> "tuple[str, str, bool]":
    """`(prepend, base_path, known)` for one call argument's leading base head.

    `known` says the API root this call hangs off is no longer a guess.
    `prepend` is the path the caller's URL evaluator did NOT already inline —
    it folds an unresolved leading `${…}` group to '', which is precisely how a
    doubled base became invisible. Nothing is prepended when the head resolved
    through the caller's own const/local maps (`resolve_token`): the evaluator
    already used that value, and prepending it again would invent a route."""
    head = head_expr(arg)
    if not head:
        return "", "", False
    member = head.split(".")[-1].split("[")[0].split("(")[0].strip()
    if not is_base_member(member):
        return "", "", False
    inlined = resolve_token(head)
    if inlined:
        return "", inlined, True
    key = norm_member(member)
    if not base_map or key not in base_map:
        return "", "", False
    return base_map[key], base_map[key], True


def double_prefix(fact_path: str, declared_path: str) -> str:
    """The repeated base when `fact_path` is `declared_path` with its own
    leading segment(s) glued on again ('' when it is not).

      double_prefix('/api/api/offers', '/api/offers')   → '/api'
      double_prefix('/api/v1/offers',  '/offers')       → ''   (not a repeat)
      double_prefix('/current', '/api/offers/current')  → ''   (prefix LOST,
                                                                the shape
                                                                paths_agree
                                                                exists for)

    `resolve.paths_agree` cannot make this call: a doubled base is a
    trailing-segment suffix match, exactly like the dropped-controller-prefix
    case its tolerance was built to allow. Callers therefore apply this ONLY
    to a fact whose base was actually RESOLVED, never as a spelling heuristic."""
    from .resolve import _cmp_key, _segs_match  # noqa: PLC0415
    f = [s for s in _cmp_key(fact_path or "").split("/") if s]
    d = [s for s in _cmp_key(declared_path or "").split("/") if s]
    if not f or not d or len(f) <= len(d):
        return ""
    extra, tail = f[:len(f) - len(d)], f[len(f) - len(d):]
    if not all(_segs_match(x, y) for x, y in zip(tail, d)):
        return ""
    if len(extra) > len(d) or not all(_segs_match(x, y) for x, y in zip(extra, d)):
        return ""
    return "/" + "/".join(extra)


__all__ = [
    "WORKSPACE_BASE_FILES",
    "bases_from_diff",
    "bases_from_workspace",
    "double_prefix",
    "head_base",
    "head_expr",
    "is_base_member",
    "norm_member",
    "path_of",
    "roots_for",
]
