"""PHP adapter — Laravel + Symfony + Slim contract verification.

Supported:
  Producer:
    - Laravel routes: Route::get('/x', ...), Route::post('/x', ...),
      Route::match(['GET', 'POST'], '/x', ...)
    - Symfony attributes: #[Route('/x', methods: ['GET'])]
    - Slim: $app->get('/x', $h), $app->post(...), $app->map([...], '/x', ...)

  Consumer:
    - Guzzle: $client->get($url), $client->post($url, ...),
      $client->request('POST', $url, ...)
    - file_get_contents($url) — best-effort GET
    - curl_setopt($ch, CURLOPT_URL, $url) + CURLOPT_CUSTOMREQUEST — best-effort
"""

from __future__ import annotations

import re

from .diff_walk import added_lines_for, diff_lines
from .schema import Contract
from .typescript import (
    ExtractedHttpFact,
    Verdict,
    _http_paths_equivalent,
)


def _is_php_file(path: str) -> bool:
    return path.endswith((".php", ".phtml"))


# PHPUnit convention: `tests/` dir + `*Test.php` suffix; a `$client->delete()`
# there is an assertion, not a production call. The suffix requires a char
# before `Test` so a real domain model literally named `Test.php` (an exam
# entity on an education platform) is NOT dropped — every PHPUnit file is
# `SomethingTest.php`.
_PHP_TEST_PATH_RE = re.compile(r"(^|/)[Tt]ests?/|[^/]Test\.php$")


def _is_test_path(path: str) -> bool:
    return bool(_PHP_TEST_PATH_RE.search(path or ""))


def detect_framework(project_files: list[str]) -> str:
    blob = " ".join(project_files or []).lower()
    if "laravel" in blob or "artisan" in blob or "illuminate" in blob:
        return "laravel"
    if "symfony" in blob or "symfony/framework-bundle" in blob:
        return "symfony"
    if "slim/slim" in blob or "slim-framework" in blob:
        return "slim"
    return "unknown"


# Laravel + Symfony path syntax: /users/{id} (already canonical).
# Some Laravel patterns use {id?} for optional — strip trailing ?.
_PHP_PATH_PARAM_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)(?:\?)?\}")


def _normalize_php_path(path: str) -> str:
    if not path:
        return ""
    out = _PHP_PATH_PARAM_RE.sub(r"{\1}", path)
    if not out.startswith("/"):
        out = "/" + out
    return out


# ─────────────────────────────────────────────────────────────────────
# Producer
# ─────────────────────────────────────────────────────────────────────

# Laravel Route facade
_LARAVEL_VERB_RE = re.compile(
    r'\bRoute::(?P<verb>get|post|put|patch|delete|head|options|any)\(\s*'
    r'[\'"](?P<path>[^\'"]*)[\'"]',           # Laravel omits the leading slash
)
_LARAVEL_MATCH_RE = re.compile(
    r'\bRoute::match\(\s*\[(?P<verbs>[^\]]+)\]\s*,\s*'
    r'[\'"](?P<path>[^\'"]+)[\'"]',
)

# Slim $app->get('/x', $h) — same shape as Laravel verb
_SLIM_RE = re.compile(
    r'\$\w+->(?P<verb>get|post|put|patch|delete|head|options|map)\(\s*'
    r'(?:\[(?P<verbs>[^\]]+)\]\s*,\s*)?'
    r'[\'"](?P<path>/[^\'"]*)[\'"]',
)

# Symfony attribute: #[Route('/x', methods: ['GET'])]
_SYMFONY_ATTR_RE = re.compile(
    r'#\[Route\(\s*[\'"](?P<path>/[^\'"]+)[\'"](?P<rest>(?:[^\[\]]|\[[^\]]*\])*)\]',
    re.DOTALL,
)
_SYMFONY_METHODS_RE = re.compile(r'methods\s*:\s*\[(?P<methods>[^\]]+)\]')

# ── Route-group prefix walk (2026-09-06 extractor audit, PR 461) ─────────
# `Route::prefix('v1')->group(function () { … })` / `Route::group(['prefix'
# => 'v1'], …)` / Slim `$app->group('/api', …)` wrap every route inside in a
# prefix the old per-line walk never saw, and `Route::resource` /
# `Route::apiResource` register up to seven routes in ONE line (see
# `resource_routes.laravel_resource_routes`) that yielded ZERO facts.
_PHP_PREFIX_RE = re.compile(
    r"(?:->|::)prefix\(\s*['\"](?P<a>[^'\"]*)['\"]\s*\)|['\"]prefix['\"]\s*=>\s*['\"](?P<b>[^'\"]*)['\"]"
    r"|->group\(\s*['\"](?P<c>/[^'\"]*)['\"]")
_PHP_GROUP_RE = re.compile(r"->group\s*\(|\bRoute::group\s*\(")
_PHP_RESOURCE_RE = re.compile(
    r"\bRoute::(?P<kind>apiResource|resource)\(\s*['\"](?P<name>[^'\"]+)['\"](?P<rest>[^;]*)")
_PHP_ONLY_RE = re.compile(r"->only\(\s*\[(?P<list>[^\]]*)\]")
_PHP_EXCEPT_RE = re.compile(r"->except\(\s*\[(?P<list>[^\]]*)\]")
_PHP_STR_RE = re.compile(r"'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"")


def _parse_php_verb_list(blob: str) -> list[str]:
    return [
        v.strip().strip("'\"").upper()
        for v in (blob or "").split(",")
        if v.strip()
    ]


def _php_action_set(m: "re.Match[str] | None") -> set[str] | None:
    return {v.strip().strip("'\"") for v in m.group("list").split(",") if v.strip()} if m else None


def _php_join(prefix: str, path: str) -> str:
    segs = [s for s in ((prefix or "").strip("/"), (path or "").strip("/")) if s]
    return "/" + "/".join(segs) if segs else "/"


def _php_line_facts(text: str, prefix: str) -> list[tuple[str, str]]:
    """[(METHOD, full_path)] registered on one line under `prefix`."""
    from .resource_routes import laravel_resource_routes  # noqa: PLC0415
    out: list[tuple[str, str]] = []
    for m in _LARAVEL_VERB_RE.finditer(text):
        out.append((m.group("verb").upper(), _php_join(prefix, m.group("path"))))
    for m in _LARAVEL_MATCH_RE.finditer(text):
        out.extend((v, _php_join(prefix, m.group("path"))) for v in _parse_php_verb_list(m.group("verbs")))
    for m in _PHP_RESOURCE_RE.finditer(text):
        rest = m.group("rest") or ""
        out.extend((method, path) for _a, method, path in laravel_resource_routes(
            prefix, m.group("name"), api=m.group("kind") == "apiResource",
            only=_php_action_set(_PHP_ONLY_RE.search(rest)), except_=_php_action_set(_PHP_EXCEPT_RE.search(rest))))
    for m in _SLIM_RE.finditer(text):
        verb, path = m.group("verb"), _php_join(prefix, m.group("path"))
        if verb == "map":
            out.extend((v, path) for v in _parse_php_verb_list(m.group("verbs") or ""))
        else:
            out.append((verb.upper(), path))
    for m in _SYMFONY_ATTR_RE.finditer(text):
        mm = _SYMFONY_METHODS_RE.search(m.group("rest") or "")
        for method in _parse_php_verb_list(mm.group("methods") if mm else "") or ["GET"]:
            out.append((method, m.group("path")))
    return out


def extract_producer_facts(diff_files: dict[str, str]) -> list[ExtractedHttpFact]:
    facts: list[ExtractedHttpFact] = []
    for file_path, diff_text in diff_files.items():
        # A `Route::get()` in `tests/Feature/...Test.php` is fixture noise, not
        # a served route — skip tests like the python/go/java producer walks do.
        if not _is_php_file(file_path) or _is_test_path(file_path):
            continue
        stack: list[str] = []      # one entry per open `{`: the group prefix it introduced
        pending = ""               # `Route::prefix('v1')` on the line ABOVE `->group(function () {`
        for kind, text, ln_no in diff_lines(diff_text or ""):
            if kind in "-@":
                continue
            code = re.sub(r"//.*$|#.*$", "", _PHP_STR_RE.sub("''", text))
            if kind == "+":
                for method, url in _php_line_facts(text, "".join(stack)):
                    facts.append(ExtractedHttpFact(
                        role="producer", method=method, url=_normalize_php_path(url),
                        file_path=file_path, line_no=ln_no, raw_snippet=text[:200],
                    ))
            pm = _PHP_PREFIX_RE.search(text)
            line_prefix = (pm.group("a") or pm.group("b") or pm.group("c") or "") if pm else ""
            group_prefix = ""
            if _PHP_GROUP_RE.search(text):
                group_prefix = "/" + (line_prefix or pending).strip("/") if (line_prefix or pending).strip("/") else ""
                pending = ""
            elif line_prefix:
                pending = line_prefix
            for ch in code:
                if ch == "{":
                    stack.append(group_prefix)   # the FIRST `{` of a group line carries its prefix
                    group_prefix = ""
                elif ch == "}" and stack:
                    stack.pop()
    return facts

# ─────────────────────────────────────────────────────────────────────
# Consumer
# ─────────────────────────────────────────────────────────────────────

# Guzzle: $client->get($url), $client->post($url, [...])
_GUZZLE_VERB_RE = re.compile(
    r'\$\w+->(?P<verb>get|post|put|patch|delete|head|options)\(\s*'
    r'[\'"](?P<url>[^\'"]+)[\'"]',
)

# Guzzle request("GET", $url, ...) form
_GUZZLE_REQUEST_RE = re.compile(
    r'\$\w+->request\(\s*[\'"](?P<verb>[A-Z]+)[\'"]\s*,\s*'
    r'[\'"](?P<url>[^\'"]+)[\'"]',
)


def extract_consumer_facts(diff_files: dict[str, str]) -> list[ExtractedHttpFact]:
    facts: list[ExtractedHttpFact] = []
    for file_path, diff_text in diff_files.items():
        if not _is_php_file(file_path) or _is_test_path(file_path):
            continue
        added_lines = added_lines_for(file_path, diff_text or "")
        for ln_no, ln_text in added_lines:
            for pat in (_GUZZLE_VERB_RE, _GUZZLE_REQUEST_RE):
                for m in pat.finditer(ln_text):
                    facts.append(ExtractedHttpFact(
                        role="consumer",
                        method=m.group("verb").upper(),
                        url=_normalize_php_path(m.group("url")),
                        file_path=file_path, line_no=ln_no,
                        raw_snippet=ln_text[:200],
                    ))
    return facts


# ─────────────────────────────────────────────────────────────────────
# Status-code extraction (2026-06-24, P3-T1) — advisory richness signal
# ─────────────────────────────────────────────────────────────────────
# Numeric forms are high-precision; symbolic Symfony constants
# (Response::HTTP_*) are mapped best-effort. Advisory only — never blocks.
_PHP_HTTP_STATUS_NAMES = {
    "OK": 200, "CREATED": 201, "ACCEPTED": 202, "NO_CONTENT": 204,
    "BAD_REQUEST": 400, "UNAUTHORIZED": 401, "FORBIDDEN": 403,
    "NOT_FOUND": 404, "METHOD_NOT_ALLOWED": 405, "CONFLICT": 409,
    "UNPROCESSABLE_ENTITY": 422, "TOO_MANY_REQUESTS": 429,
    "INTERNAL_SERVER_ERROR": 500, "BAD_GATEWAY": 502,
    "SERVICE_UNAVAILABLE": 503, "GATEWAY_TIMEOUT": 504,
}
_PHP_STATUS_NUMERIC = (
    re.compile(r"\babort\(\s*(\d{3})"),                       # Laravel abort(404)
    re.compile(r"\bhttp_response_code\(\s*(\d{3})"),          # http_response_code(500)
    re.compile(r"->setStatusCode\(\s*(\d{3})"),               # $r->setStatusCode(201)
    re.compile(r"->json\([^,]*,\s*(\d{3})"),                  # response()->json($x, 404)
    re.compile(r"\bresponse\([^,]*,\s*(\d{3})"),              # response($x, 400)
    re.compile(r"\bnew\s+JsonResponse\([^,]*,\s*(\d{3})"),    # new JsonResponse($x, 422)
    # (dropped a generic `(…, NNN)` catch-all 2026-06-25: too noisy — it
    # matched any 3-digit 2nd arg; the specific patterns above cover the
    # real Laravel/Symfony idioms with far higher precision.)
)
_PHP_HTTP_STATUS_RE = re.compile(r"Response::HTTP_([A-Z_]+)")


def _extract_php_status_codes(diff_files: dict[str, str]) -> set[int]:
    """Collect HTTP status codes (100-599) emitted in added lines of a
    PHP diff. Covers Laravel/Symfony idioms (numeric + Response::HTTP_*
    constants). Best-effort; powers an ADVISORY conformance check only."""
    found: set[int] = set()
    for file_path, diff_text in diff_files.items():
        if not _is_php_file(file_path):
            continue
        added_lines = added_lines_for(file_path, diff_text or "")
        for _ln_no, ln_text in added_lines:
            for pat in _PHP_STATUS_NUMERIC:
                for m in pat.finditer(ln_text):
                    try:
                        code = int(m.group(1))
                    except (TypeError, ValueError):
                        continue
                    if 100 <= code <= 599:
                        found.add(code)
            for m in _PHP_HTTP_STATUS_RE.finditer(ln_text):
                code = _PHP_HTTP_STATUS_NAMES.get(m.group(1))
                if code and 100 <= code <= 599:
                    found.add(code)
    return found


# ─────────────────────────────────────────────────────────────────────
# Verdicts
# ─────────────────────────────────────────────────────────────────────

def _matches(facts: list[ExtractedHttpFact], contract: Contract) -> list:
    expected_method = contract.endpoint.method.upper()
    expected_path = contract.endpoint.path
    return [
        f for f in facts
        if f.method.upper() == expected_method
        and _http_paths_equivalent(f.url, expected_path)
    ]


def verify_producer(contract: Contract, diff_files: dict[str, str]) -> list[Verdict]:
    verdicts: list[Verdict] = []
    facts = extract_producer_facts(diff_files)
    matched = _matches(facts, contract)
    if matched:
        verdicts.append(Verdict(
            check="endpoint_registered", passed=True,
            evidence=matched[0].raw_snippet,
            file_path=matched[0].file_path,
            detail=(
                f"{contract.endpoint.method} {contract.endpoint.path} "
                f"registered at {matched[0].file_path}:{matched[0].line_no}"
            ),
        ))
    else:
        verdicts.append(Verdict(
            check="endpoint_registered", passed=False,
            detail=(
                f"Contract requires {contract.endpoint.method} "
                f"{contract.endpoint.path}; PHP diff has no matching "
                f"route. Scanned {len(facts)} route(s): "
                + (", ".join(f"{f.method} {f.url}" for f in facts[:5])
                   if facts else "(none)")
            ),
        ))

    # ── Advisory: status-code conformance (P3-T1) ─────────────────────
    # 200 is implicit in most frameworks, so we require only the
    # EXPLICITLY-declared statuses: any non-200 success + all error
    # statuses. Advisory → never blocks (rides shadow until proven).
    expected_statuses = set(contract.error_statuses)
    if contract.response_status and contract.response_status != 200:
        expected_statuses.add(contract.response_status)
    if expected_statuses:
        found = _extract_php_status_codes(diff_files)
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


def verify_consumer(contract: Contract, diff_files: dict[str, str]) -> list[Verdict]:
    facts = extract_consumer_facts(diff_files)
    matched = _matches(facts, contract)
    if matched:
        return [Verdict(
            check="endpoint_called", passed=True,
            evidence=matched[0].raw_snippet,
            file_path=matched[0].file_path,
            detail=(
                f"{contract.endpoint.method} {contract.endpoint.path} "
                f"called at {matched[0].file_path}:{matched[0].line_no}"
            ),
        )]
    return [Verdict(
        check="endpoint_called", passed=False,
        detail=(
            f"Contract requires consumer to call "
            f"{contract.endpoint.method} {contract.endpoint.path}; "
            f"PHP diff has no matching client call. "
            f"Scanned {len(facts)} call(s): "
            + (", ".join(f"{f.method} {f.url}" for f in facts[:5])
               if facts else "(none)")
        ),
    )]


__all__ = [
    "detect_framework",
    "extract_producer_facts",
    "extract_consumer_facts",
    "verify_producer",
    "verify_consumer",
]
