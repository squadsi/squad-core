"""TypeScript adapter — contract producer + consumer verification.

Phase 3 of the contract enforcement architecture. Extracts HTTP-level
facts (method, URL, body shape, response shape) from TypeScript diff
files and compares them to a Contract.

NOT a full tree-sitter parse — this is targeted pattern extraction
covering the patterns Acme / Example / similar customers use
in production:

  Producer side:
    - Express: app.post('/path', handler)
    - NestJS: @Post('/path') on a method, @Body() decorator on param
    - Next.js API routes: app/api/.../route.ts (file path = URL),
      export async function POST(request)
    - Fastify: fastify.post('/path', { schema, handler })

  Consumer side:
    - Angular: this.http.post<T>('/url', body, opts)
    - axios:   axios.post('/url', body)
    - fetch:   fetch('/url', { method: 'POST', body: JSON.stringify(...) })

Tree-sitter parsing is the long-term path (handles incomplete code,
correct scoping, generics). Phase 3 ships pattern-based extraction
because (a) it has zero external deps, (b) it covers ~90% of real
production code, (c) the verifier runs in shadow mode for a week
before strict enforcement so misses surface as alerts not blockers.

Output of every verifier method is a list of `Verdict` rows so the
operator UI can render them — same shape used by the C# adapter
(Phase 4) so cross-language reports are uniform.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from . import ts_dynamic as _tsd
from .diff_walk import added_lines_for, diff_lines, is_deleted_file
from .schema import Contract, JsonShape

# ─────────────────────────────────────────────────────────────────────
# Verdict shape — uniform across all language adapters.
# ─────────────────────────────────────────────────────────────────────

@dataclass
class Verdict:
    """One verification finding. Shape is uniform across language
    adapters so the operator UI / finalize verifier can render them
    without per-language conditionals."""
    check: str               # e.g. "endpoint_registered", "body_field_present"
    passed: bool
    evidence: str = ""       # snippet that triggered the verdict (or "")
    file_path: str = ""      # diff file the finding came from
    detail: str = ""         # human-readable context
    # 2026-06-24 — advisory verdicts are SHADOW signal only: recorded +
    # surfaced for measurement but NEVER flip a contract's ok/block
    # decision, even in strict mode. New richness checks (e.g. status-
    # code conformance) ship advisory first; they earn blocking power
    # only after shadow data proves a low false-positive rate.
    advisory: bool = False


# Optional payload returned by extractors so the cross-todo verifier
# (Phase 6) can compare what producer/consumer ACTUALLY extracted —
# not what the contract DECLARED. This is the deal-breaker check:
# producer extracted endpoint X, consumer extracted endpoint Y → block.

@dataclass
class ExtractedHttpFact:
    """Single HTTP operation we found in a diff file."""
    role: str                # "producer" | "consumer"
    method: str              # GET/POST/PUT/PATCH/DELETE
    url: str                 # exact path string we extracted
    file_path: str = ""
    line_no: int = 0
    # (`body_field_names` removed 2026-09-06: no extractor ever populated it
    # and no gate read it — a field that always said "no body" was a lie the
    # verifier could one day trust. Body-shape facts need a real parser.)
    raw_snippet: str = ""    # 0-200 char context for debugging
    # A consumer literal that starts with `/api/` glued onto an apiUrl-like
    # head (`${this.apiUrl}/api/x`, `environment.api + '/api/x'`): at runtime
    # that resolves to `/api/api/x` when the base already ends in `/api`
    # (2026-09-06 per-todo-gates audit). Advisory — route_lock logs it. Set
    # ONLY when the base is genuinely UNKNOWN: a base we resolved is folded
    # into `url` below, where the gates judge it instead of guessing.
    double_prefix_suspect: bool = False
    # PRODUCER fact whose method is `ANY` because the registration site does
    # not name a verb (Django urlconf, Go net/http `HandleFunc`) AND the
    # handler that decides the verb is NOT in this diff, so nothing checked
    # the method (2026-09-06 audit2/verbs, critic S-2: a Django producer that
    # serves GET passed every per-todo gate on a `DELETE` contract). `ANY`
    # stays a wildcard for `resolve.routes_agree` — this flag only makes the
    # un-checked verb VISIBLE (verdict detail + a producer_completeness
    # advisory) instead of silently green. Default False so every other extractor and gate is unchanged.
    verb_unverified: bool = False
    # The API base PATH this fact's `url` ALREADY includes, resolved from the
    # diff's environment/config declarations (or a reachable checkout) —
    # e.g. `/api` for `environment.apiUrl = 'https://host/api'`. '' when the
    # call carried no base head, or the base was unknown / site-root. A fact
    # with a base is the URL the BROWSER sends, so `base_url.double_prefix`
    # may be trusted on it (2026-09-06 audit S-1).
    base_url: str = ""


# ─────────────────────────────────────────────────────────────────────
# Framework detection
# ─────────────────────────────────────────────────────────────────────

def detect_framework(project_files: list[str]) -> str:
    """Best-effort framework sniff from a list of project file paths +
    optional package.json contents. Returns one of:
      angular | nextjs | express | nestjs | fastify | unknown
    """
    paths = " ".join(project_files or [])
    # NestJS first because it's a superset of Express patterns.
    if "@nestjs/" in paths or "nest-cli.json" in paths:
        return "nestjs"
    if "angular.json" in paths or "@angular/" in paths:
        return "angular"
    if "next.config" in paths or "/app/api/" in paths or "/pages/api/" in paths:
        return "nextjs"
    if "fastify" in paths.lower():
        return "fastify"
    if "express" in paths.lower():
        return "express"
    return "unknown"


# ─────────────────────────────────────────────────────────────────────
# Diff parsing helpers
# ─────────────────────────────────────────────────────────────────────

# Match unified-diff added lines (start with `+`, not `+++`).
_ADDED_LINE_RE = re.compile(r"^\+(?!\+\+)(.*)$", re.MULTILINE)

# File header in a unified diff: `+++ b/path/to/file.ts`
_FILE_HEADER_RE = re.compile(r"^\+\+\+ b/(.+?)$", re.MULTILINE)


def _added_lines_per_file(unified_diff: str) -> dict[str, list[tuple[int, str]]]:
    """Returns {file_path: [(line_no_in_new_file, line_text), ...]}.

    Line numbers come from hunk headers `@@ -a,b +c,d @@`; the second
    number `c` is the starting line in the NEW file. Best-effort: we
    increment line numbers for context + added lines and skip removed
    lines (which don't appear in the new file).
    """
    out: dict[str, list[tuple[int, str]]] = {}
    if not unified_diff:
        return out

    current_file: Optional[str] = None
    current_lineno: int = 0
    hunk_re = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")

    for raw_line in unified_diff.splitlines():
        # File header
        m_file = re.match(r"^\+\+\+ b/(.+)$", raw_line)
        if m_file:
            current_file = m_file.group(1).strip()
            out.setdefault(current_file, [])
            current_lineno = 0
            continue
        if current_file is None:
            continue
        # Hunk header
        m_hunk = hunk_re.match(raw_line)
        if m_hunk:
            current_lineno = int(m_hunk.group(1))
            continue
        # Skip diff metadata
        if raw_line.startswith("---") or raw_line.startswith("\\"):
            continue
        if raw_line.startswith("-"):
            # Removed line — doesn't exist in new file; don't advance lineno.
            continue
        if raw_line.startswith("+"):
            text = raw_line[1:]  # strip the `+`
            out[current_file].append((current_lineno, text))
            current_lineno += 1
            continue
        # Context line (starts with space) — advance lineno.
        current_lineno += 1

    return out


def _is_typescript_file(path: str) -> bool:
    return path.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"))


# ─────────────────────────────────────────────────────────────────────
# Producer extraction (server-side endpoint registrations)
# ─────────────────────────────────────────────────────────────────────

# Express-style: app.post('/path', handler), router.get('/x/:id', ...)
_EXPRESS_ROUTE_RE = re.compile(
    r"(?:app|router|app\.use|server)\.(get|post|put|patch|delete|head|options)\(\s*"
    r"['\"`](?P<path>[^'\"`]+)['\"`]",
    re.IGNORECASE,
)

# Fastify: fastify.post('/x', { ... })
_FASTIFY_ROUTE_RE = re.compile(
    r"(?:fastify|server)\.(get|post|put|patch|delete|head|options)\(\s*"
    r"['\"`](?P<path>[^'\"`]+)['\"`]",
    re.IGNORECASE,
)

# NestJS decorators: @Get('/path'), @Post(), @Put('foo/:id')
# When the decorator has no string argument, the URL comes from the
# class-level @Controller('prefix') decorator + the method name's
# decorator path. We capture just the per-method portion here.
_NEST_METHOD_DECORATOR_RE = re.compile(
    r"@(Get|Post|Put|Patch|Delete|Head|Options)\(\s*"
    r"(?:['\"`](?P<path>[^'\"`]*)['\"`])?\s*\)",
)

# Next.js App Router exports: export async function POST(request) { ... }
_NEXTJS_METHOD_EXPORT_RE = re.compile(
    r"export\s+(?:async\s+)?function\s+(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s*\(",
)


def _normalize_path(path: str) -> str:
    """Express `/users/:id` → `/users/{id}` so the comparison matches
    the contract's canonical path-template form."""
    if not path:
        return ""
    out = re.sub(r":([A-Za-z_][A-Za-z0-9_]*)", r"{\1}", path)
    if not out.startswith("/"):
        out = "/" + out
    return out


def _nextjs_path_from_file(file_path: str) -> str:
    """Next.js App Router maps `app/api/users/[id]/route.ts` to URL
    `/api/users/{id}`."""
    p = file_path
    for prefix in ("src/app/api/", "app/api/", "src/pages/api/", "pages/api/"):
        if prefix in p:
            after = p.split(prefix, 1)[1]
            # Strip /route.ts or /index.ts trailing segment
            if after.endswith("/route.ts") or after.endswith("/route.js"):
                after = after.rsplit("/", 1)[0]
            elif after.endswith(".ts") or after.endswith(".js"):
                after = after.rsplit(".", 1)[0]
            # Convert [id] → {id}
            after = re.sub(r"\[([^/\]]+)\]", r"{\1}", after)
            return "/" + ("api/" + after).strip("/")
    return ""


# Filename suffixes + the UNAMBIGUOUS test dirs only. `tests/`, `spec/` and
# `e2e/` are feature folders in real apps (`src/e2e/flow.service.ts`, a
# `tests` admin module) — matching them dropped genuine producers/consumers
# (2026-09-06 extractor audit, item t).
_TS_TEST_PATH_RE = re.compile(
    r"(\.(spec|test|e2e-spec|cy|stories)\.[jt]sx?$)|(^|/)(__tests__|__mocks__|cypress)(/|$)",
    re.I)


def _is_test_path(path: str) -> bool:
    """Test/spec/story files neither SERVE nor genuinely CALL routes; a
    `http.get('/v1/test-only')` in a spec is fixture noise, not a consumer."""
    return bool(_TS_TEST_PATH_RE.search(path or ""))


def _is_doc_continuation(text: str) -> bool:
    """A JSDoc/comment CONTINUATION line — `* text`, `*/`, or a `//` line. Not
    a `/*` opener (that one must reach `_blank_comments` so the block it opens
    is blanked) and not code that merely follows a comment."""
    st = (text or "").lstrip()
    if "*/" in st or "/*" in st:
        return False        # a block opener/terminator: `_blank_comments` needs it
    if st.startswith("//"):
        return True
    return st.startswith("*")


def _is_comment_line(text: str) -> bool:
    """A line that is ONLY a comment. `/* note */ this.http.get('/x')` is
    code — the blob-level `_blank_comments` strips the comment part."""
    st = (text or "").lstrip()
    if st.startswith(("//", "*")):
        return True
    if st.startswith("/*"):
        end = st.find("*/")
        return end < 0 or not st[end + 2:].strip()
    return False


# NestJS `@Controller('offers')` prefix — tracked per file so `@Get(':id')`
# yields `/offers/{id}` instead of a prefix-less `/{id}`.
_NEST_CONTROLLER_PREFIX_RE = re.compile(r"@Controller\(\s*(?:['\"`](?P<prefix>[^'\"`]*)['\"`])?\s*\)")


def _blank_producer_comments(added: list) -> list:
    """`[(line_no, text, nest_prefix)]` with every `/* … */` interior and `//`
    tail blanked, run over the ADDED lines as one blob so a block that opens on
    one line and closes on another is handled. Line numbers and the per-line
    Nest prefix are preserved; an unterminated opener blanks only its own line
    (the same rule the consumer side uses)."""
    if not added:
        return added
    blob = "\n".join(t for _n, t, _p in added)
    blanked = _blank_comments(blob).split("\n")
    if len(blanked) != len(added):
        return added                      # defensive: never reshape the list
    return [(n, blanked[i], p) for i, (n, _t, p) in enumerate(added)]


def extract_producer_facts(diff_files: dict[str, str]) -> list[ExtractedHttpFact]:
    """Scan a producer-side diff for endpoint registrations.

    `diff_files` is {file_path: unified_diff_text} — typically taken
    from `git diff -U0 <base>..<head>` or the per-file diff stored on
    the milestone.

    Returns ExtractedHttpFact rows. Empty list when nothing matches.
    """
    facts: list[ExtractedHttpFact] = []
    for file_path, diff_text in diff_files.items():
        if not _is_typescript_file(file_path) or _is_test_path(file_path):
            continue
        if is_deleted_file(diff_text or ""):
            continue
        # NestJS class prefix is POSITIONAL: the last `@Controller('x')` seen
        # ABOVE the decorated method (added or context line), never the last
        # one in the file — a second controller class in the diff must not
        # re-prefix the first's methods (2026-09-06 audit, item u).
        nest_prefix = ""
        added_lines: list[tuple[int, str, str]] = []
        for kind, text, ln_no in diff_lines(diff_text or ""):
            if kind in "-@":
                continue
            cm = _NEST_CONTROLLER_PREFIX_RE.search(text)
            if cm:
                nest_prefix = (cm.group("prefix") or "").strip("/")
            if kind == "+":
                added_lines.append((ln_no, text, nest_prefix))
        # Block-comment interiors are BLANKED, exactly as on the consumer side.
        # The producer walk only dropped comment-ONLY lines, so a route inside
        # `/* … */` passed `endpoint_registered` and finalized GREEN on a route
        # nothing registers (2026-09-06 round-2 critic T3 — the producer twin of
        # the consumer T-1 hole). Offsets are per line, so line numbers survive.
        added_lines = _blank_producer_comments(added_lines)
        for ln_no, ln_text, nest_prefix in added_lines:
            if _is_comment_line(ln_text):
                continue
            # Express / Fastify
            for pat in (_EXPRESS_ROUTE_RE, _FASTIFY_ROUTE_RE):
                m = pat.search(ln_text)
                if m:
                    facts.append(ExtractedHttpFact(
                        role="producer",
                        method=m.group(1).upper(),
                        url=_normalize_path(m.group("path")),
                        file_path=file_path,
                        line_no=ln_no,
                        raw_snippet=ln_text[:200],
                    ))
            # NestJS: `@Get(':id')` / `@Get()` under `@Controller('offers')`.
            m = _NEST_METHOD_DECORATOR_RE.search(ln_text)
            if m and (m.group("path") is not None or nest_prefix):
                mp = (m.group("path") or "").strip("/")
                full = "/" + "/".join(x for x in (nest_prefix, mp) if x)
                facts.append(ExtractedHttpFact(
                    role="producer",
                    method=m.group(1).upper(),
                    url=_normalize_path(full),
                    file_path=file_path,
                    line_no=ln_no,
                    raw_snippet=ln_text[:200],
                ))
            # Next.js App Router
            m = _NEXTJS_METHOD_EXPORT_RE.search(ln_text)
            if m:
                facts.append(ExtractedHttpFact(
                    role="producer",
                    method=m.group(1).upper(),
                    url=_nextjs_path_from_file(file_path),
                    file_path=file_path,
                    line_no=ln_no,
                    raw_snippet=ln_text[:200],
                ))
    return facts


# ─────────────────────────────────────────────────────────────────────
# Consumer extraction (HTTP client calls)
# ─────────────────────────────────────────────────────────────────────

# Angular HttpClient: this.http.post<T>('/url', body) — http may be
# named differently (this.api, this._http, etc.) — match on the
# .post()/.get()/etc. method shape with a string-literal first arg.
_NG_HTTP_RE = re.compile(
    r"\.(get|post|put|patch|delete|head|options)(?:<(?:[^<>]|<(?:[^<>]|<[^<>]*>)*>)+>)?\(\s*"
    r"(?:`(?P<url1>[^`]+)`|['\"](?P<url2>[^'\"]+)['\"])",
    re.IGNORECASE,
)

# Angular's real-world call almost never passes a bare string literal —
# the URL is built from a base member, e.g.
#   this.http.post(this.apiUrl + '/api/settings/supportteam', body, opts)
#   this.http.get(`${this.base}/api/x`, opts)
#   this._http.delete(environment.api + '/users/' + id)
# The bare-literal regex above misses ALL of these (the first arg is an
# expression, not a quote), so extract_consumer_facts returned [] on
# production Angular services — the consumer audit then fell back to the
# PLANNED contract path and reported a false green (prod spec_0e908e6f:
# frontend called /api/settings/supportteam while the backend built
# /api/settings/ticketsupportteam — a 404, shipped "complete"). This
# regex captures the FIRST embedded string literal that carries a path
# (starts with '/'), skipping any `base +` prefix. The template-literal
# `${…}` head is folded to a comparison param downstream by _cmp_key.
_NG_HTTP_CONCAT_RE = re.compile(
    r"\.(get|post|put|patch|delete|head|options)(?:<(?:[^<>]|<(?:[^<>]|<[^<>]*>)*>)+>)?\("
    r"[^,]*?"                                   # base expr (this.apiUrl, env.api…)
    r"(?:`[^`]*?(?P<url1>/[^`]*)`|['\"](?P<url2>/[^'\"]*)['\"])",
    re.IGNORECASE,
)

# axios.post('/url', body)
_AXIOS_RE = re.compile(
    r"\baxios\.(get|post|put|patch|delete|head|options)\(\s*"
    r"['\"`](?P<url>[^'\"`]+)['\"`]",
    re.IGNORECASE,
)

# fetch('/url', { method: 'POST', ... })  — method extracted from the
# options literal in a follow-up step.
_FETCH_RE = re.compile(
    r"\bfetch\(\s*['\"`](?P<url>[^'\"`]+)['\"`]"
    r"(?:\s*,\s*\{(?P<opts>[^}]*)\})?",
)


def _extract_fetch_method(opts_blob: str) -> str:
    """Parse `method: 'POST'` from a fetch options literal. Returns the
    method (uppercased), 'GET' when the literal names no method (the fetch
    default), and '' when it names one that is NOT a string literal
    (`method: verb`) — the verb is unknowable."""
    if not opts_blob:
        return "GET"
    m = re.search(r"\bmethod\s*:\s*(?P<v>['\"`](?P<m>[A-Za-z]+)['\"`]|[^,}\s]+)", opts_blob)
    if not m:
        return "GET"
    return m.group("m").upper() if m.group("m") else ""


# Endpoint-path CONSTANTS (2026-07-22, P1.3). Angular services centralize
# routes in a constants object, e.g.
#   export const AUTH_ENDPOINTS = { REQUEST_OTP: '/account/authenticate-otp', … }
# and call `this.http.post(`${this.base}${AUTH_ENDPOINTS.REQUEST_OTP}`)`. The
# extractor used to capture the RAW template `/${this.base}${AUTH_ENDPOINTS.
# REQUEST_OTP}` → the verifier marked it UNVERIFIABLE (couldn't match/mismatch),
# false-blocked correct code, and burned the repair budget. We build a
# member→path map from the SAME diff (the constants file is part of the change)
# and resolve the call to a concrete path so the treaty check is real.
_CONST_MEMBER_DEF_RE = re.compile(
    r"""(?P<key>\b[A-Za-z_]\w*)\s*[:=]\s*['"`](?P<path>/[^'"`]*)['"`]"""
)
# `export const NAME = '/path'` — importable by BARE name from another file.
_EXPORT_CONST_RE = re.compile(
    r"""\bexport\s+const\s+(?P<key>[A-Za-z_$][\w$]*)\s*(?::\s*[^=]+?)?=\s*['"`](?P<path>/[^'"`]*)['"`]""")
_EXPORT_KEY = "export:"
_TEMPLATE_GROUP_RE = re.compile(r"\$\{(?P<inner>[^}]+)\}")
# Angular's runtime path-param substitution: CONST.replace('{id}', String(id)) (prod newpanel,
# spec_7866 2026-08-18). The STATIC route is the const and the treaty names the SAME {param},
# so the whole .replace(...) call is noise to the endpoint check. It MUST be stripped BEFORE
# _TEMPLATE_GROUP_RE runs: the literal } inside '{id}' closes the ${...} group early and the
# call tail leaks out as a garbage path -> a false WRONG endpoint (RED) + wasted repair. Two
# levels of nested parens are handled; chained .replace().replace() strips left-to-right.
# Branches have disjoint first chars ([^()] vs '(') -> no catastrophic backtracking.
_REPLACE_CALL_RE = re.compile(
    r"\.replace\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)")


def _file_const_map(file_path: str, diff_text: str) -> dict[str, str]:
    """`_build_endpoint_const_map` for ONE file. A same-file `const url =
    '/api/x'` must win over a cross-file collision on the same member name
    (two services each declaring their own `url`) — the global map folds the
    collision to '' and `fetch(url)` in both files went unresolved."""
    return _build_endpoint_const_map({file_path: diff_text})


# `const api = axios.create({ baseURL: '/api/v1', … })` / `this.client =
# axios.create({ baseURL: env.api + '/v2' })` — every call on that instance
# is RELATIVE to its baseURL; the treaty check saw `api.get('/users')` as a
# bare `/users` and agreed with any `/…/users` (2026-09-06 extractor audit).
_AXIOS_CREATE_RE = re.compile(
    r"(?P<var>[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)\s*=\s*(?:axios|Axios)\.create\s*\(")
_BASEURL_RE = re.compile(r"\bbaseURL\s*:\s*")


def _instance_prefixes(blob: str, const_map: dict, local_map: dict | None = None) -> dict[str, str]:
    """instance-name (last identifier) → baseURL PATH (host stripped, '' when
    the base is a root or unresolved) from every `axios.create` in the blob."""
    out: dict[str, str] = {}
    for m in _AXIOS_CREATE_RE.finditer(blob):
        cfg = _first_arg(blob, m.end())
        bm = _BASEURL_RE.search(cfg)
        if not bm:
            continue
        expr = _first_arg(cfg, bm.end())
        base = _path_of_absolute(_eval_url_expr(expr, const_map, local_map)).rstrip("/")
        out[_recv_name(m.group("var"))] = base if base and base != "/" else ""
    return out


# `client.request('POST', '/x', …)` / `this.http.request<T>('put', url)` —
# the verb is the FIRST argument, the URL the second.
_REQUEST_VERB_RE = re.compile(
    r"(?P<recv>[A-Za-z_$][\w$]*(?:\s*[.?]\s*[A-Za-z_$][\w$]*)*)?\s*"
    r"\.request(?:<(?:[^<>]|<(?:[^<>]|<[^<>]*>)*>)+>)?\s*\(\s*['\"`](?P<verb>get|post|put|patch|delete|head|options)['\"`]\s*,\s*",
    re.IGNORECASE)
# `axios({ url: '/x', method: 'post' })` / `axios.request({ … })` /
# `$http({ … })` / `this.http.request({ … })` — a config object.
_CONFIG_CALL_RE = re.compile(
    r"(?:\baxios(?:\.request)?|\$http|\.request(?:<(?:[^<>]|<(?:[^<>]|<[^<>]*>)*>)+>)?)\s*\(\s*(?=\{)")
_CFG_URL_RE = re.compile(r"(?:^|[{,\s])url\s*(?::\s*|(?=\s*[,}]))")
_CFG_METHOD_RE = re.compile(r"(?:^|[{,\s])method\s*:\s*['\"`](?P<m>[A-Za-z]+)['\"`]")


def _config_object_call(cfg: str) -> tuple[str, str]:
    """(METHOD, url_expr) from a request-config object literal; `url` may be
    the ES6 shorthand (`{ url, method }`) → the expression is `url` itself."""
    um = _CFG_URL_RE.search(cfg)
    if not um:
        return "", ""
    expr = _first_arg(cfg, um.end()) if cfg[um.end() - 1:um.end()] in ": \t" and ":" in cfg[um.start():um.end()] else "url"
    mm = _CFG_METHOD_RE.search(cfg)
    return (mm.group("m").upper() if mm else "GET"), expr.strip()


def _build_endpoint_const_map(diff_files: dict[str, str]) -> dict[str, str]:
    """member-name → literal path, harvested from ALL added lines across the
    consumer diff (object-literal members + `const X = '/path'`). Keyed by the
    LAST identifier so `AUTH_ENDPOINTS.REQUEST_OTP` resolves via `REQUEST_OTP`."""
    cmap: dict[str, str] = {}
    for file_path, diff_text in (diff_files or {}).items():
        # A spec's fixture constants (`const url = '/api/from-test'`) must
        # never resolve a production call (2026-09-06 audit, item q).
        if not _is_typescript_file(file_path) or _is_test_path(file_path):
            continue
        for _ln_no, ln_text in added_lines_for(file_path, diff_text or ""):
            if _is_comment_line(ln_text):
                continue
            em = _EXPORT_CONST_RE.search(ln_text)
            if em:
                # A TOP-LEVEL exported const (`export const DELETE_USER_ENDPOINT
                # = '/v1/users/{id}'`) is importable by name: a BARE identifier
                # in another file resolves through it (2026-09-06 merge: the
                # same-file-only rule for bare identifiers dropped the OTP/
                # replace() shape that imports its route constants). Kept apart
                # from the MEMBER map so an object KEY never resolves a bare name.
                ekey = _EXPORT_KEY + em.group("key")
                cmap[ekey] = "" if (ekey in cmap and cmap[ekey] != em.group("path")) else em.group("path")
            for m in _CONST_MEMBER_DEF_RE.finditer(ln_text):
                key, path = m.group("key"), m.group("path")
                if key in cmap and cmap[key] != path:
                    # Two different literals share the member name
                    # (`API.NDO.CURRENT` vs `API.COURSES.CURRENT`): the name
                    # alone no longer identifies a route → unresolved, never
                    # a confident wrong path (2026-09-06 extractor audit).
                    cmap[key] = ""
                else:
                    cmap.setdefault(key, path)
    _tsd.arrow_members(diff_files, cmap)      # P2b: URL-builder members
    _tsd.getter_members(diff_files, cmap)     # get xUrl { return base + CONST }
    return cmap


# An interpolated head that is the API ROOT, not a path segment: `${this.base}`,
# `${environment.apiUrl}`, `${API_URL}`, `${this.http.baseHref}` … Folded to ''
# (suffix comparison downstream handles a missing root). Anything else that is
# unresolved (`${id}`, `${offer.id}`, `${encodeURIComponent(x)}`) is a runtime
# PATH PARAM and folds to `{p}` — never to '' (2026-09-05 spec_66215abea: the
# old '' collapse turned `${base}/${id}` into a bare `/` and a sibling literal
# into `/id`, and route_lock judged the todo on that garbage).
_BASE_HEAD_RE = re.compile(
    r"(url|uri|base|api|host|origin|prefix|root|endpoint|server|domain|href)",
    re.IGNORECASE)
_BASE_WORDS = frozenset({"url", "uri", "base", "baseurl", "apiurl", "api", "host",
                         "origin", "prefix", "root", "endpoint", "server", "domain",
                         "href", "basehref"})
_PARAM_TAIL_WORDS = frozenset({"id", "ids", "key", "slug", "code", "name", "no",
                               "number", "param", "value", "type", "status", "uid",
                               "guid", "token"})


def _is_base_ident(ident: str) -> bool:
    """`apiUrl`, `environment.api`, `BASE_URL`, `courseUrl` name an API ROOT;
    `originId`, `slug`, `encodeURIComponent(x)` name a PARAM. Decided on the
    identifier's camel/snake tokens, last token first (the old substring test
    read `uri` inside `encodeURIComponent` and dropped the segment)."""
    words = [w for w in re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ",
                               (ident or "").replace("_", " ")).lower().split() if w]
    if not words:
        return False
    if words[-1] in _PARAM_TAIL_WORDS:
        return False
    return any(w in _BASE_WORDS for w in words)


# A same-file `const url = '/api/x'` / `let path = '/y'` declaration — the ONLY
# source a BARE identifier (`fetch(url)`) resolves from. The member map above
# is for MEMBER access (`API.X`, `this.url`): an object-literal KEY named `url`
# in another file must never resolve a local `url` (2026-09-06 audit, item q).
_LOCAL_DECL_RE = re.compile(
    r"\b(?:const|let|var)\s+(?P<key>[A-Za-z_$][\w$]*)\s*(?::\s*[^=]+?)?=\s*['\"`](?P<path>/[^'\"`]*)['\"`]")


def _local_decl_map(diff_text: str) -> dict[str, str]:
    """identifier → literal path from this file's own const/let/var
    declarations (added + context lines); a name declared twice with
    different literals resolves to nothing."""
    out: dict[str, str] = {}
    for kind, text, _no in diff_lines(diff_text or ""):
        if kind in "-@" or _is_comment_line(text):
            continue
        for m in _LOCAL_DECL_RE.finditer(text):
            key, path = m.group("key"), m.group("path")
            out[key] = "" if (key in out and out[key] != path) else out.get(key, path)
    return out


def _resolve_token(tok: str, const_map: dict | None, local_map: dict | None) -> str:
    """The literal path a URL token names, '' when unknown. `A.B.C` / `A[k].C`
    resolve through the MEMBER map by their last member; a bare identifier
    resolves ONLY through the same-file declaration map."""
    t = _REPLACE_CALL_RE.sub("", tok or "").strip().split("(")[0].strip()
    if not t:
        return ""
    if "." in t or "[" in t:
        member = t.split(".")[-1].split("[")[0].strip()
        val = (const_map or {}).get(member) or ""
    else:
        val = (local_map or {}).get(t) or (const_map or {}).get(_EXPORT_KEY + t) or ""
    return val or (_tsd.helper_path_arg(tok, const_map, local_map) if "(" in (tok or "") else "")


def _sub_template_groups(raw: str, repl) -> str:
    """Replace every TOP-LEVEL `${…}` group of a template literal with
    `repl(inner, is_leading)`. Depth-aware: `${a(`${b}`)}` is ONE group — the
    regex form ended it at the first `}` and leaked the tail (`)}`) into the
    path (2026-09-06 audit, item o)."""
    out: list[str] = []
    i, n = 0, len(raw)
    while i < n:
        if not raw.startswith("${", i):
            out.append(raw[i])
            i += 1
            continue
        j, depth, quote = i + 2, 1, ""
        while j < n and depth:
            c = raw[j]
            if quote:
                if c == "\\":
                    j += 2
                    continue
                if c == quote:
                    quote = ""
            elif c in "'\"`":
                quote = c
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
            j += 1
        inner = raw[i + 2:j - 1] if depth == 0 else raw[i + 2:]
        out.append(repl(inner, i == 0))
        i = j
    return "".join(out)


def _resolve_url_constants(url: str, const_map: dict[str, str],
                           local_map: dict[str, str] | None = None) -> str:
    """Resolve `${…CONST.MEMBER…}` template heads and bare `CONST.MEMBER`
    references to their literal path using `const_map` (member access) and
    `local_map` (bare same-file declarations). Base heads (`${this.base}`,
    `${environment.api}`, the leading group) collapse to '' (they're the API
    root — path-suffix comparison downstream handles them); every OTHER
    unresolved group is a path param and folds to `{p}`."""
    if not url:
        return url
    const_map = const_map or {}

    # Drop runtime `.replace('{id}', …)` param substitutions first (see
    # `_REPLACE_CALL_RE`) so the const's static `{param}` path survives the
    # `${…}` resolution instead of being mangled by the `}` inside `'{id}'`.
    url = _REPLACE_CALL_RE.sub("", url)

    def _repl_group(inner: str, leading: bool) -> str:
        inner = inner.strip()
        val = _resolve_token(inner, const_map, local_map)
        if val:
            return val
        if leading:
            return ""          # the leading group is the API root / base href
        if "(" in inner:
            return "{p}"       # `${encodeURIComponent(slug)}` — a runtime param
        member = inner.split(".")[-1].split("[")[0].split("(")[0].strip()
        return "" if _is_base_ident(member) else "{p}"

    out = _sub_template_groups(url, _repl_group)
    # bare `X.MEMBER` (concatenation form) where MEMBER is known.
    out = re.sub(
        r"\b[A-Za-z_]\w*\.(?P<m>[A-Za-z_]\w*)\b",
        lambda m: const_map.get(m.group("m"), m.group(0)),
        out,
    )
    out = re.sub(r"/{2,}", "/", "/" + out.lstrip("/")) if out else out
    return out


# Call whose FIRST argument is a bare constant reference (no string literal at
# all): `this.http.post(NDO.create, body)`, `this.http.get(NDO.update.replace(
# '{id}', id))`. Invisible to the literal regexes above → the treaty check saw
# NOTHING for a consumer that wired every call through its endpoints file.
_NG_HTTP_MEMBER_RE = re.compile(
    r"\.(get|post|put|patch|delete|head|options)(?:<(?:[^<>]|<(?:[^<>]|<[^<>]*>)*>)+>)?\(\s*"
    r"(?P<expr>[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)+)\s*(?:\.replace\(|[,)])",
    re.IGNORECASE,
)


def _resolve_member_expr(expr: str, const_map: dict[str, str]) -> str:
    """`NDO.create` → the const's literal path, '' when unknown."""
    member = (expr or "").strip().split(".")[-1].split("[")[0].strip()
    return (const_map or {}).get(member, "")


def _is_route_fact(url: str) -> bool:
    """A consumer fact must name at least one STATIC segment; a bare param /
    root (`/{p}`, `/`) carries no route information and is dropped rather than
    emitted as a garbage call the gates would judge the todo on."""
    from v2.contracts.resolve import is_param_only_path  # noqa: PLC0415
    return not is_param_only_path(url)


# The receiver chain consumes `?.` (optional chaining) so `this.http?.get(…)`
# names its receiver instead of matching as a receiver-less `.get(` (2026-09-06
# audit, item n).
_CALL_RE = re.compile(
    r"(?P<recv>[A-Za-z_$][\w$]*(?:\s*(?:\?\.|[.?])\s*[A-Za-z_$][\w$]*|\[[^\]]*\])*)?\s*"
    r"\??\.(?P<verb>get|post|put|patch|delete|head|options)(?:<(?:[^<>]|<(?:[^<>]|<[^<>]*>)*>)+>)?\s*\(",
    re.IGNORECASE,
)
_FETCH_CALL_RE = re.compile(r"\bfetch\s*\(")
# Receivers that are NEVER an HTTP client (their `.get('x')` reads a map/form/
# param/cache) — `paramMap.get('id')` was a consumer fact `GET /id` and the
# treaty verifier judged the frontend on it (2026-09-06 extractor audit).
_NON_HTTP_RECEIVERS = frozenset({
    "parammap", "queryparammap", "queryparams", "form", "formgroup", "controls",
    "headers", "params", "cache", "storage", "localstorage", "sessionstorage",
    "translate", "translateservice", "i18n", "map", "set", "searchparams",
    "cookies", "cookieservice", "store", "config", "env", "route", "snapshot",
    "formdata", "state", "meta", "attrs", "props", "element", "el", "dom",
    "registry", "container", "injector", "ref", "prefs", "settings", "dict",
    "collection", "weakmap", "lru", "memo",
    # Express/Fastify apps and routers REGISTER `.get('/x', h)` (producer
    # side), a redis/kv/ctx `.get('/key')` reads a store, `req`/`res`/a
    # `requests` map never call out (2026-09-06 audit, item n).
    "ctx", "context", "redis", "kv", "router", "app", "server", "fastify",
    "express", "req", "res", "requests",
})
# An UNKNOWN receiver handing over a `/` literal is an HTTP client only when
# its camel/snake tokens carry an HTTP word (`this.apiGateway`, `my_backend`),
# or when the argument resolved through the endpoint const map.
_HTTP_WORDS = frozenset({"http", "https", "api", "client", "axios", "rest", "fetch",
                         "request", "backend", "gateway", "transport", "service"})


def _looks_http(raw_recv: str) -> bool:
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ",
                   (raw_recv or "").replace("_", " ").replace("$", " ")).lower().split()
    return any(w in _HTTP_WORDS for w in words)


def _arg_uses_const(arg: str, const_map: dict | None, local_map: dict | None) -> bool:
    """True when any identifier chain of the argument resolves through the
    endpoint const map / same-file declarations."""
    for m in re.finditer(r"[A-Za-z_$][\w$]*(?:\s*\.\s*[A-Za-z_$][\w$]*)*", arg or ""):
        if _resolve_token(m.group(0), const_map, local_map):
            return True
    return False


def _split_ternary(arg: str) -> list[str]:
    """`cond ? '/a' : '/b'` → ['/a', '/b'] (each branch is evaluated on its
    own — one fact per branch); any other expression → [arg]. Top-level only:
    `?.` / `??` and anything inside quotes, templates or brackets are opaque."""
    depth, quote, q_pos = 0, "", -1
    i, n = 0, len(arg)
    while i < n:
        c = arg[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = ""
        elif c in "'\"`":
            quote = c
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif depth == 0 and c == "?" and arg[i + 1:i + 2] not in (".", "?") and arg[i - 1:i] != "?":
            q_pos = i
        elif depth == 0 and c == ":" and q_pos >= 0:
            return _split_ternary(arg[q_pos + 1:i]) + _split_ternary(arg[i + 1:])
        i += 1
    return [arg.strip()]
_HTTP_RECEIVERS = frozenset({
    "http", "httpclient", "_http", "client", "api", "apiservice", "apiclient",
    "axios", "rest", "restclient", "request", "fetcher", "ajax", "backend",
    "httpservice", "instance", "gateway", "transport",
})


def _first_arg(blob: str, start: int) -> str:
    """The text of the first call argument beginning at blob[start] (right
    after the opening paren): stops at a top-level `,` or the closing paren.
    Quote/template/paren-aware so a prettier-wrapped multi-line call or a
    `${fn(a, b)}` hole does not cut the argument short."""
    depth = 0
    i, n = start, len(blob)
    quote = ""
    tmpl_depth: list[int] = []
    while i < n:
        ch = blob[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if quote == "`" and ch == "$" and blob[i + 1:i + 2] == "{":
                tmpl_depth.append(depth)
                depth += 1
                quote = ""
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in "'\"`":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            if tmpl_depth and depth - 1 == tmpl_depth[-1] and ch == "}":
                tmpl_depth.pop()
                depth -= 1
                quote = "`"
                i += 1
                continue
            if depth == 0:
                return blob[start:i]
            depth -= 1
        elif ch == "," and depth == 0:
            return blob[start:i]
        i += 1
    return blob[start:]


def _call_literal_arg(tok: str) -> str:
    """The first argument of a helper call token (`this.url('/x')`,
    `buildUrl(`/x/${id}`)`) when it carries a quoted PATH; '' otherwise."""
    k = tok.find("(")
    if k < 0:
        return ""
    inner = _first_arg(tok, k + 1)
    return inner if ("/" in inner and any(q in inner for q in "'\"`")) else ""


def _eval_url_expr(expr: str, const_map: dict, local_map: dict | None = None) -> str:
    """Evaluate a URL-building first argument: `'lit' + id + '/x'`,
    `` `${base}/v1/x/${id}` ``, `API.NDO.CURRENT`, `this.base + API.X`,
    `env.apiUrl + '/api/x'`. Literal pieces keep their text (templates go
    through `_resolve_url_constants`); a non-literal piece is the API root when
    it leads (''), a known const's path, or a runtime param (`{p}`)."""
    pieces: list[str] = []
    i, n = 0, len(expr)
    idx = 0
    while i < n:
        ch = expr[i]
        if ch.isspace() or ch == "+":
            i += 1
            continue
        if ch in "'\"":
            j = i + 1
            while j < n and expr[j] != ch:
                j += 2 if expr[j] == "\\" else 1
            pieces.append(expr[i + 1:j])
            i = j + 1
            idx += 1
            continue
        if ch == "`":
            j, depth = i + 1, 0
            while j < n:
                if expr[j] == "\\":
                    j += 2
                    continue
                if expr[j] == "$" and expr[j + 1:j + 2] == "{":
                    depth += 1
                    j += 2
                    continue
                if expr[j] == "}" and depth:
                    depth -= 1
                elif expr[j] == "`" and not depth:
                    break
                j += 1
            raw = expr[i + 1:j]
            resolved = _resolve_url_constants(raw, const_map, local_map)
            if idx > 0 and raw.startswith("${"):
                # a leading group in a NON-leading template piece is a param,
                # not the API root — re-fold what _resolve_url_constants
                # collapsed to ''.
                head = _TEMPLATE_GROUP_RE.match(raw)
                if head and not const_map.get(head.group("inner").split(".")[-1].strip()):
                    resolved = "{p}" + (resolved or "")
            pieces.append(resolved)
            i = j + 1
            idx += 1
            continue
        # expression token: up to a top-level `+`
        j, depth = i, 0
        while j < n:
            c = expr[j]
            if c in "([{":
                depth += 1
            elif c in ")]}":
                depth -= 1
            elif c == "+" and depth == 0:
                break
            elif c in "'\"`" and depth == 0:
                break
            j += 1
        tok = _REPLACE_CALL_RE.sub("", expr[i:j]).strip()   # drop `.replace('{id}', x)`
        i = j
        if not tok:
            continue
        member = tok.split(".")[-1].split("[")[0].split("(")[0].strip()
        val = _resolve_token(tok, const_map, local_map)
        wrapped = _call_literal_arg(tok) if "(" in tok else ""
        if val:
            pieces.append(val)
        elif wrapped:
            # `this.http.get(this.url('/x'))` — a helper wrapping the literal.
            pieces.append(_eval_url_expr(wrapped, const_map, local_map))
        elif idx == 0:
            pieces.append("")                      # base / API root
        elif "(" in tok:
            pieces.append("{p}")
        else:
            pieces.append("" if _is_base_ident(member) else "{p}")
        idx += 1
    out = "".join(pieces)
    out = _REPLACE_CALL_RE.sub("", out)
    out = re.sub(r"/{2,}", "/", out)
    return out


# Accepts the COLLAPSED form too (`/http:/host/x`): `_resolve_url_constants`
# folds `//` → `/` and prepends `/` before the host is stripped.
_ABSOLUTE_URL_RE = re.compile(r"^/?[a-z][a-z0-9+.-]*:/{1,2}(?P<host>[^/]*)(?P<path>/.*)?$", re.I)
_OWN_HOST_RE = re.compile(
    r"^(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\]|\{p\})?(?::(?:\d+|\{p\}))?$", re.I)


def _path_of_absolute(url: str) -> str:
    """`https://host/v1/x` → `/v1/x` regardless of host (used for an axios
    instance's baseURL, which is a prefix, never a fact)."""
    u = (url or "").strip()
    m = _ABSOLUTE_URL_RE.match(u)
    return (m.group("path") or "/") if m else u


def _strip_scheme_host(url: str) -> str:
    """`http://localhost:3000/v1/x` / `http://${host}/v1/x` → `/v1/x`. An
    absolute URL whose host is a CONCRETE third party (`https://api.stripe.com/
    v1/charges`) is not a call to the project's own backend and yields '' —
    it must never become a route fact the gates judge a todo on (2026-09-06
    audit, item v)."""
    u = (url or "").strip()
    m = _ABSOLUTE_URL_RE.match(u)
    if not m:
        return u
    if not _OWN_HOST_RE.match(m.group("host") or ""):
        return ""
    return m.group("path") or "/"


def _recv_last(recv: str) -> str:
    """The last identifier of a receiver chain, case preserved."""
    parts = [p for p in re.split(r"[.?\[\]\s]+", (recv or "").strip()) if p]
    return parts[-1] if parts else ""


_DOUBLE_PREFIX_HEAD_RE = re.compile(
    r"^\s*(?:`\$\{(?P<t_head>[^}]*)\}(?P<t_lit>/[^`$]*)"
    r"|(?P<c_head>[A-Za-z_$][\w$.?\[\]]*)\s*\+\s*['\"`](?P<c_lit>/[^'\"`$]*))",
)


def _is_double_prefix_suspect(arg: str, const_map: dict,
                              local_map: dict | None = None) -> bool:
    """True when the call's first argument is `<apiUrl-like head>` + a literal
    that starts with `/api/` AND the head's value is UNKNOWN: the head names an
    API ROOT (so it may already end in `/api`) and the literal would repeat it.

    Fires ONLY as a last resort (2026-09-06 audit item 3). A head whose path we
    resolved — an endpoint constant in the member map, a same-file `const base =
    '/api'`, or an environment/config base (`base_url.bases_from_diff`) — is not
    a suspect: its URL is folded into the fact, so the gates judge the real
    route instead of logging a guess about it."""
    m = _DOUBLE_PREFIX_HEAD_RE.match(arg or "")
    if not m:
        return False
    head = (m.group("t_head") or m.group("c_head") or "").strip()
    lit = (m.group("t_lit") or m.group("c_lit") or "")
    if not lit.lower().startswith("/api/"):
        return False
    member = head.split(".")[-1].split("[")[0].split("(")[0].strip()
    if not member or _resolve_token(head, const_map, local_map):
        return False
    return _is_base_ident(member)


def _recv_name(recv: str) -> str:
    return _recv_last(recv).lower()


def _with_instance_prefix(url: str, arg: str, recv: str, prefixes: dict) -> str:
    """Prepend the receiver's `axios.create({ baseURL })` path to a RELATIVE
    call url; an absolute `https://…` argument ignores the instance base."""
    base = (prefixes or {}).get(recv, "")
    if not base or "://" in arg or url.lower().startswith(base.lower() + "/"):
        return url
    return base + ("" if url.startswith("/") else "/") + url


def _unterminated_block_end(blob: str, start: int) -> int:
    """Where an UNCLOSED `/*` stops when the closer is not in the blob.

    The added lines of a diff can open a block comment whose `*/` lives on a
    CONTEXT line outside the hunk. Blanking to end-of-blob then erases every
    real call below it; leaving the opener unblanked resurrects the commented-
    out call as a fact (2026-09-06 audit T-1). Split the difference on the
    Blank the opener's OWN line and resume code. The `*` continuation lines
    that used to be consumed here are already dropped before the blob is built
    (a documented route became a consumer fact, and an apostrophe in that prose
    desynced the quote scanner — 2026-09-06 round-2 skeptic), so the opener is
    all that is left to blank; blanking to end-of-blob instead would erase every
    real call below a JSDoc block whose `*/` is a context line."""
    end = blob.find("\n", start)
    return len(blob) if end < 0 else end


def _blank_comments(blob: str) -> str:
    """`/* … */` interiors and `// …` tails replaced by spaces (newlines and
    offsets preserved so line mapping still holds), quote-aware: a `//` inside
    `'http://x'` is a URL, not a comment (2026-09-06 audit, item r). An
    unterminated `/*` stops at `_unterminated_block_end`, never at EOF."""
    out = list(blob)
    i, n, quote = 0, len(blob), ""
    while i < n:
        c = blob[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = ""
            i += 1
            continue
        if c in "'\"`":
            quote = c
            i += 1
            continue
        if blob.startswith("//", i):
            j = blob.find("\n", i)
            j = n if j < 0 else j
            out[i:j] = [" "] * (j - i)
            i = j
            continue
        if blob.startswith("/*", i):
            j = blob.find("*/", i + 2)
            j = _unterminated_block_end(blob, i) if j < 0 else j + 2
            out[i:j] = [(" " if ch != "\n" else "\n") for ch in blob[i:j]]
            i = j
            continue
        i += 1
    return "".join(out)


def _consumer_call_facts(blob: str, line_of, file_path: str,
                         const_map: dict, prefixes: dict | None = None,
                         local_map: dict | None = None,
                         base_map: dict | None = None) -> list[ExtractedHttpFact]:
    from v2.contracts.base_url import head_base as _head_base  # noqa: PLC0415
    facts: list[ExtractedHttpFact] = []
    seen: set = set()
    prefixes = prefixes if prefixes is not None else _instance_prefixes(blob, const_map, local_map)

    def _emit(method: str, url: str, start: int, arg: str = "",
              base: str = "", base_known: bool = False) -> None:
        ln_no = line_of(start)
        key = (method, url, ln_no)
        if key in seen:
            return
        seen.add(key)
        facts.append(ExtractedHttpFact(
            role="consumer", method=method, url=_normalize_path(url),
            file_path=file_path, line_no=ln_no,
            raw_snippet=blob[start:start + 200].split("\n")[0][:200],
            double_prefix_suspect=(
                not base_known and _is_double_prefix_suspect(arg, const_map, local_map)),
            base_url=base,
        ))

    def _urls(arg: str) -> list[tuple[str, str, bool]]:
        """Every `(route_path, base_path, base_known)` the first argument can
        evaluate to (one per ternary branch), third-party hosts and param-only
        paths dropped. A KNOWN base is glued back on: `${environment.apiUrl}
        /api/offers` with `apiUrl = 'https://host/api'` is the URL the browser
        sends, `/api/api/offers` — not the `/api/offers` the old fold produced
        (2026-09-06 audit S-1)."""
        out = []
        for branch in _split_ternary(arg):
            pre, base, known = _head_base(
                branch, base_map, lambda t: _resolve_token(t, const_map, local_map))
            url = _strip_scheme_host(_eval_url_expr(branch, const_map, local_map))
            if pre and url.startswith("/"):
                url = pre + url
            if url and _is_route_fact(url):
                out.append((url, base, known))
        return out

    for m in _CALL_RE.finditer(blob):
        raw_recv = _recv_last(m.group("recv") or "")
        recv = raw_recv.lower()
        if recv in _NON_HTTP_RECEIVERS or recv.startswith("pending"):
            continue
        arg = _first_arg(blob, m.end())
        if not arg.strip():
            continue
        # A receiver we cannot name as an HTTP client must at least be
        # handing over a PATH: `cache.get('offers')` / `form.get('email')`
        # carry no `/` (and no template) in the argument — and even then it
        # counts only when its name carries an HTTP word or the argument
        # resolved through the endpoint constants (item n).
        if recv not in _HTTP_RECEIVERS and recv not in prefixes \
                and not _arg_uses_const(arg, const_map, local_map):
            if "/" not in arg and "`" not in arg:
                continue
            if not _looks_http(raw_recv):
                continue
        for url, base, known in _urls(arg):
            _emit(m.group("verb").upper(), _with_instance_prefix(url, arg, recv, prefixes),
                  m.start(), arg, base, known)
    # `client.request('POST', url)` — verb first, url second.
    for m in _REQUEST_VERB_RE.finditer(blob):
        recv = _recv_name(m.group("recv") or "")
        arg = _first_arg(blob, m.end())
        for url, base, known in _urls(arg):
            _emit(m.group("verb").upper(), _with_instance_prefix(url, arg, recv, prefixes),
                  m.start(), arg, base, known)
    # `axios({ url, method })` / `.request({ url: …, method: … })`.
    for m in _CONFIG_CALL_RE.finditer(blob):
        cfg = _first_arg(blob, m.end())
        method, expr = _config_object_call(cfg)
        if not expr:
            continue
        for url, base, known in _urls(expr):
            _emit(method, url, m.start(), expr, base, known)
    for m in _FETCH_CALL_RE.finditer(blob):
        arg = _first_arg(blob, m.end())
        after = m.end() + len(arg)
        method = "GET"
        if blob[after:after + 1] == ",":
            # The verb comes ONLY from fetch's own second argument — an object
            # literal; `fetch(url, opts)` names no verb the diff can see, and a
            # `{ method: … }` further down the blob is some other call's
            # (2026-09-06 audit, item s).
            second = _first_arg(blob, after + 1).strip()
            if not second.startswith("{"):
                continue
            method = _extract_fetch_method(second)
            if not method:
                continue
        for url, base, known in _urls(arg):
            _emit(method, url, m.start(), arg, base, known)
    facts.sort(key=lambda f: (f.line_no, f.method, f.url))   # source order, not pass order
    return facts


def extract_consumer_facts(diff_files: dict[str, str],
                           workspace_roots=()) -> list[ExtractedHttpFact]:
    """Scan a consumer-side diff for HTTP client calls. The ADDED lines of
    each file are joined into one blob so a prettier-wrapped call spanning
    lines is one call; comments are blanked in the blob and test files are
    ignored.

    `workspace_roots` (optional): checkout directories to read the project's
    API base from when the diff does not declare it — see
    `base_url.WORKSPACE_BASE_FILES` for the exact list of files consulted and
    `base_url.roots_for` for how a root is located. Default: diff only."""
    facts: list[ExtractedHttpFact] = []
    from v2.contracts import base_url as _bu  # noqa: PLC0415
    _const_map = _build_endpoint_const_map(diff_files)
    _shared = _bu.shared_base_files(diff_files)
    _base_map = _bu.bases_from_diff(_shared)
    if workspace_roots:
        # The diff is NEWER than the checkout — a todo that just repointed
        # `environment.apiUrl` must win over the file on disk.
        _base_map = {**_bu.bases_from_workspace(workspace_roots), **_base_map}
    for file_path, diff_text in diff_files.items():
        if not _is_typescript_file(file_path) or _is_test_path(file_path):
            continue
        # `added_lines_for`: a DELETED file (`+++ /dev/null`) yields nothing —
        # the old whole-file fallback resurrected its removed calls (item m).
        #
        # Comment lines are NOT pre-filtered (2026-09-06 audit T-1): dropping
        # them stripped a bare `/*` opener before the blob was built, so
        # `_blank_comments` never saw the block start and every INTERIOR line
        # was read as live code — a commented-out `this.http.get('/old')`
        # became a fact, a false route_lock violation and a finalize
        # DIVERGENCE on a correct diff. `_blank_comments` does ALL the
        # blanking now, quote-aware and with the block structure intact.
        # A JSDoc CONTINUATION line (`*`) is still dropped before the blob is
        # built: the diff shows only ADDED lines, so a `/**` block's opener may
        # sit outside the hunk and `_blank_comments` would then read the prose
        # as live code — a documented route became a consumer fact, and an
        # apostrophe in that prose desynced the quote scanner so a genuinely
        # commented-out call below it went live too (2026-09-06 round-2
        # skeptic). Only the `/*` OPENER is left in, so the block structure
        # `_blank_comments` needs is intact.
        added_lines = [(n, t) for n, t in added_lines_for(file_path, diff_text or "")
                       if not _is_doc_continuation(t)]
        if not added_lines:
            continue
        offsets: list[int] = []
        parts: list[str] = []
        pos = 0
        for _n, t in added_lines:
            offsets.append(pos)
            parts.append(t)
            pos += len(t) + 1
        blob = _blank_comments("\n".join(parts))

        def _line_of(off: int, _offsets=offsets, _lines=added_lines) -> int:
            import bisect  # noqa: PLC0415
            k = bisect.bisect_right(_offsets, off) - 1
            return _lines[max(k, 0)][0]

        # Same-file constants win over a cross-file name collision; the
        # axios instances are scoped to the file that creates them (added +
        # context lines, so an instance declared above the hunk still counts).
        file_map = {**_const_map, **{k: v for k, v in _file_const_map(file_path, diff_text).items() if v}}
        local_map = _local_decl_map(diff_text or "")
        _tsd.local_expr_decls(diff_text or "", file_map, local_map)   # P2b: const url = base + CONST..
        ctx_blob = _blank_comments("\n".join(t for k, t, _n in diff_lines(diff_text or "") if k in "+ "))
        prefixes = _instance_prefixes(ctx_blob or blob, file_map, local_map)
        # A base declared in THIS file (a service's own `baseUrl = '…'`, added
        # or context) outranks the cross-file map, same rule as `file_map`.
        base_map = _bu.file_base_map(_base_map, _shared, diff_files, file_path, diff_text)
        facts.extend(_consumer_call_facts(blob, _line_of, file_path, file_map,
                                          prefixes, local_map, base_map))
    return facts


# ─────────────────────────────────────────────────────────────────────
# Verdicts — match extracted facts against a Contract
# ─────────────────────────────────────────────────────────────────────

def _http_paths_equivalent(a: str, b: str) -> bool:
    """Path-template agreement — the ONE shared rule (`resolve.paths_agree`):
    case-insensitive, param-name agnostic, query/host stripped, and tolerant
    of a controller-prefix difference. Every adapter's per-todo verdict used a
    private exact-match copy here, so a route that route_lock accepted was
    FAILED by the commit gate and queued for realign (2026-09-06 audit)."""
    if not a or not b:
        return False
    from .resolve import paths_agree  # noqa: PLC0415
    return paths_agree(a, b)


# ─────────────────────────────────────────────────────────────────────
# Status-code extraction (2026-06-24, P3-T1) — advisory richness signal
# ─────────────────────────────────────────────────────────────────────
# Numeric forms are high-precision; symbolic forms (NestJS HttpStatus.*,
# named *Exception classes) are mapped best-effort. Advisory only.
_TS_HTTP_STATUS_NAMES = {
    "OK": 200, "CREATED": 201, "ACCEPTED": 202, "NO_CONTENT": 204,
    "BAD_REQUEST": 400, "UNAUTHORIZED": 401, "FORBIDDEN": 403,
    "NOT_FOUND": 404, "METHOD_NOT_ALLOWED": 405, "NOT_ACCEPTABLE": 406,
    "CONFLICT": 409, "GONE": 410, "PAYLOAD_TOO_LARGE": 413,
    "UNSUPPORTED_MEDIA_TYPE": 415, "UNPROCESSABLE_ENTITY": 422,
    "TOO_MANY_REQUESTS": 429, "INTERNAL_SERVER_ERROR": 500,
    "BAD_GATEWAY": 502, "SERVICE_UNAVAILABLE": 503, "GATEWAY_TIMEOUT": 504,
}
_TS_NEST_EXCEPTIONS = {
    "BadRequest": 400, "Unauthorized": 401, "Forbidden": 403,
    "NotFound": 404, "MethodNotAllowed": 405, "NotAcceptable": 406,
    "Conflict": 409, "Gone": 410, "PayloadTooLarge": 413,
    "UnsupportedMediaType": 415, "UnprocessableEntity": 422,
    "InternalServerError": 500, "BadGateway": 502,
    "ServiceUnavailable": 503, "GatewayTimeout": 504,
}
_TS_STATUS_NUMERIC = (
    re.compile(r"\.status\(\s*(\d{3})"),       # res.status(404) / reply.status
    re.compile(r"\.sendStatus\(\s*(\d{3})"),   # res.sendStatus(204)
    re.compile(r"\.code\(\s*(\d{3})"),         # fastify reply.code(404)
    re.compile(r"statusCode\s*=\s*(\d{3})"),   # res.statusCode = 400
    re.compile(r"status:\s*(\d{3})"),          # NextResponse.json(.., {status:400})
    re.compile(r"@HttpCode\(\s*(\d{3})"),      # Nest @HttpCode(201)
    re.compile(r"HttpException\([^)]*?,\s*(\d{3})"),  # throw new HttpException(m,404)
)
_TS_HTTPSTATUS_RE = re.compile(r"HttpStatus\.([A-Z_]+)")
_TS_NEST_EXC_RE = re.compile(r"new\s+(\w+)Exception\b")


def _extract_ts_status_codes(diff_files: dict[str, str]) -> set[int]:
    """HTTP status codes (100-599) emitted in added lines of a TS/JS diff.
    Best-effort; powers an ADVISORY conformance check only."""
    found: set[int] = set()
    for file_path, diff_text in diff_files.items():
        if not _is_typescript_file(file_path):
            continue
        for _ln_no, ln_text in added_lines_for(file_path, diff_text or ""):
            for pat in _TS_STATUS_NUMERIC:
                for m in pat.finditer(ln_text):
                    try:
                        code = int(m.group(1))
                    except (TypeError, ValueError):
                        continue
                    if 100 <= code <= 599:
                        found.add(code)
            for m in _TS_HTTPSTATUS_RE.finditer(ln_text):
                code = _TS_HTTP_STATUS_NAMES.get(m.group(1))
                if code:
                    found.add(code)
            for m in _TS_NEST_EXC_RE.finditer(ln_text):
                code = _TS_NEST_EXCEPTIONS.get(m.group(1))
                if code:
                    found.add(code)
    return found


def verify_producer(
    contract: Contract,
    diff_files: dict[str, str],
) -> list[Verdict]:
    """Verify a producer-side diff implements the contract."""
    verdicts: list[Verdict] = []
    facts = extract_producer_facts(diff_files)
    expected_method = contract.endpoint.method.upper()
    expected_path = contract.endpoint.path
    matched = [
        f for f in facts
        if f.method.upper() == expected_method
        and _http_paths_equivalent(f.url, expected_path)
    ]
    if matched:
        verdicts.append(Verdict(
            check="endpoint_registered",
            passed=True,
            evidence=matched[0].raw_snippet,
            file_path=matched[0].file_path,
            detail=(
                f"{expected_method} {expected_path} found at "
                f"{matched[0].file_path}:{matched[0].line_no}"
            ),
        ))
    else:
        verdicts.append(Verdict(
            check="endpoint_registered",
            passed=False,
            detail=(
                f"Contract requires {expected_method} {expected_path}; "
                f"diff has no matching route registration. Scanned "
                f"{len(facts)} HTTP route(s) in diff: "
                + (
                    ", ".join(
                        f"{f.method} {f.url}" for f in facts[:5]
                    ) if facts else "(none)"
                )
            ),
        ))

    # ── Advisory: status-code conformance (P3-T1) ─────────────────────
    expected_statuses = set(contract.error_statuses)
    if contract.response_status and contract.response_status != 200:
        expected_statuses.add(contract.response_status)
    if expected_statuses:
        found = _extract_ts_status_codes(diff_files)
        missing = sorted(expected_statuses - found)
        verdicts.append(Verdict(
            check="status_codes_declared",
            passed=not missing,
            advisory=True,
            detail=(
                f"contract declares statuses {sorted(expected_statuses)}; "
                f"producer diff emits {sorted(found) or '(none found)'}"
                + (f"; MISSING {missing}" if missing else "")
            ),
        ))
    return verdicts


def _double_prefixed(fact: ExtractedHttpFact, expected_path: str) -> str:
    """The base a RESOLVED consumer fact repeats ('' when it does not).

    Only a fact whose base we actually resolved is judged: `paths_agree`
    cannot tell a doubled base (`/api` + `/api/offers`) from the dropped
    controller prefix its suffix tolerance exists to allow, so guessing here
    would false-RED the very shape that tolerance protects (2026-09-06 S-1)."""
    if not getattr(fact, "base_url", ""):
        return ""
    from v2.contracts.base_url import double_prefix  # noqa: PLC0415
    return double_prefix(fact.url, expected_path)


def verify_consumer(
    contract: Contract,
    diff_files: dict[str, str],
) -> list[Verdict]:
    """Verify a consumer-side diff calls the contracted endpoint."""
    verdicts: list[Verdict] = []
    facts = extract_consumer_facts(diff_files)
    expected_method = contract.endpoint.method.upper()
    expected_path = contract.endpoint.path
    # A call whose RESOLVED base already carries the contract's own leading
    # segments is a 404, not a match — `_http_paths_equivalent` (suffix
    # tolerant) reads it as one (2026-09-06 audit S-1).
    doubled = [(f, b) for f, b in
               ((f, _double_prefixed(f, expected_path)) for f in facts) if b]
    _doubled_ids = {id(f) for f, _b in doubled}
    matched = [
        f for f in facts
        if f.method.upper() == expected_method
        and _http_paths_equivalent(f.url, expected_path)
        and id(f) not in _doubled_ids
    ]
    if matched:
        verdicts.append(Verdict(
            check="endpoint_called",
            passed=True,
            evidence=matched[0].raw_snippet,
            file_path=matched[0].file_path,
            detail=(
                f"{expected_method} {expected_path} called at "
                f"{matched[0].file_path}:{matched[0].line_no}"
            ),
        ))
    else:
        verdicts.append(Verdict(
            check="endpoint_called",
            passed=False,
            file_path=doubled[0][0].file_path if doubled else "",
            evidence=doubled[0][0].raw_snippet if doubled else "",
            detail=(
                f"Contract requires consumer to call "
                f"{expected_method} {expected_path}; diff has no "
                f"matching HTTP client call. Scanned {len(facts)} "
                f"HTTP call(s) in diff: "
                + (
                    ", ".join(
                        f"{f.method} {f.url}" for f in facts[:5]
                    ) if facts else "(none)"
                )
                + (
                    "; the base URL is ALREADY "
                    + ", ".join(sorted({b for _f, b in doubled}))
                    + " so the literal repeats it — the browser would request "
                    + ", ".join(sorted({f.url for f, _b in doubled})[:3])
                    if doubled else ""
                )
            ),
        ))
    return verdicts


__all__ = [
    "Verdict",
    "ExtractedHttpFact",
    "detect_framework",
    "extract_producer_facts",
    "extract_consumer_facts",
    "verify_producer",
    "verify_consumer",
]
