"""Java / Kotlin (Spring Boot) adapter.

Same shape as the other adapters.

Supported frameworks:

  Producer:
    - Spring MVC / WebFlux: @GetMapping("/x"), @PostMapping(...),
      @RequestMapping(value="/x", method=RequestMethod.GET),
      @RestController + class-level @RequestMapping prefix
    - Quarkus: @Path("/x") + @GET / @POST (JAX-RS style)
    - Micronaut: @Get("/x"), @Post(...)
    - JAX-RS: @Path("/x") + @GET/@POST/@PUT method annotations
    - Ktor (Kotlin): get("/x") { ... } / post("/x") { ... } inside
      routing { } block

  Consumer:
    - RestTemplate / WebClient / OkHttp / Apache HttpClient / Ktor client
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


def _is_java_kotlin_file(path: str) -> bool:
    return path.endswith((".java", ".kt", ".kts"))


def detect_framework(project_files: list[str]) -> str:
    blob = " ".join(project_files or []).lower()
    if "spring-boot" in blob or "springframework" in blob or "@springbootapplication" in blob:
        return "spring"
    if "quarkus" in blob:
        return "quarkus"
    if "micronaut" in blob:
        return "micronaut"
    if ".kt" in blob and "ktor" in blob:
        return "ktor"
    if any(p in blob for p in ("javax.ws.rs", "jakarta.ws.rs", "jax-rs")):
        return "jaxrs"
    return "unknown"


# Path syntax: Spring/JAX-RS use `{name}` natively. Ktor uses
# `{name}`. No normalization needed for these. We still strip a
# leading slash sometimes.
def _normalize_jvm_path(path: str) -> str:
    if not path:
        return ""
    if not path.startswith("/"):
        path = "/" + path
    return path


# ─────────────────────────────────────────────────────────────────────
# Producer extraction
# ─────────────────────────────────────────────────────────────────────

# ── Producer walk (2026-09-06 rewrite, PR 461) ──────────────────────
# The old walk saw only ADDED lines, so a Spring `@RequestMapping("/api/users")`
# on a CONTEXT line (or on the SAME line as `class`) never reached the added
# method → `/{id}` (a param-only path the gates refuse); a JAX-RS `@Path` on
# the line AFTER `@GET` was read as a class prefix; `@GetMapping({"/a", "/b"})`
# yielded the bare prefix; Micronaut's `@Controller("/pets")` was ignored.
# Now every non-removed line is walked in ANNOTATION GROUPS (consecutive
# `@…` lines + the declaration they decorate); a group ending in a class /
# interface / object declaration sets the prefix, a method group emits one
# fact per verb × template when any of its lines is added.
_ANNOT_LINE_RE = re.compile(r"^\s*@[A-Za-z_][\w.]*")
_TYPE_DECL_RE = re.compile(r"\b(?:class|interface|object|enum|record)\s+[A-Za-z_]\w*")
_CLASS_PREFIX_ANNOT_RE = re.compile(
    r"@(?P<kind>RequestMapping|Path|Controller)\s*\(\s*(?:(?:value|path)\s*=\s*)?"
    r"[\"'](?P<prefix>[^\"']*)[\"']")
_SPRING_VERB_RE = re.compile(
    r"@(?P<verb>Get|Post|Put|Patch|Delete|Head|Options|Request)Mapping\b(?P<args>\((?:[^()]|\([^()]*\))*\))?")
_REQUEST_METHOD_RE = re.compile(r"RequestMethod\.(?P<rm>[A-Z]+)")
_JAXRS_VERB_RE = re.compile(r"@(?P<verb>GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b")
_JAXRS_PATH_RE = re.compile(r"@Path\s*\(\s*(?:value\s*=\s*)?[\"'](?P<path>[^\"']*)[\"']")
_MICRONAUT_VERB_RE = re.compile(
    r"@(?P<verb>Get|Post|Put|Patch|Delete|Head|Options)\b(?P<args>\((?:[^()]|\([^()]*\))*\))?(?!Mapping)")
_STR_RE = re.compile(r"[\"']([^\"']*)[\"']")
_NAMED_ARG_RE = re.compile(r"\b(?P<name>\w+)\s*=\s*(?P<val>\{[^}]*\}|\[[^\]]*\]|[\"'][^\"']*[\"']|[^,()]+)")
_KTOR_RE = re.compile(
    r'\b(?P<verb>get|post|put|patch|delete|head|options)\(\s*'
    r'["\'](?P<path>[^"\']+)["\']\s*\)\s*\{',
)
_JAVA_TEST_PATH_RE = re.compile(r"(^|/)(src/test|tests?)/|(Test|Tests|IT|Spec)\.(java|kt)$")


def _mapping_paths(args: str) -> list[str]:
    """Route templates of a Spring / Micronaut mapping's argument list:
    `("/x")`, `({"/a", "/b"})`, `(value = "/x", …)`, `(path = {"/a","/b"})`,
    Kotlin `(["/a", "/b"])`, `(value = ["/x"])`. `[""]` when the annotation
    carries no template (`@PostMapping` → the class prefix itself)."""
    inner = (args or "").strip()[1:-1].strip() if args else ""
    if not inner:
        return [""]
    named = {m.group("name"): m.group("val") for m in _NAMED_ARG_RE.finditer(inner)}
    for key in ("value", "path"):
        if key in named:
            return _STR_RE.findall(named[key]) or [""]
    if inner[0] in "\"'{[":
        # positional template(s): stop at the first named argument.
        head = re.split(r",\s*\w+\s*=", inner, maxsplit=1)[0]
        return _STR_RE.findall(head) or [""]
    return [""]


def _combine_prefix(prefix: str, path: str) -> str:
    p = (prefix or "").strip("/")
    s = (path or "").strip("/")
    if p and s:
        return f"/{p}/{s}"
    if p:
        return f"/{p}"
    if s:
        return f"/{s}"
    return "/"


def _annot_unit(lines, j):
    """One annotation (paren-balanced across lines) starting at lines[j] →
    (added, text, line_no, next_index)."""
    kind, text, no = lines[j]
    parts = [text]
    added = kind == "+"
    depth = text.count("(") - text.count(")")
    k = j + 1
    while depth > 0 and k < len(lines) and k - j < 12:
        kk, tt, _n = lines[k]
        if kk == "@":
            break
        k += 1
        if kk == "-":
            continue
        parts.append(tt.strip())
        added = added or kk == "+"
        depth += tt.count("(") - tt.count(")")
    return added, " ".join(parts), no, k


def _class_prefix_from(text: str) -> str | None:
    """Prefix carried by a class-level annotation on `text`, or None. Spring's
    `@Controller("beanName")` is NOT a path (no leading slash) — only
    Micronaut's `@Controller("/pets")` counts."""
    for m in _CLASS_PREFIX_ANNOT_RE.finditer(text):
        if "method" in text and m.group("kind") == "RequestMapping" and _REQUEST_METHOD_RE.search(text):
            continue
        if m.group("kind") == "Controller" and not m.group("prefix").startswith("/"):
            continue
        return m.group("prefix") or ""
    return None


def _method_facts(group_text: str, class_prefix: str) -> list[tuple[str, str]]:
    """[(METHOD, path)] declared by a method's annotation group."""
    out: list[tuple[str, str]] = []
    for m in _SPRING_VERB_RE.finditer(group_text):
        verb = m.group("verb")
        if verb == "Request":
            rms = _REQUEST_METHOD_RE.findall(m.group("args") or "")
            if not rms:
                continue
            methods = [r.upper() for r in rms]
        else:
            methods = [verb.upper()]
        for tpl in _mapping_paths(m.group("args")):
            for method in methods:
                out.append((method, _combine_prefix(class_prefix, tpl)))
    jax = [m.group("verb").upper() for m in _JAXRS_VERB_RE.finditer(group_text)]
    if jax:
        pm = _JAXRS_PATH_RE.search(group_text)
        for method in jax:
            out.append((method, _combine_prefix(class_prefix, pm.group("path") if pm else "")))
    for m in _MICRONAUT_VERB_RE.finditer(group_text):
        if (m.group("args") or "").startswith("(") or group_text[m.end():m.end() + 1] != "M":
            for tpl in _mapping_paths(m.group("args")):
                out.append((m.group("verb").upper(), _combine_prefix(class_prefix, tpl)))
    return out


def extract_producer_facts(
    diff_files: dict[str, str],
) -> list[ExtractedHttpFact]:
    facts: list[ExtractedHttpFact] = []
    for file_path, diff_text in diff_files.items():
        if not _is_java_kotlin_file(file_path) or _JAVA_TEST_PATH_RE.search(file_path or ""):
            continue
        lines = diff_lines(diff_text or "")
        class_prefix = ""
        seen: set[tuple[str, str, int]] = set()

        def _emit(method: str, url: str, ln_no: int, snippet: str, _fp=file_path, _seen=seen) -> None:
            key = (method, url, ln_no)
            if key in _seen:
                return
            _seen.add(key)
            facts.append(ExtractedHttpFact(
                role="producer", method=method, url=_normalize_jvm_path(url),
                file_path=_fp, line_no=ln_no, raw_snippet=snippet[:200],
            ))

        i = 0
        while i < len(lines):
            kind, text, ln_no = lines[i]
            if kind in "-@" or text.lstrip().startswith(("//", "*", "/*")):
                i += 1
                continue
            if not _ANNOT_LINE_RE.match(text):
                if _TYPE_DECL_RE.search(text):
                    cp = _class_prefix_from(text)       # `@RequestMapping("/x") public class …`
                    if cp is not None:
                        class_prefix = cp
                elif kind == "+":
                    for m in _KTOR_RE.finditer(text):    # Ktor `get("/x") { … }`
                        _emit(m.group("verb").upper(), m.group("path"), ln_no, text)
                i += 1
                continue
            # An annotation group: consecutive `@…` lines + the declaration.
            j = i
            parts: list[str] = []
            added = False
            first_no = ln_no
            decl = ""
            while j < len(lines) and lines[j][0] not in "-@" and _ANNOT_LINE_RE.match(lines[j][1]):
                a_added, a_text, _no, j = _annot_unit(lines, j)
                parts.append(a_text)
                added = added or a_added
                # `@GetMapping("/x") public Foo get()` — declaration on the annotation's line.
                tail = re.sub(r"@[A-Za-z_][\w.]*(?:\((?:[^()]|\([^()]*\))*\))?", "", a_text).strip()
                if tail and not tail.startswith("@"):
                    decl = tail
                    break
            k = j
            if not decl:
                while k < len(lines) and (lines[k][0] in "-@" or not lines[k][1].strip()):
                    k += 1
                if k < len(lines):
                    decl = lines[k][1]
                    added = added or lines[k][0] == "+"
                    j = k + 1
            group_text = " ".join(parts)
            if _TYPE_DECL_RE.search(decl):
                cp = _class_prefix_from(group_text + " " + decl)
                if cp is not None:
                    class_prefix = cp
            elif added:
                for method, url in _method_facts(group_text, class_prefix):
                    _emit(method, url, first_no, decl.strip() or group_text)
            i = max(j, i + 1)
    return facts


# ─────────────────────────────────────────────────────────────────────
# Consumer extraction
# ─────────────────────────────────────────────────────────────────────

# RestTemplate: restTemplate.postForObject(url, ...) /
#   restTemplate.exchange(url, HttpMethod.POST, ...)
# WebClient: webClient.post().uri("/x") / .get().uri(...)
# OkHttp: new Request.Builder().url("...").method("POST", body)
# Ktor client: client.post("/x") { ... } / client.get(...)

_RESTTEMPLATE_FOR_RE = re.compile(
    r'\.(?P<method>postForObject|postForEntity|getForObject|'
    r'getForEntity|put|delete|patchForObject)\(\s*'
    r'["\'](?P<url>[^"\']+)["\']',
)
_RESTTEMPLATE_EXCHANGE_RE = re.compile(
    r'\.exchange\(\s*["\'](?P<url>[^"\']+)["\']\s*,\s*'
    r'HttpMethod\.(?P<method>[A-Z]+)',
)
_WEBCLIENT_RE = re.compile(
    r'\.(?P<method>get|post|put|patch|delete|head|options)\(\s*\)'
    r'\s*\.uri\(\s*["\'](?P<url>[^"\']+)["\']',
)
_OKHTTP_BUILDER_RE = re.compile(
    r'\.url\(\s*["\'](?P<url>[^"\']+)["\']\s*\)[^.]*\.method\(\s*'
    r'["\'](?P<method>[A-Z]+)["\']',
    re.DOTALL,
)
_KTOR_CLIENT_RE = re.compile(
    r'\bclient\.(?P<method>get|post|put|patch|delete|head|options)'
    r'\(\s*["\'](?P<url>[^"\']+)["\']',
)


def extract_consumer_facts(
    diff_files: dict[str, str],
) -> list[ExtractedHttpFact]:
    facts: list[ExtractedHttpFact] = []
    for file_path, diff_text in diff_files.items():
        # A `restTemplate.delete(...)` in `src/test/` is an assertion — skip
        # test sources like the producer walk already does (:196).
        if not _is_java_kotlin_file(file_path) or _JAVA_TEST_PATH_RE.search(file_path or ""):
            continue
        added_lines = added_lines_for(file_path, diff_text or "")
        for ln_no, ln_text in added_lines:
            for m in _RESTTEMPLATE_FOR_RE.finditer(ln_text):
                raw = m.group("method").lower()
                method = (
                    "POST" if "post" in raw
                    else "GET" if "get" in raw
                    else "PUT" if "put" in raw
                    else "PATCH" if "patch" in raw
                    else "DELETE" if "delete" in raw
                    else "GET"
                )
                facts.append(ExtractedHttpFact(
                    role="consumer", method=method,
                    url=_normalize_jvm_path(m.group("url")),
                    file_path=file_path, line_no=ln_no,
                    raw_snippet=ln_text[:200],
                ))
            for m in _RESTTEMPLATE_EXCHANGE_RE.finditer(ln_text):
                facts.append(ExtractedHttpFact(
                    role="consumer",
                    method=m.group("method").upper(),
                    url=_normalize_jvm_path(m.group("url")),
                    file_path=file_path, line_no=ln_no,
                    raw_snippet=ln_text[:200],
                ))
            for m in _WEBCLIENT_RE.finditer(ln_text):
                facts.append(ExtractedHttpFact(
                    role="consumer",
                    method=m.group("method").upper(),
                    url=_normalize_jvm_path(m.group("url")),
                    file_path=file_path, line_no=ln_no,
                    raw_snippet=ln_text[:200],
                ))
            for m in _OKHTTP_BUILDER_RE.finditer(ln_text):
                facts.append(ExtractedHttpFact(
                    role="consumer",
                    method=m.group("method").upper(),
                    url=_normalize_jvm_path(m.group("url")),
                    file_path=file_path, line_no=ln_no,
                    raw_snippet=ln_text[:200],
                ))
            for m in _KTOR_CLIENT_RE.finditer(ln_text):
                facts.append(ExtractedHttpFact(
                    role="consumer",
                    method=m.group("method").upper(),
                    url=_normalize_jvm_path(m.group("url")),
                    file_path=file_path, line_no=ln_no,
                    raw_snippet=ln_text[:200],
                ))
    return facts


# ─────────────────────────────────────────────────────────────────────
# Status-code extraction (2026-06-24, P3-T1) — advisory richness signal
# ─────────────────────────────────────────────────────────────────────
# Numeric forms are high-precision; symbolic forms (Spring HttpStatus.*,
# ResponseEntity named builders) are mapped best-effort. Advisory only.
_JAVA_HTTP_STATUS_NAMES = {
    "OK": 200, "CREATED": 201, "ACCEPTED": 202, "NO_CONTENT": 204,
    "BAD_REQUEST": 400, "UNAUTHORIZED": 401, "FORBIDDEN": 403,
    "NOT_FOUND": 404, "METHOD_NOT_ALLOWED": 405, "CONFLICT": 409,
    "UNPROCESSABLE_ENTITY": 422, "TOO_MANY_REQUESTS": 429,
    "INTERNAL_SERVER_ERROR": 500, "BAD_GATEWAY": 502,
    "SERVICE_UNAVAILABLE": 503, "GATEWAY_TIMEOUT": 504,
}
# ResponseEntity.ok() / .notFound() / .badRequest() / ... named builders.
_JAVA_RESPONSE_ENTITY_BUILDERS = {
    "ok": 200, "notFound": 404, "badRequest": 400, "created": 201,
    "noContent": 204, "accepted": 202, "internalServerError": 500,
    "unprocessableEntity": 422,
}
_JAVA_STATUS_NUMERIC = (
    re.compile(r"\.status\(\s*(\d{3})"),       # ResponseEntity.status(404) / WebFlux
    re.compile(r"valueOf\(\s*(\d{3})"),        # HttpStatus.valueOf(404)
)
_JAVA_HTTPSTATUS_RE = re.compile(r"HttpStatus\.([A-Z_]+)")
_JAVA_RESPONSE_ENTITY_RE = re.compile(
    r"ResponseEntity\.(ok|notFound|badRequest|created|noContent|"
    r"accepted|internalServerError|unprocessableEntity)\b"
)


def _extract_java_status_codes(diff_files: dict[str, str]) -> set[int]:
    """HTTP status codes (100-599) emitted in added lines of a Java diff.
    Best-effort; powers an ADVISORY conformance check only."""
    found: set[int] = set()
    for file_path, diff_text in diff_files.items():
        if not file_path.endswith(".java"):
            continue
        added_lines = added_lines_for(file_path, diff_text or "")
        for _ln_no, ln_text in added_lines:
            for pat in _JAVA_STATUS_NUMERIC:
                for m in pat.finditer(ln_text):
                    try:
                        code = int(m.group(1))
                    except (TypeError, ValueError):
                        continue
                    if 100 <= code <= 599:
                        found.add(code)
            for m in _JAVA_HTTPSTATUS_RE.finditer(ln_text):
                code = _JAVA_HTTP_STATUS_NAMES.get(m.group(1))
                if code:
                    found.add(code)
            for m in _JAVA_RESPONSE_ENTITY_RE.finditer(ln_text):
                code = _JAVA_RESPONSE_ENTITY_BUILDERS.get(m.group(1))
                if code:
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


def verify_producer(
    contract: Contract, diff_files: dict[str, str],
) -> list[Verdict]:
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
                f"{contract.endpoint.path}; Java/Kotlin diff has no "
                f"matching route. Scanned {len(facts)} route(s): "
                + (
                    ", ".join(f"{f.method} {f.url}" for f in facts[:5])
                    if facts else "(none)"
                )
            ),
        ))

    # ── Advisory: status-code conformance (P3-T1) ─────────────────────
    expected_statuses = set(contract.error_statuses)
    if contract.response_status and contract.response_status != 200:
        expected_statuses.add(contract.response_status)
    if expected_statuses:
        found = _extract_java_status_codes(diff_files)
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


def verify_consumer(
    contract: Contract, diff_files: dict[str, str],
) -> list[Verdict]:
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
            f"Java/Kotlin diff has no matching client call. "
            f"Scanned {len(facts)} call(s): "
            + (
                ", ".join(f"{f.method} {f.url}" for f in facts[:5])
                if facts else "(none)"
            )
        ),
    )]


__all__ = [
    "detect_framework",
    "extract_producer_facts",
    "extract_consumer_facts",
    "verify_producer",
    "verify_consumer",
]
