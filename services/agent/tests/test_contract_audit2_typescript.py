"""test_contract_audit2_typescript.py — audit-2, group `typescript` (PR 461).

Two shapes the 2026-09-06 merge critic left open on
origin/integrate/contracts-enforcement:

  T-1  Block-comment INTERIOR still emitted facts. `extract_consumer_facts`
       pre-filtered comment-ONLY lines with `_is_comment_line` BEFORE the blob
       was built, so a bare `/*` opener never reached `_blank_comments` and the
       interior line was read as live code: a commented-out
       `this.http.get('/api/v1/old-offers')` became a consumer fact → a false
       route_lock violation (`is_related_drift`: 'offers' in 'old-offers') and
       a finalize DIVERGENCE on a CORRECT diff.

  S-1  Consumer double base prefix. Contract `GET /api/offers`; the consumer
       commits ``this.http.get(`${environment.apiUrl}/api/offers`)`` with
       `environment.apiUrl = 'https://host/api'`. The extractor folded the
       base to '' → fact `GET /api/offers`, route_lock passed, verify_consumer
       passed, finalize agreed. The browser requests `/api/api/offers` → 404
       under a GREEN contract status. The only defence was an advisory log,
       and an advisory cannot fail a todo.

The fix: resolve the base when it is knowable (`v2/contracts/base_url.py`) so
the fact is the URL the BROWSER sends and every gate judges it honestly; keep
the advisory only for a base that is genuinely unresolvable.
"""
from __future__ import annotations

import inspect
import json
import pathlib

import pytest

from v2.contracts import base_url, route_lock
from v2.contracts import typescript as ts
from v2.contracts.resolve import paths_agree
from v2.contracts.schema import Contract, HttpEndpoint

pytestmark = pytest.mark.unit


def _diff(path: str, lines: list[str]) -> dict:
    body = "\n".join("+" + ln for ln in lines)
    return {path: f"+++ b/{path}\n@@ -1,1 +1,{len(lines)} @@\n{body}\n"}


def _urls(files: dict) -> list[tuple[str, str]]:
    return sorted((f.method, f.url) for f in ts.extract_consumer_facts(files))


# ════════════════════════════════════════════════════════════════════════
# T-1 — block comments
# ════════════════════════════════════════════════════════════════════════

def test_t1_block_comment_interior_is_not_a_consumer_fact():
    """The critic's exact probe: opener, interior call, closer, live call."""
    d = _diff("src/app/offers.service.ts", [
        "/*",
        "  return this.http.get('/api/v1/old-offers');",
        "*/",
        "this.http.post('/api/v1/offers', dto);",
    ])
    assert _urls(d) == [("POST", "/api/v1/offers")]


def test_t1_no_comment_prefilter_before_the_blob_is_built():
    """The root cause was the pre-filter, not the blanker — pin its absence so
    a future 'tidy up' cannot reintroduce the hole."""
    src = inspect.getsource(ts.extract_consumer_facts)
    # The pre-filter is now NARROW: `//` lines and JSDoc `*` continuations only,
    # never a line carrying a block delimiter — those must reach
    # `_blank_comments` so the block structure survives. Dropping the
    # continuations back out is what stops a documented route becoming a fact
    # and an apostrophe in prose desyncing the quote scanner (2026-09-06
    # round-2 skeptic).
    assert "_is_comment_line" not in src and "_is_doc_continuation(t)" in src
    assert ts._is_doc_continuation(" * @deprecated use /api/x") is True
    assert ts._is_doc_continuation("// this.http.get('/x')") is True
    assert ts._is_doc_continuation("/*") is False
    assert ts._is_doc_continuation(" */") is False
    assert ts._is_doc_continuation("this.http.get('/x');") is False


def test_t1_unterminated_block_comment_blanks_only_the_jsdoc_run():
    """Closer on a CONTEXT line outside the hunk: blank the opener's line plus
    the consecutive `*` continuation lines, then RESUME code — never blank the
    rest of the file (that would erase every real call below it)."""
    d = _diff("src/app/a.service.ts", [
        "/**",
        " * @deprecated use this.http.get('/api/v1/ghost') instead",
        " * @param id the offer id",
        "this.http.post('/api/v1/live', dto);",
    ])
    assert _urls(d) == [("POST", "/api/v1/live")]
    # The documented limit: an interior line that does NOT start with `*`
    # after an unterminated opener resumes as code.
    d2 = _diff("src/app/b.service.ts", [
        "/*",
        "  return this.http.get('/api/v1/orphan');",
    ])
    assert _urls(d2) == [("GET", "/api/v1/orphan")]


def test_t1_block_comment_token_inside_a_string_literal_is_code():
    """A `/*` inside a URL literal must not open a comment and swallow the
    call below it (the blanker is quote-aware; the literal survives verbatim)."""
    d = _diff("src/app/c.service.ts", [
        "this.http.get('/api/v1/glob/*');",
        "this.http.post('/api/v1/offers', dto);",
    ])
    assert _urls(d) == [("GET", "/api/v1/glob/*"), ("POST", "/api/v1/offers")]


def test_t1_double_slash_inside_a_url_string_is_not_a_comment():
    d = _diff("src/app/d.service.ts", [
        "fetch('http://localhost:3000/api/v1/offers');",
        "// fetch('http://localhost:3000/api/v1/dead');",
    ])
    assert _urls(d) == [("GET", "/api/v1/offers")]


def test_t1_blank_comments_preserves_offsets_and_newlines():
    for blob in ("a // x\nb /* y\nz */ c",
                 "/*\n  call('/x');\n*/\nlive();",
                 "/**\n * doc\n */ live();",
                 "/*\n  unterminated('/x');\nlive();"):
        out = ts._blank_comments(blob)
        assert len(out) == len(blob)
        assert [i for i, c in enumerate(out) if c == "\n"] == \
               [i for i, c in enumerate(blob) if c == "\n"]


# ════════════════════════════════════════════════════════════════════════
# S-1 — base-URL resolution
# ════════════════════════════════════════════════════════════════════════

def test_base_url_primitives():
    assert base_url.path_of("https://host/api") == "/api"
    assert base_url.path_of("https://host/api/") == "/api"
    assert base_url.path_of("https://host") == ""
    assert base_url.path_of("https://host/") == ""
    assert base_url.path_of("/api/v1") == "/api/v1"
    assert base_url.path_of("api") == "/api"
    assert base_url.path_of("${HOST}/api") == ""          # unresolvable
    assert base_url.path_of("") == ""
    assert base_url.norm_member("API_URL") == "apiurl"
    for name in ("apiUrl", "API_URL", "baseUrl", "apiBase", "NEXT_PUBLIC_API_URL",
                 "VITE_API_URL", "apiBaseUrl"):
        assert base_url.is_base_member(name), name
    # TIGHT on purpose: these name a route just as often as a root.
    for name in ("url", "base", "api", "host", "offersUrl", "id"):
        assert not base_url.is_base_member(name), name


def test_bases_from_diff_reads_environment_config_env_and_same_file():
    d = {
        **_diff("src/environments/environment.ts",
                ["export const environment = { production: false, apiUrl: 'https://host/api' };"]),
        **_diff("src/config.ts", ["export const apiBase = '/gw';"]),
        **_diff(".env", ["NEXT_PUBLIC_API_URL=https://host/edge", "# comment", "OTHER=x"]),
        **_diff("src/app/a.service.ts", ["  private baseUrl: string = '/api';"]),
    }
    m = base_url.bases_from_diff(d)
    assert m["apiurl"] == "/api"
    assert m["apibase"] == "/gw"
    assert m["nextpublicapiurl"] == "/edge"
    assert m["baseurl"] == "/api"


def test_bases_from_diff_drops_an_ambiguous_member():
    """Two services each declaring their own `apiUrl` with DIFFERENT roots:
    the name no longer identifies a base → resolve nothing rather than glue
    the wrong root onto a call."""
    d = {**_diff("src/environments/environment.ts", ["  apiUrl: 'https://a/api',"]),
         **_diff("src/environments/environment.prod.ts", ["  apiUrl: 'https://b/gw',"])}
    assert "apiurl" not in base_url.bases_from_diff(d)


def test_s1_double_prefix_resolves_to_the_url_the_browser_sends():
    d = {**_diff("src/environments/environment.ts",
                 ["export const environment = { apiUrl: 'https://host/api' };"]),
         **_diff("src/app/offers.service.ts",
                 ["  getOffers() { return this.http.get<Offer[]>(`${environment.apiUrl}/api/offers`); }"])}
    facts = ts.extract_consumer_facts(d)
    assert [(f.method, f.url) for f in facts] == [("GET", "/api/api/offers")]
    f = facts[0]
    assert f.base_url == "/api"
    # Resolved ⇒ the advisory is silent; the gates carry the verdict now.
    assert f.double_prefix_suspect is False


def test_s1_resolved_base_makes_a_CORRECT_call_an_exact_match():
    """The same resolution must not invent drift: with the base folded in, a
    correct call matches the contract EXACTLY instead of by suffix tolerance."""
    d = {**_diff("src/environments/environment.ts",
                 ["export const environment = { apiUrl: 'https://host/api' };"]),
         **_diff("src/app/offers.service.ts",
                 ["  getOffers() { return this.http.get(`${environment.apiUrl}/offers`); }"])}
    facts = ts.extract_consumer_facts(d)
    assert [(f.method, f.url) for f in facts] == [("GET", "/api/offers")]
    assert route_lock.check_party("consumer", ("GET", "/api/offers"), facts) is None
    assert route_lock.double_prefix_violation(("GET", "/api/offers"), facts) is None


def test_s1_known_root_base_is_never_a_suspect():
    """`apiUrl = 'https://host'` has no path to repeat — the old heuristic
    flagged it anyway (advisory noise on correct code)."""
    d = {**_diff("src/environments/environment.ts",
                 ["export const environment = { apiUrl: 'https://host' };"]),
         **_diff("src/app/offers.service.ts",
                 ["  all() { return this.http.get(`${environment.apiUrl}/api/offers`); }"])}
    facts = ts.extract_consumer_facts(d)
    assert [(f.method, f.url) for f in facts] == [("GET", "/api/offers")]
    assert facts[0].double_prefix_suspect is False
    assert facts[0].base_url == ""


def test_s1_unresolvable_base_keeps_the_precise_advisory():
    """Nothing in the diff declares `apiUrl` → the advisory is the last
    resort, and it fires ONLY for a base-named head + an `/api/` literal."""
    d = _diff("src/app/a.service.ts", [
        "this.http.get(this.apiUrl + '/api/settings/x');",
        "this.http.get(`${this.base}/v1/offers`);",
        "this.http.get('/api/plain');",
    ])
    by = {f.url: f for f in ts.extract_consumer_facts(d)}
    assert by["/api/settings/x"].double_prefix_suspect is True
    assert by["/v1/offers"].double_prefix_suspect is False
    assert by["/api/plain"].double_prefix_suspect is False
    assert all(f.base_url == "" for f in by.values())


def test_s1_same_file_base_literal_is_resolved_and_flagged():
    """`private baseUrl: string = '/api';` in the service itself — the base is
    in the diff, so the doubled call is a fact, not a guess."""
    d = _diff("src/app/offers.service.ts", [
        "  private baseUrl: string = '/api';",
        "  all() { return this.http.get(`${this.baseUrl}/api/offers`); }",
    ])
    facts = ts.extract_consumer_facts(d)
    assert [(f.method, f.url) for f in facts] == [("GET", "/api/api/offers")]
    assert facts[0].base_url == "/api" and facts[0].double_prefix_suspect is False


def test_head_base_never_prepends_a_base_the_evaluator_already_inlined():
    """`${this.baseUrl}/api/x` where the const map resolved `baseUrl` to
    `/api`: the URL evaluator already used it, so prepending again would
    invent `/api/api/api/x`."""
    assert base_url.head_base("`${environment.apiUrl}/api/x`", {"apiurl": "/api"},
                              lambda t: "") == ("/api", "/api", True)
    assert base_url.head_base("`${this.baseUrl}/api/x`", {"baseurl": "/api"},
                              lambda t: "/api") == ("", "/api", True)
    # not a base-named head → never resolved through the base map
    assert base_url.head_base("`${API.OFFERS}/x`", {"offers": "/api"},
                              lambda t: "") == ("", "", False)
    assert base_url.head_base("'/api/x'", {"apiurl": "/api"}, lambda t: "") == ("", "", False)
    # base-named head the map does not know
    assert base_url.head_base("this.apiUrl + '/api/x'", {}, lambda t: "") == ("", "", False)
    assert base_url.head_base("this.apiUrl + '/api/x'", {"apiurl": "/gw"},
                              lambda t: "") == ("/gw", "/gw", True)


def test_head_expr_reads_the_leading_head_only():
    assert base_url.head_expr("`${environment.apiUrl}/api/x`") == "environment.apiUrl"
    assert base_url.head_expr("environment.apiUrl + '/api/x'") == "environment.apiUrl"
    assert base_url.head_expr("`/api/${id}`") == ""
    assert base_url.head_expr("'/api/x'") == ""


# ── the double-prefix predicate itself ───────────────────────────────────

def test_double_prefix_predicate():
    assert base_url.double_prefix("/api/api/offers", "/api/offers") == "/api"
    assert base_url.double_prefix("/API/api/Offers", "/api/offers") == "/api"
    # NOT a repeat: extra head is not a prefix of the declared path.
    assert base_url.double_prefix("/api/v1/offers", "/offers") == ""
    assert base_url.double_prefix("/gw/api/offers", "/api/offers") == ""
    # The prefix-LOST shape `paths_agree` exists to tolerate must stay clean.
    assert base_url.double_prefix("/current", "/api/national-day-offer/current") == ""
    assert paths_agree("/current", "/api/national-day-offer/current") is True
    assert base_url.double_prefix("/api/offers", "/api/offers") == ""


def test_double_prefix_is_invisible_to_paths_agree():
    """Why a dedicated predicate exists at all: the shared agreement rule
    CANNOT distinguish a doubled base from a dropped controller prefix."""
    assert paths_agree("/api/api/offers", "/api/offers") is True


# ── route_lock verdict ───────────────────────────────────────────────────

def _facts_for_s1():
    d = {**_diff("src/environments/environment.ts",
                 ["export const environment = { apiUrl: 'https://host/api' };"]),
         **_diff("src/app/offers.service.ts",
                 ["  all() { return this.http.get<Offer[]>(`${environment.apiUrl}/api/offers`); }"])}
    return d, ts.extract_consumer_facts(d)


def test_s1_route_lock_raises_a_violation_that_names_the_double_prefix():
    _d, facts = _facts_for_s1()
    canonical = ("GET", "/api/offers")
    # The generic check agrees (suffix tolerance) — that is the whole trap.
    assert route_lock.check_party("consumer", canonical, facts) is None
    v = route_lock.double_prefix_violation(canonical, facts)
    assert v == {"role": "consumer",
                 "canonical": {"method": "GET", "path": "/api/offers"},
                 "emitted": ["GET /api/api/offers"],
                 "double_prefix": "/api"}
    v["contract_id"] = "offers_list"
    d = route_lock.corrective_directive([v])
    assert "DOUBLE BASE PREFIX" in d
    assert "already ends with `/api`" in d.lower() or "ALREADY ends with `/api`" in d
    assert "/api/api/offers" in d and "offers_list" in d
    assert "GET /api/offers" in d


def test_s1_route_lock_wires_the_double_prefix_check_into_find_violations():
    src = inspect.getsource(route_lock.find_violations)
    assert "double_prefix_violation(canonical, facts)" in src
    # The advisory stays for the unresolvable case.
    assert "_log_double_prefix_suspects(pid_s, cons_facts)" in src


def test_s1_double_prefix_violation_ignores_unresolved_and_producer_shapes():
    class _F:
        def __init__(self, m, u, b=""):
            self.method, self.url, self.base_url = m, u, b
    canonical = ("GET", "/api/offers")
    # base unknown → no verdict, only the advisory
    assert route_lock.double_prefix_violation(canonical, [_F("GET", "/api/api/offers")]) is None
    # wrong verb → not this contract's call
    assert route_lock.double_prefix_violation(
        canonical, [_F("POST", "/api/api/offers", "/api")]) is None
    # prefix-lost producer-style fact → never a double prefix
    assert route_lock.double_prefix_violation(canonical, [_F("GET", "/offers", "/api")]) is None


# ── verify_consumer verdict ──────────────────────────────────────────────

def _contract(method: str, path: str) -> Contract:
    return Contract(id="offers_list", endpoint=HttpEndpoint(method=method, path=path))


def test_s1_verify_consumer_fails_and_says_why():
    d, _facts = _facts_for_s1()
    v = [x for x in ts.verify_consumer(_contract("GET", "/api/offers"), d)
         if x.check == "endpoint_called"][0]
    assert v.passed is False
    assert "base URL is ALREADY /api" in v.detail
    assert "/api/api/offers" in v.detail


def test_s1_verify_consumer_still_passes_the_correct_call():
    d = {**_diff("src/environments/environment.ts",
                 ["export const environment = { apiUrl: 'https://host/api' };"]),
         **_diff("src/app/offers.service.ts",
                 ["  all() { return this.http.get(`${environment.apiUrl}/offers`); }"])}
    v = [x for x in ts.verify_consumer(_contract("GET", "/api/offers"), d)
         if x.check == "endpoint_called"][0]
    assert v.passed is True


def test_s1_verify_consumer_still_tolerates_a_dropped_prefix():
    """A consumer that legitimately calls the un-prefixed path (no base in the
    diff) must keep passing — the new rule only judges RESOLVED bases."""
    d = _diff("src/app/offers.service.ts",
              ["  all() { return this.http.get(`${this.base}/offers`); }"])
    v = [x for x in ts.verify_consumer(_contract("GET", "/api/offers"), d)
         if x.check == "endpoint_called"][0]
    assert v.passed is True


# ── workspace fallback (requirement 2) ───────────────────────────────────

def test_bases_from_workspace_reads_exactly_the_documented_files(tmp_path):
    (tmp_path / "src" / "environments").mkdir(parents=True)
    (tmp_path / "src" / "environments" / "environment.ts").write_text(
        "export const environment = { production: false, apiUrl: 'https://host/api' };\n")
    (tmp_path / "src" / "app" / "core").mkdir(parents=True)
    (tmp_path / "src" / "app" / "core" / "api.config.ts").write_text(
        "export const apiBase = '/gw';\n")
    (tmp_path / ".env.production").write_text("VITE_API_URL=https://host/edge\n")
    # NOT consulted — a contract gate must never turn into a full-tree scan.
    (tmp_path / "src" / "app" / "core" / "deep").mkdir()
    (tmp_path / "src" / "app" / "core" / "deep" / "settings.ts").write_text(
        "export const apiUrl = '/never-read';\n")
    m = base_url.bases_from_workspace([str(tmp_path)])
    assert m == {"apiurl": "/api", "apibase": "/gw", "viteapiurl": "/edge"}
    assert base_url.bases_from_workspace([str(tmp_path / "nope")]) == {}
    assert base_url.bases_from_workspace([]) == {}


def test_workspace_roots_resolve_through_the_pool_only(tmp_path, monkeypatch):
    from v2 import workspace_pool
    monkeypatch.setattr(workspace_pool, "is_enabled", lambda: False)
    assert base_url.roots_for("spec_1", "proj_fe") == []
    monkeypatch.setattr(workspace_pool, "is_enabled", lambda: True)
    monkeypatch.setattr(workspace_pool, "workspace_path", lambda s, p: str(tmp_path))
    monkeypatch.setattr(workspace_pool, "has_existing_checkout", lambda p: False)
    assert base_url.roots_for("spec_1", "proj_fe") == []
    monkeypatch.setattr(workspace_pool, "has_existing_checkout", lambda p: True)
    assert base_url.roots_for("spec_1", "proj_fe") == [str(tmp_path)]
    assert base_url.roots_for("", "proj_fe") == []


def test_extract_consumer_facts_accepts_workspace_roots(tmp_path):
    """The base lives on disk, not in the diff — the same resolution applies,
    and the diff still WINS when it declares the member itself."""
    (tmp_path / "src" / "environments").mkdir(parents=True)
    (tmp_path / "src" / "environments" / "environment.ts").write_text(
        "export const environment = { apiUrl: 'https://host/api' };\n")
    d = _diff("src/app/offers.service.ts",
              ["  all() { return this.http.get(`${environment.apiUrl}/api/offers`); }"])
    assert _urls(d) == [("GET", "/api/offers")]                      # no root → old fold
    facts = ts.extract_consumer_facts(d, workspace_roots=[str(tmp_path)])
    assert [(f.method, f.url) for f in facts] == [("GET", "/api/api/offers")]
    both = {**_diff("src/environments/environment.ts",
                    ["export const environment = { apiUrl: 'https://host/gw' };"]), **d}
    facts = ts.extract_consumer_facts(both, workspace_roots=[str(tmp_path)])
    assert [(f.method, f.url) for f in facts] == [("GET", "/gw/api/offers")]


# ── false-positive measurement of the OLD advisory ───────────────────────

# (probe, base value declared in the diff or None, the runtime truth: does the
#  request path actually repeat the base?)
_FP_PROBES = [
    ("`${environment.apiUrl}/api/offers`", "https://host/api", True),
    ("`${environment.apiUrl}/api/offers`", "https://host", False),
    ("`${environment.apiUrl}/offers`", "https://host/api", False),
    ("`${environment.apiUrl}/api/offers`", "/api", True),
    ("`${environment.apiUrl}/api/offers`", "https://host/", False),
]


def _probe_facts(expr: str, base_value):
    files = _diff("src/app/p.service.ts", [f"  go() {{ return this.http.get({expr}); }}"])
    if base_value is not None:
        files.update(_diff("src/environments/environment.ts",
                           [f"export const environment = {{ apiUrl: '{base_value}' }};"]))
    return ts.extract_consumer_facts(files)


def test_old_double_prefix_heuristic_false_positive_rate_is_measured():
    """The old advisory judged the SPELLING of the literal, never the base:
    it fired on every `<base-ish head>` + `/api/…` call. On the resolvable
    probe set that is a 50% false-positive rate among its fires; resolution
    replaces all of them with a fact the gates can judge."""
    old_fires = new_fires = old_false = 0
    verdicts = []
    for expr, base_value, truly_doubled in _FP_PROBES:
        # OLD behaviour, reconstructed exactly: the literal's spelling alone.
        arg = expr
        old = ts._is_double_prefix_suspect(arg, {}, {})
        facts = _probe_facts(expr, base_value)
        assert len(facts) == 1, expr
        f = facts[0]
        old_fires += int(old)
        old_false += int(old and not truly_doubled)
        new_fires += int(f.double_prefix_suspect)
        verdicts.append(bool(base_url.double_prefix(f.url, "/api/offers")) if f.base_url
                        else None)
    # Old: 4 fires, 2 of them on code that was never doubled.
    assert (old_fires, old_false) == (4, 2)
    # New: zero advisory noise on a resolvable base …
    assert new_fires == 0
    # … and a hard verdict on exactly the two real ones (False = base known and
    # NOT repeated, None = base is a site root, so there is nothing to repeat).
    assert verdicts == [True, None, False, True, None]


# ── hygiene ──────────────────────────────────────────────────────────────

def test_new_module_logs_instead_of_printing_and_never_swallows_silently():
    src = pathlib.Path(base_url.__file__).read_text()
    assert "print(" not in src
    assert "get_logger(" in src
    assert "except:" not in src
    # every `except` in the module names a concrete type AND logs
    for chunk in src.split("except ")[1:]:
        assert chunk.split(":")[0].strip(), "bare except"
        assert "_log." in chunk.split("\n\n")[0], chunk[:200]


def test_incident_witnesses_cover_this_group():
    ledger = json.loads(
        (pathlib.Path(__file__).parent / "incident_witnesses.json").read_text())
    mine = [w for w in ledger["witnesses"]
            if w.get("guard_test") == "tests/test_contract_audit2_typescript.py"]
    assert len(mine) >= 2
    for w in mine:
        assert (pathlib.Path(__file__).parent.parent / w["file"]).exists()
