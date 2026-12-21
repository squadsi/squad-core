"""Ruby adapter — Rails + Sinatra contract verification.

Supported:
  Producer:
    - Rails routes.rb: get "/x", post "/x", resources :things,
      namespace :api { get ... }
    - Sinatra: get "/x" do ... end, post "/x", put "/x"

  Consumer:
    - Net::HTTP::Get.new(url) / Net::HTTP.post(uri, ...)
    - HTTParty.get(url) / .post(url)
    - Faraday: conn.get("/x") / conn.post(...)
    - RestClient.get(url) / RestClient.post(url)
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


def _is_ruby_file(path: str) -> bool:
    return path.endswith((".rb", ".rake"))


# RSpec (`spec/`, `*_spec.rb`) + Minitest (`test/`, `*_test.rb`) — unambiguous
# test locations in Ruby; an `HTTParty.delete('/x')` there is an assertion.
_RUBY_TEST_PATH_RE = re.compile(r"(^|/)(spec|test)/|_(spec|test)\.rb$", re.I)


def _is_test_path(path: str) -> bool:
    return bool(_RUBY_TEST_PATH_RE.search(path or ""))


def detect_framework(project_files: list[str]) -> str:
    blob = " ".join(project_files or []).lower()
    if "rails" in blob or "config/routes.rb" in blob or "gemfile.lock" in blob and "actionpack" in blob:
        return "rails"
    if "sinatra" in blob:
        return "sinatra"
    return "unknown"


# Rails/Sinatra path syntax: /users/:id (colon-prefix). Convert to {id}.
_RAILS_PATH_PARAM_RE = re.compile(r":([a-zA-Z_][a-zA-Z0-9_]*)")


def _normalize_ruby_path(path: str) -> str:
    if not path:
        return ""
    out = _RAILS_PATH_PARAM_RE.sub(r"{\1}", path)
    if not out.startswith("/"):
        out = "/" + out
    return out


# ─────────────────────────────────────────────────────────────────────
# Producer
# ─────────────────────────────────────────────────────────────────────

# Rails routes.rb + Sinatra both use:
#   get "/x", post "/x" do ... end, put "/x", delete "/x", patch "/x"
_VERB_PATH_RE = re.compile(
    r'\b(?P<verb>get|post|put|patch|delete|head|options)\s+'
    r'["\'](?P<path>/[^"\']+)["\']',
)
# Inside config/routes.rb the literal is RELATIVE to the enclosing
# namespace/scope and usually has no leading slash: `get "health/check"`.
_RAILS_VERB_RE = re.compile(
    r'(?:^|[\s;{])(?P<verb>get|post|put|patch|delete|head|options)\s+'
    r'["\'](?P<path>[^"\']+)["\']',
)

# Rails match:
#   match "/x", via: [:get, :post]
_RAILS_MATCH_RE = re.compile(
    r'\bmatch\s+["\'](?P<path>/?[^"\']+)["\']'
    r'.*?via:\s*\[(?P<verbs>[^\]]+)\]',
    re.DOTALL,
)

# ── routes.rb block walk (2026-09-06 extractor audit, PR 461) ────────────
# `namespace :api do` / `scope "/v1" do` / `resources :offers do` open a
# prefix that every route inside inherits; `resources :x` registers up to
# seven routes in ONE line (see `resource_routes.rails_resource_routes`). The
# old walk saw neither: a routes file whose whole feature was a resource
# macro under a namespace yielded ZERO producer facts.
_ROUTES_FILE_RE = re.compile(r"(^|/)config/routes(\.rb|/[^/]+\.rb)$")
_BLOCK_OPEN_RE = re.compile(r"\bdo\s*(?:\|[^|]*\|)?\s*(?:#.*)?$")
_KW_OPEN_RE = re.compile(r"^\s*(?:if|unless|case|begin|def|class|module|while|until)\b")
_END_RE = re.compile(r"^\s*end\b")
_NAMESPACE_RE = re.compile(r"\bnamespace\s+(?::(?P<sym>\w+)|[\"'](?P<str>[^\"']+)[\"'])")
_SCOPE_RE = re.compile(r"\bscope\s+(?:[\"'](?P<path>[^\"']+)[\"']|(?:.*?\bpath:\s*[\"'](?P<path2>[^\"']+)[\"']))")
_RESOURCES_RE = re.compile(r"\b(?P<kind>resources|resource)\s+:(?P<name>\w+)(?P<opts>.*)$")
_ACTION_LIST_RE = r"(?:\[(?P<list>[^\]]*)\]|%i\[(?P<wlist>[^\]]*)\]|:(?P<one>\w+))"
_ONLY_RE = re.compile(r"\bonly:\s*" + _ACTION_LIST_RE)
_EXCEPT_RE = re.compile(r"\bexcept:\s*" + _ACTION_LIST_RE)
_PATH_OPT_RE = re.compile(r"\bpath:\s*[\"'](?P<path>[^\"']+)[\"']")


def _parse_ruby_verb_list(blob: str) -> list[str]:
    return [
        m.strip().lstrip(":").upper()
        for m in (blob or "").split(",")
        if m.strip()
    ]


def _action_set(m: "re.Match[str] | None") -> set[str] | None:
    if not m:
        return None
    if m.group("one"):
        return {m.group("one")}
    raw = m.group("list") if m.group("list") is not None else m.group("wlist")
    return {t.strip().lstrip(":") for t in re.split(r"[\s,]+", raw or "") if t.strip()}


def _rails_routes_line(text: str, prefix: str) -> tuple[list[tuple[str, str]], str]:
    """([(METHOD, path)] registered by one routes.rb line under `prefix`,
    the prefix a `do` block on this line opens)."""
    from .resource_routes import rails_resource_routes  # noqa: PLC0415
    out: list[tuple[str, str]] = []
    opened = ""
    nm = _NAMESPACE_RE.search(text)
    if nm:
        opened = "/" + (nm.group("sym") or nm.group("str")).strip("/")
    sm = _SCOPE_RE.search(text)
    if sm and not nm:
        opened = "/" + (sm.group("path") or sm.group("path2") or "").strip("/") if (sm.group("path") or sm.group("path2")) else ""
    rm = _RESOURCES_RE.search(text)
    if rm:
        name, opts = rm.group("name"), rm.group("opts") or ""
        pm = _PATH_OPT_RE.search(opts)
        seg = (pm.group("path") if pm else name).strip("/")
        singular = rm.group("kind") == "resource"
        out.extend((method, path) for _a, method, path in rails_resource_routes(
            prefix, seg, singular=singular,
            only=_action_set(_ONLY_RE.search(opts)), except_=_action_set(_EXCEPT_RE.search(opts))))
        if _BLOCK_OPEN_RE.search(text):
            # nested `resources :comments` → /posts/:post_id/comments
            param = name[:-1] if name.endswith("s") and len(name) > 1 else name
            opened = f"/{seg}" + ("" if singular else f"/:{param}_id")
    for m in _RAILS_VERB_RE.finditer(text):
        p = m.group("path")
        out.append((m.group("verb").upper(), p if p.startswith("/") and not prefix else prefix.rstrip("/") + "/" + p.lstrip("/")))
    for m in _RAILS_MATCH_RE.finditer(text):
        p = prefix.rstrip("/") + "/" + m.group("path").lstrip("/")
        out.extend((v, p) for v in _parse_ruby_verb_list(m.group("verbs")))
    return out, opened


def extract_producer_facts(diff_files: dict[str, str]) -> list[ExtractedHttpFact]:
    facts: list[ExtractedHttpFact] = []
    for file_path, diff_text in diff_files.items():
        # A Sinatra route in `spec/support/fake_api.rb` is fixture noise, not a
        # served route — skip tests like the python/go/java producer walks do.
        if not _is_ruby_file(file_path) or _is_test_path(file_path):
            continue
        if not _ROUTES_FILE_RE.search(file_path):
            # Sinatra / non-routes files: the literal must be an absolute path.
            for ln_no, ln_text in added_lines_for(file_path, diff_text or ""):
                for m in _VERB_PATH_RE.finditer(ln_text):
                    facts.append(ExtractedHttpFact(
                        role="producer", method=m.group("verb").upper(),
                        url=_normalize_ruby_path(m.group("path")),
                        file_path=file_path, line_no=ln_no, raw_snippet=ln_text[:200],
                    ))
                for m in _RAILS_MATCH_RE.finditer(ln_text):
                    path = _normalize_ruby_path(m.group("path"))
                    for v in _parse_ruby_verb_list(m.group("verbs")):
                        facts.append(ExtractedHttpFact(
                            role="producer", method=v, url=path,
                            file_path=file_path, line_no=ln_no, raw_snippet=ln_text[:200],
                        ))
            continue
        stack: list[str] = []      # one entry per open block: the prefix it introduced
        for kind, text, ln_no in diff_lines(diff_text or ""):
            if kind in "-@":
                continue
            code = re.sub(r"#.*$", "", text) if not text.lstrip().startswith("#") else ""
            if not code.strip():
                continue
            if _END_RE.match(code):
                if stack:
                    stack.pop()
                continue
            prefix = "".join(stack)
            routes, opened = _rails_routes_line(code, prefix)
            if kind == "+":
                for method, path in routes:
                    facts.append(ExtractedHttpFact(
                        role="producer", method=method, url=_normalize_ruby_path(path),
                        file_path=file_path, line_no=ln_no, raw_snippet=text[:200],
                    ))
            if _BLOCK_OPEN_RE.search(code) or _KW_OPEN_RE.match(code):
                stack.append(opened if _BLOCK_OPEN_RE.search(code) else "")
    return facts

# ─────────────────────────────────────────────────────────────────────
# Consumer
# ─────────────────────────────────────────────────────────────────────

# HTTParty.get("/x"), HTTParty.post("/x", body: ...)
_HTTPARTY_RE = re.compile(
    r'\bHTTParty\.(?P<verb>get|post|put|patch|delete|head|options)\(\s*'
    r'["\'](?P<url>[^"\']+)["\']',
    re.IGNORECASE,
)

# RestClient.get(url) / RestClient.post(url, body)
_RESTCLIENT_RE = re.compile(
    r'\bRestClient\.(?P<verb>get|post|put|patch|delete|head|options)\(\s*'
    r'["\'](?P<url>[^"\']+)["\']',
    re.IGNORECASE,
)

# Faraday: conn.get("/x"), conn.post("/x"), client.get(...)
_FARADAY_RE = re.compile(
    r'\b(?:conn|client|http|faraday)\.(?P<verb>get|post|put|patch|delete|head|options)\(\s*'
    r'["\'](?P<url>[^"\']+)["\']',
)

# Net::HTTP.post(URI("/x"), ...) — uri is a separate var often; we
# match the explicit string form only.
_NET_HTTP_RE = re.compile(
    r'\bNet::HTTP\.(?P<verb>get|post|put|patch|delete|head|options)'
    r'(?:_response)?\(\s*URI\(["\'](?P<url>[^"\']+)["\']',
    re.IGNORECASE,
)


def extract_consumer_facts(diff_files: dict[str, str]) -> list[ExtractedHttpFact]:
    facts: list[ExtractedHttpFact] = []
    for file_path, diff_text in diff_files.items():
        if not _is_ruby_file(file_path) or _is_test_path(file_path):
            continue
        added_lines = added_lines_for(file_path, diff_text or "")
        for ln_no, ln_text in added_lines:
            for pat in (_HTTPARTY_RE, _RESTCLIENT_RE, _FARADAY_RE, _NET_HTTP_RE):
                for m in pat.finditer(ln_text):
                    facts.append(ExtractedHttpFact(
                        role="consumer",
                        method=m.group("verb").upper(),
                        url=_normalize_ruby_path(m.group("url")),
                        file_path=file_path, line_no=ln_no,
                        raw_snippet=ln_text[:200],
                    ))
    return facts


# ─────────────────────────────────────────────────────────────────────
# Status-code extraction (2026-06-24, P3-T1) — advisory richness signal
# ─────────────────────────────────────────────────────────────────────
# Rails leans on symbolic status symbols (status: :not_found) far more
# than raw numbers; those are PRIMARY. Numeric forms are high-precision.
# Best-effort; powers an ADVISORY conformance check only.
_RUBY_STATUS_SYMBOLS = {
    "ok": 200, "created": 201, "accepted": 202, "no_content": 204,
    "bad_request": 400, "unauthorized": 401, "forbidden": 403,
    "not_found": 404, "method_not_allowed": 405, "conflict": 409,
    "unprocessable_entity": 422, "too_many_requests": 429,
    "internal_server_error": 500, "bad_gateway": 502,
    "service_unavailable": 503, "gateway_timeout": 504,
}
# Symbolic: render json: x, status: :conflict  /  head :no_content
_RUBY_STATUS_SYMBOL_RE = re.compile(r"status:\s*:([a-z_]+)")
_RUBY_HEAD_SYMBOL_RE = re.compile(r"\bhead\s+:([a-z_]+)")
# Numeric: render status: 422  /  render json: x, status: 400
_RUBY_STATUS_NUMERIC_RE = re.compile(r"status:\s*(\d{3})")


def _extract_ruby_status_codes(diff_files: dict[str, str]) -> set[int]:
    """HTTP status codes (100-599) emitted in added lines of a Ruby diff.
    Best-effort; powers an ADVISORY conformance check only."""
    found: set[int] = set()
    for file_path, diff_text in diff_files.items():
        if not _is_ruby_file(file_path):
            continue
        added_lines = added_lines_for(file_path, diff_text or "")
        for _ln_no, ln_text in added_lines:
            for pat in (_RUBY_STATUS_SYMBOL_RE, _RUBY_HEAD_SYMBOL_RE):
                for m in pat.finditer(ln_text):
                    code = _RUBY_STATUS_SYMBOLS.get(m.group(1))
                    if code is not None and 100 <= code <= 599:
                        found.add(code)
            for m in _RUBY_STATUS_NUMERIC_RE.finditer(ln_text):
                try:
                    code = int(m.group(1))
                except (TypeError, ValueError):
                    continue
                if 100 <= code <= 599:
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
    facts = extract_producer_facts(diff_files)
    matched = _matches(facts, contract)
    verdicts: list[Verdict] = []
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
                f"{contract.endpoint.path}; Ruby diff has no matching "
                f"route. Scanned {len(facts)} route(s): "
                + (", ".join(f"{f.method} {f.url}" for f in facts[:5])
                   if facts else "(none)")
            ),
        ))

    # ── Advisory: status-code conformance (P3-T1) ─────────────────────
    expected_statuses = set(contract.error_statuses)
    if contract.response_status and contract.response_status != 200:
        expected_statuses.add(contract.response_status)
    if expected_statuses:
        found = _extract_ruby_status_codes(diff_files)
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
            f"Ruby diff has no matching client call. "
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
