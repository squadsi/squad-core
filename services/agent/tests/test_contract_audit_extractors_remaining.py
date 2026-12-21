"""Contract-extractor audit, "extractors-remaining" group (2026-09-06, PR 461).

Every extractor defect the from-scratch audit reproduced in the language
adapters, pinned by the shape that failed. One section per adapter:

  A. C#  — attribute templates are read ONLY from string literals; groups
     survive removed lines / multi-line attributes / CRLF / `@@ … @@ text`
     headers; a body-only edit still emits; comments never name the action;
     an unresolved `[controller]`/`[action]` skips the fact; a new controller
     resets the class prefix; helper/nested classes keep the context; several
     class `[Route]`s emit one fact each; MapGroup chains join; the HttpClient
     side joins a wrapped path literal, folds `+ id`, reads nested generics
     and keeps a bare `"templates"` for the HttpClient-only methods.
  B. TypeScript — a deleted file yields nothing; receivers through `?.` are
     named; non-HTTP receivers are dropped; unknown receivers need an HTTP
     word or a const-resolved argument; nested template groups fold
     depth-aware; ternaries emit per branch; bare identifiers resolve only
     from same-file declarations (never object keys, never spec files);
     comments are blanked quote-aware; `.request(verb, url)` / config-object
     / helper-wrapped / same-file-const forms extract; fetch reads its own
     second argument only; test paths are suffixes + unambiguous dirs; Nest
     `@Controller` is positional; a third-party host is not a route fact;
     `axios.create({ baseURL })` prefixes its instance's calls.
  C. Python — APIRouter / include_router / Blueprint prefixes; Django
     urlpatterns as method ANY with `routes_agree` treating ANY as a wildcard
     on the extracted side only; session/await dedupe; test modules skipped.
  D. Java — class prefix from context lines and from the class line; JAX-RS
     `@Path` after `@GET`; mapping arrays; Micronaut `@Controller`.
  E. Go / Ruby / PHP — chi `r.Route` nesting + `r.With(...).Get`; Rails
     no-slash `get`, `resources` expansion, namespace/scope; Laravel prefix
     groups and resource/apiResource expansion.
  F. Executor — the per-file diff capture pins `+++ b/<path>` headers via
     `-c diff.noprefix=false -c diff.mnemonicPrefix=false -c core.quotePath=false`.
"""
from __future__ import annotations

import inspect
from types import SimpleNamespace as NS

import pytest

from v2.contracts import csharp, go, java, php, ruby
from v2.contracts import python as py_adapter
from v2.contracts import typescript as ts
from v2.contracts.diff_capture import GIT_DIFF_HEADER_CONFIG, git_diff_cached_cmd
from v2.contracts.diff_walk import added_lines_for, diff_lines, is_deleted_file
from v2.contracts.resolve import ANY_METHOD, routes_agree

pytestmark = pytest.mark.unit


def _p(files):
    return sorted({(f.method, f.url) for f in csharp.extract_producer_facts(files)})


def _c(files):
    return sorted({(f.method, f.url) for f in csharp.extract_consumer_facts(files)})


def _tp(files):
    return sorted({(f.method, f.url) for f in ts.extract_producer_facts(files)})


def _tc(files):
    return sorted({(f.method, f.url) for f in ts.extract_consumer_facts(files)})


# ── A. C# ─────────────────────────────────────────────────────────────────
def test_cs_attribute_template_only_from_string_literal():
    """(a) `nameof(Get)` / `Routes.Create` skip the fact instead of collapsing
    to the bare class prefix; `@"…"`, `$"…{{id}}"` and a multi-line attribute
    are accepted."""
    d = {"Controllers/UsersController.cs": (
        '+[Route("api/users")]\n+public class UsersController : ControllerBase {\n'
        '+    [HttpGet(nameof(Get))]\n+    public IActionResult Get() {}\n'
        '+    [HttpPost(Routes.Create)]\n+    public IActionResult Create() {}\n'
        '+    [HttpPut(@"verbatim/{id}")]\n+    public IActionResult Put() {}\n'
        '+    [HttpDelete(\n+        "multi/{id}",\n+        Name = "Del")]\n+    public IActionResult Del() {}\n'
        '+    [HttpPatch($"interp/{{id}}")]\n+    public IActionResult Pa() {}\n'
        '+}\n')}
    assert _p(d) == [("DELETE", "/api/users/multi/{id}"), ("PATCH", "/api/users/interp/{id}"),
                     ("PUT", "/api/users/verbatim/{id}")]
    assert csharp._attr_template("(nameof(Get))") is None
    assert csharp._attr_template('(Name = "x")') == ""
    assert csharp._attr_template('("api/x", Order = 1, Name = "Users")') == "api/x"


def test_cs_path_literal_on_next_line_and_concat_param():
    """(b) minimal-API / HttpClient calls wrapped after the paren; (c)
    `"/api/orders/" + id` folds the runtime piece to `{p}`."""
    assert _p({"Program.cs": '+app.MapGet(\n+    "/api/health",\n+    () => Results.Ok());\n'}) == [("GET", "/api/health")]
    assert _c({"Svc.cs": '+var r = await _http.PostAsJsonAsync(\n+    "/api/orders", dto);\n'}) == [("POST", "/api/orders")]
    assert _c({"Svc.cs": '+var r = await _http.GetAsync("/api/orders/" + id);\n'}) == [("GET", "/api/orders/{p}")]
    assert _c({"Svc.cs": '+var r = await _http.SendAsync(new HttpRequestMessage(HttpMethod.Put,\n+    "/api/x/" + id + "/items"));\n'}) == [("PUT", "/api/x/{p}/items")]


def test_cs_new_controller_resets_context_and_helper_classes_keep_it():
    """(d) + (1) nested/partial: a second controller without [Route] does not
    inherit the first's prefix; a helper DTO is never adopted as
    `[controller]`; a class inheriting ControllerBase without the suffix is
    `[controller]` AS-IS; a nested class keeps the enclosing context."""
    d = {"Controllers/Multi.cs": (
        '+[Route("api/first")]\n+public class FirstController : ControllerBase {\n'
        '+    [HttpGet("a")] public IActionResult A() => Ok();\n+}\n'
        '+public class SecondController : ControllerBase {\n'
        '+    [HttpGet("b")] public IActionResult B() => Ok();\n+}\n')}
    assert _p(d) == [("GET", "/api/first/a"), ("GET", "/b")]
    d2 = {"Controllers/OrdersController.cs": (
        '+public class OrderDto { public int Id; }\n'
        '+[ApiController]\n+[Route("api/[controller]")]\n+public class OrdersController : ControllerBase {\n'
        '+    [HttpGet("x")] public IActionResult X() => Ok();\n+}\n')}
    assert _p(d2) == [("GET", "/api/Orders/x")]
    d3 = {"Controllers/Foo.cs": (
        '+public class Helper { }\n'
        '+[Route("api/[controller]")]\n+public class Widgets : ControllerBase {\n'
        '+    [HttpGet("x")] public IActionResult X() => Ok();\n+}\n')}
    assert _p(d3) == [("GET", "/api/Widgets/x")]
    d4 = {"Controllers/PeopleController.cs": (
        '+[Route("api/[controller]")]\n+public partial class People : ControllerBase {\n'
        '+    public class Nested { public int X; }\n'
        '+    [HttpGet("x")] public IActionResult X() => Ok();\n+}\n')}
    assert _p(d4) == [("GET", "/api/People/x")]


def test_cs_comments_never_name_the_action_and_param_attrs_are_skipped():
    """(e) a trailing `// creates (x)` / `/* legacy(list) */` is stripped
    before the inline-declaration tail; `[FromBody]` never becomes [action]."""
    d = {"Controllers/UsersController.cs": (
        '+[Route("api/[controller]/[action]")]\n+public class UsersController : ControllerBase {\n'
        '+    [HttpPost] // creates (x)\n+    public IActionResult Create([FromBody] Dto d) {}\n'
        '+    [HttpGet] /* legacy(list) */\n+    public IActionResult List([FromQuery(Name = "q")] string q) {}\n'
        '+}\n')}
    assert _p(d) == [("GET", "/api/Users/List"), ("POST", "/api/Users/Create")]
    assert csharp._action_name('[HttpGet("{id}")] public async Task<ActionResult<List<Dto>>> Get(int id) => Ok();') == "Get"
    assert csharp._decl_tail('[HttpGet("a]b")] [Authorize] public IActionResult Get() {}') == "public IActionResult Get() {}"


def test_cs_removed_line_inside_group_and_body_only_edit():
    """(f) a removed sibling attribute does not split the group and the fact
    is named after the method, not the attribute; (g) a body-only edit of an
    existing action still emits its fact."""
    d = {"Controllers/UsersController.cs": (
        '@@ -10,6 +10,6 @@\n'
        '     [Route("[controller]/[action]")]\n'
        '     [HttpPost]\n'
        '-    [Authorize(Roles = "Admin")]\n'
        '+    [Authorize(Roles = "Owner")]\n'
        '     public IActionResult Invite() {}\n')}
    assert _p(d) == [("POST", "/Users/Invite")]
    d2 = {"Controllers/UsersController.cs": (
        '@@ -10,6 +10,8 @@\n'
        '     [HttpPost("invite")]\n'
        '     public IActionResult Invite() {\n'
        '+        var x = 1;\n'
        '+        return Ok(x);\n'
        '     }\n')}
    assert _p(d2) == [("POST", "/invite")]
    d3 = {"Controllers/UsersController.cs": (
        '@@ -10,6 +10,6 @@\n'
        '     [HttpPost("invite")]\n'
        '     public IActionResult Invite() {\n'
        '         return Ok();\n'
        '     }\n'
        '     [HttpGet("other")]\n'
        '     public IActionResult Other() {\n'
        '+        return Ok(1);\n'
        '     }\n')}
    assert _p(d3) == [("GET", "/other")], "only the method whose BODY changed"


def test_cs_unresolved_token_skips_fact():
    """(h) `[controller]` with no class in the hunk and a non-controller file
    name, or an unresolved `[action]`, never emits `{controller}`."""
    d = {"Misc/Thing.cs": '@@ -5,2 +5,3 @@\n     [Route("api/[controller]")]\n+    [HttpGet("x")]\n+    public IActionResult X() => Ok();\n'}
    assert _p(d) == []
    assert csharp._expand_tokens("/api/[controller]/[action]", "Users", "", "") is None
    assert csharp._expand_tokens("/api/[controller]", "", "", "") is None
    assert csharp._expand_tokens("/api/[controller]/[action]", "Users", "Get", "") == "/api/Users/Get"


def test_cs_multiple_class_routes_and_nested_mapgroups():
    """(i) one fact per class-level [Route]; (j) nested MapGroup chains join
    every prefix (variables and inline chains)."""
    d = {"Controllers/UsersController.cs": (
        '+[Route("api/v1/users")]\n+[Route("api/v2/users")]\n+public class UsersController : ControllerBase {\n'
        '+    [HttpGet("{id}")] public IActionResult Get(int id) => Ok();\n+}\n')}
    assert _p(d) == [("GET", "/api/v1/users/{id}"), ("GET", "/api/v2/users/{id}")]
    d2 = {"Program.cs": (
        '+var api = app.MapGroup("/api");\n+var v1 = api.MapGroup("/v1");\n+var users = v1.MapGroup("/users");\n'
        '+users.MapGet("/{id}", GetUser);\n'
        '+app.MapGroup("/a").MapGroup("/b").MapPost("/c", H);\n')}
    assert _p(d2) == [("GET", "/api/v1/users/{id}"), ("POST", "/a/b/c")]


def test_cs_consumer_nested_generics_and_httpclient_only_bare_literals():
    """(k) `GetFromJsonAsync<List<Dto>>`; (l) the no-slash drop applies to
    GetAsync/SendAsync only — `PostAsJsonAsync("templates")` stays."""
    d = {"Svc.cs": ('+var r = await _http.GetFromJsonAsync<List<Dto>>("/api/orders");\n'
                    '+var s = await _http.GetFromJsonAsync<Dictionary<string, List<Dto>>>("/api/x");\n')}
    assert _c(d) == [("GET", "/api/orders"), ("GET", "/api/x")]
    d2 = {"Svc.cs": '+await _http.PostAsJsonAsync("templates", dto);\n+await _cache.GetAsync("cachekey");\n+await _http.SendAsync(req);\n'}
    assert _c(d2) == [("POST", "/templates")]


def test_cs_route_named_args_crlf_and_hunk_shapes():
    """(1) `[Route("x", Order = 1, Name = "…")]`, a multi-line attribute with
    CRLF endings, a hunk that starts mid-attribute-group, and a `@@ … @@
    trailing text` header."""
    d = {"Controllers/UsersController.cs": (
        '+[Route("api/users", Order = 1, Name = "Users")]\r\n+public class UsersController : ControllerBase {\r\n'
        '+    [HttpGet(\r\n+        "{id}",\r\n+        Name = "GetUser")]\r\n+    public IActionResult Get(int id) => Ok();\r\n+}\r\n')}
    assert _p(d) == [("GET", "/api/users/{id}")]
    d2 = {"Controllers/Api.cs": (
        '@@ -20,3 +20,5 @@ public class ItemsController : ControllerBase\n'
        '     [HttpGet("{id}")]\n'
        '+    [ProducesResponseType(200)]\n'
        '+    public IActionResult Get(int id) => Ok();\n')}
    assert _p(d2) == [("GET", "/{id}")]
    d3 = {"Controllers/PeopleController.cs": (
        '@@ -1,3 +1,5 @@ trailing text here\n'
        '+[Route("api/x")]\n+public class XController : ControllerBase {\n+    [HttpGet("y")] public IActionResult Y() => Ok();\n+}\n')}
    assert _p(d3) == [("GET", "/api/x/y")]
    rows = diff_lines("@@ -1,2 +7,3 @@ public class Foo\r\n+a\r\n b\r\n")
    assert rows == [("@", "public class Foo", 7), ("+", "a", 7), (" ", "b", 8)]


# ── B. TypeScript ─────────────────────────────────────────────────────────
def test_ts_deleted_file_yields_nothing_and_fallback_only_without_markers():
    """(m) `+++ /dev/null` never resurrects removed calls; the whole-file
    fallback runs only when the text has no `+++ ` and no `@@` line."""
    d = {"src/old.service.ts": (
        'diff --git a/src/old.service.ts b/src/old.service.ts\n--- a/src/old.service.ts\n+++ /dev/null\n@@ -1,3 +0,0 @@\n'
        "-  this.http.get('/api/old');\n-  x();\n")}
    assert _tc(d) == []
    assert is_deleted_file(d["src/old.service.ts"])
    assert added_lines_for("src/old.service.ts", d["src/old.service.ts"]) == []
    assert _tc({"src/a.ts": "this.http.get('/api/whole');"}) == [("GET", "/api/whole")]
    assert added_lines_for("a.ts", "@@ -1,1 +1,2 @@\n x\n+y\n") == [(2, "y")]
    assert _tp(d) == []


def test_ts_receivers_optional_chaining_non_http_and_unknown():
    """(n) `?.` receivers are named; ctx/redis/router/app/req/pending* are
    never HTTP; an unknown receiver needs an HTTP word in its tokens or a
    const-resolved argument."""
    d = {"src/a.ts": (
        "+ this.http?.get('/api/a');\n"
        "+ ctx.get('/api/b');\n+ redis.get('/api/c');\n+ router.get('/api/d', h);\n+ app.get('/api/e');\n"
        "+ pendingRequests.get('/api/f');\n+ req.get('/api/g');\n"
        "+ this.apiGateway.get('/api/h');\n+ this.myBackendClient.post('/api/i', {});\n+ this.myThing.get('/api/j');\n"
        "+ this.myThing.get(ROUTES.K);\n+ export const ROUTES = { K: '/api/k' };\n")}
    assert _tc(d) == [("GET", "/api/a"), ("GET", "/api/h"), ("GET", "/api/k"), ("POST", "/api/i")]
    assert ts._looks_http("apiGateway") and ts._looks_http("my_backend") and not ts._looks_http("myThing")


def test_ts_nested_template_groups_and_ternary_branches():
    """(o) `${a(`${b}`)}` is one group; (p) a ternary emits one fact per branch."""
    assert _tc({"src/a.ts": "+ this.http.get(`${this.base}/api/x/${enc(`${id}`)}/items`);\n"}) == [("GET", "/api/x/{p}/items")]
    assert _tc({"src/a.ts": "+ this.http.get(isAdmin ? '/api/admin/users' : '/api/users');\n"}) == \
        [("GET", "/api/admin/users"), ("GET", "/api/users")]
    assert ts._split_ternary("a?.b ?? '/x'") == ["a?.b ?? '/x'"]
    assert ts._split_ternary("f(a ? 1 : 2) ? '/a' : '/b'") == ["'/a'", "'/b'"]


def test_ts_bare_identifier_resolves_from_same_file_declarations_only():
    """(q) `const url = '/x'; fetch(url)` resolves; an object-literal KEY named
    `url` in another file does not; a spec file never feeds the const map."""
    d = {"src/a.ts": "+ const url = '/api/from-const';\n+ fetch(url);\n",
         "src/b.ts": "+ const cfg = { url: '/api/from-key' };\n+ fetch(url);\n",
         "src/c.spec.ts": "+ const url2 = '/api/from-test';\n",
         "src/d.ts": "+ fetch(url2);\n+ this.http.get(url2);\n"}
    assert _tc(d) == [("GET", "/api/from-const")]
    assert "url2" not in ts._build_endpoint_const_map(d)
    assert ts._local_decl_map("+const url: string = '/a';\n let p = '/b';\n-var q = '/c';\n") == {"url": "/a", "p": "/b"}


def test_ts_comments_blanked_quote_aware():
    """(r) block-comment interiors and `//` tails are blanked before matching;
    `'http://x'` is not a comment; offsets (line numbers) survive."""
    d = {"src/a.ts": ("+ /* this.http.get('/api/dead'); */ this.http.get('/api/live'); // this.http.get('/api/trail')\n"
                      "+ const s = 'http://x/not-a-comment'; this.http.post('/api/b', s);\n")}
    facts = ts.extract_consumer_facts(d)
    assert sorted((f.method, f.url, f.line_no) for f in facts) == [("GET", "/api/live", 1), ("POST", "/api/b", 2)]
    blob = "a // x\nb /* y\nz */ c"
    assert ts._blank_comments(blob) == "a     \nb     \n     c" and len(ts._blank_comments(blob)) == len(blob)


def test_ts_request_forms_and_fetch_reads_only_its_own_options():
    """(s) `.request(verb, url)`, `axios({url, method})`, `axios.request({…})`,
    a helper-wrapped literal, a same-file const; fetch's verb comes ONLY from
    its own second-argument object literal — `fetch(url, opts)` emits nothing,
    a later `{ method }` in the blob is never read."""
    d = {"src/a.ts": (
        "+ this.client.request('POST', '/api/r1');\n"
        "+ axios({ url: '/api/r2', method: 'put' });\n"
        "+ axios.request({ method: 'delete', url: '/api/r3' });\n"
        "+ this.http.get(this.url('/api/r4'));\n"
        "+ const url = '/api/r5'; fetch(url);\n"
        "+ fetch('/api/r6', { method: 'POST' });\n"
        "+ fetch('/api/r7', opts); const later = { method: 'DELETE' };\n"
        "+ fetch('/api/r8');\n"
        "+ fetch('/api/r9', { method: verb });\n")}
    assert _tc(d) == [("DELETE", "/api/r3"), ("GET", "/api/r4"), ("GET", "/api/r5"), ("GET", "/api/r8"),
                      ("POST", "/api/r1"), ("POST", "/api/r6"), ("PUT", "/api/r2")]
    assert ts._extract_fetch_method("{ method: verb }") == "" and ts._extract_fetch_method("{ body: x }") == "GET"


def test_ts_test_path_is_suffix_or_unambiguous_dir():
    """(t) `tests/`, `spec/`, `e2e/` are feature folders, never test markers."""
    assert not ts._is_test_path("src/tests/helpers.ts")
    assert not ts._is_test_path("src/spec/feature.ts")
    assert not ts._is_test_path("src/e2e/flow.ts")
    assert not ts._is_test_path("src/app/tests.service.ts")
    for p in ("src/__tests__/a.ts", "src/__mocks__/a.ts", "cypress/a.ts", "a.spec.ts", "a.test.tsx",
              "a.e2e-spec.ts", "a.cy.ts", "a.stories.tsx"):
        assert ts._is_test_path(p), p


def test_ts_nest_controller_prefix_is_positional():
    """(u) the last `@Controller` ABOVE the method, not the last in the file."""
    d = {"src/a.controller.ts": (
        "+@Controller('first')\n+export class A {\n+  @Get('x') x() {}\n+}\n"
        "+@Controller('second')\n+export class B {\n+  @Get('y') y() {}\n+}\n")}
    assert _tp(d) == [("GET", "/first/x"), ("GET", "/second/y")]


def test_ts_third_party_host_is_not_a_route_fact():
    """(v) a concrete third-party host is dropped; localhost and an
    interpolated head keep their path."""
    d = {"src/a.ts": (
        "+ this.http.get('https://api.stripe.com/v1/charges');\n"
        "+ this.http.get('http://localhost:3000/api/local');\n"
        "+ this.http.get(`${env.api}/api/mine`);\n"
        "+ this.http.get(`http://${host}:${port}/api/interp`);\n"
        "+ this.http.get('https://cdn.example.com/assets/x.json');\n")}
    assert _tc(d) == [("GET", "/api/interp"), ("GET", "/api/local"), ("GET", "/api/mine")]
    assert ts._strip_scheme_host("https://api.stripe.com/v1/charges") == ""
    assert ts._path_of_absolute("https://api.example.com/v1") == "/v1"


def test_ts_axios_instance_prefix_concat_heads_and_regex_replace():
    """(2) `axios.create({ baseURL })` prefixes that instance's calls; two
    concatenated heads resolve; `.replace(/:id/, id)` is noise; the dead
    `_NEST_CONTROLLER_RE` and the never-populated `body_field_names` are gone."""
    d = {"src/a.ts": (
        "+ const api = axios.create({ baseURL: '/api/v1' });\n"
        "+ api.get('/users');\n+ axios.get('/plain');\n"
        "+ httpClient.request('POST', url2);\n+ const url2 = '/x2';\n"
        "+ this.http.get(API_BASE + ROUTES.X);\n+ export const API_BASE = environment.api;\n+ export const ROUTES = { X: '/api/x' };\n"
        "+ this.http.get(ROUTES2.Y.replace(/:id/, id));\n+ export const ROUTES2 = { Y: '/api/y/:id' };\n")}
    assert _tc(d) == [("GET", "/api/v1/users"), ("GET", "/api/x"), ("GET", "/api/y/{id}"),
                      ("GET", "/plain"), ("POST", "/x2")]
    assert not hasattr(ts, "_NEST_CONTROLLER_RE")
    assert "body_field_names" not in ts.ExtractedHttpFact.__dataclass_fields__


# ── C. Python ─────────────────────────────────────────────────────────────
def _py(files):
    return sorted({(f.method, f.url) for f in py_adapter.extract_producer_facts(files)})


def test_py_router_and_blueprint_prefixes():
    d = {"app/routers/users.py": (
        '+router = APIRouter(prefix="/api/users", tags=["u"])\n+@router.get("/{id}")\n+def get(id): ...\n'
        '+@router.post("")\n+def create(): ...\n')}
    assert _py(d) == [("GET", "/api/users/{id}"), ("POST", "/api/users")]
    d2 = {"app/bp.py": '+bp = Blueprint("bp", __name__, url_prefix="/api/items")\n+@bp.route("/<int:id>", methods=["PUT"])\n+def upd(id): ...\n'}
    assert _py(d2) == [("PUT", "/api/items/{id}")]
    d3 = {"app/main.py": '+from .routers import users\n+app.include_router(users.router, prefix="/v1")\n+@app.get("/health")\n+def h(): ...\n'}
    assert _py(d3) == [("GET", "/health")]
    assert py_adapter._router_prefixes(['r = APIRouter(prefix="/a")', 'app.include_router(r, prefix="/v1")']) == {"r": "/v1/a"}


def test_py_django_any_wildcard_producer_side_only():
    d = {"app/urls.py": ('+urlpatterns = [\n+    path("api/users/<int:id>/", views.detail),\n'
                         '+    re_path(r"^api/legacy/(?P<slug>[\\w-]+)/$", views.legacy),\n'
                         '+    path("api/", include("other.urls")),\n+]\n')}
    assert _py(d) == [("ANY", "/api/legacy/{slug}/"), ("ANY", "/api/users/{id}/")]
    assert routes_agree("POST", "/api/users/{id}", ANY_METHOD, "/api/users/{id}")
    assert not routes_agree(ANY_METHOD, "/api/users/{id}", "POST", "/api/users/{id}"), "a declared ANY is not a wildcard"
    assert not routes_agree("POST", "/api/users/{id}", "GET", "/api/users/{id}")
    verdicts = py_adapter.verify_producer(
        NS(endpoint=NS(method="POST", path="/api/users/{id}"), error_statuses=[], response_status=200), d)
    assert verdicts[0].passed


def test_py_consumer_dedupe_and_test_modules_skipped():
    d = {"svc.py": '+r = await client.post("/api/x", json=d)\n'}
    assert [(f.method, f.url) for f in py_adapter.extract_consumer_facts(d)] == [("POST", "/api/x")]
    d2 = {"tests/test_api.py": '+@app.get("/fixture")\n+def f(): ...\n', "conftest.py": '+@app.get("/fx2")\n+def g(): ...\n',
          "app/test_x.py": '+@app.get("/fx3")\n+def g(): ...\n'}
    assert py_adapter.extract_producer_facts(d2) == []


# ── D. Java ───────────────────────────────────────────────────────────────
def _j(files):
    return sorted({(f.method, f.url) for f in java.extract_producer_facts(files)})


def test_java_class_prefix_from_context_and_class_line():
    d = {"src/main/java/UsersController.java": (
        '@@ -5,4 +5,6 @@\n @RestController\n @RequestMapping("/api/users")\n public class UsersController {\n'
        '+    @GetMapping("/{id}")\n+    public User get(@PathVariable Long id) {}\n')}
    assert _j(d) == [("GET", "/api/users/{id}")]
    assert _j({"src/main/java/A.java": '+@RequestMapping("/api/a") public class A {\n+    @PostMapping\n+    public void p() {}\n+}\n'}) == [("POST", "/api/a")]


def test_java_jaxrs_path_after_verb_mapping_arrays_and_micronaut():
    assert _j({"src/main/java/R.java": '+@Path("/items")\n+public class R {\n+    @GET\n+    @Path("/{id}")\n+    public Item get() {}\n+}\n'}) == [("GET", "/items/{id}")]
    assert _j({"src/main/java/M.java": '+@RestController\n+public class M {\n+    @GetMapping({"/a", "/b"})\n+    public void x() {}\n+}\n'}) == [("GET", "/a"), ("GET", "/b")]
    assert _j({"src/main/java/P.java": '+@Controller("/pets")\n+public class P {\n+    @Get("/{id}")\n+    public Pet get() {}\n+}\n'}) == [("GET", "/pets/{id}")]
    assert _j({"src/main/java/S.java": '+@Controller("beanName")\n+public class S {\n+    @GetMapping("/z")\n+    public void z() {}\n+}\n'}) == [("GET", "/z")], \
        "Spring's @Controller(\"beanName\") is not a path"


# ── E. Go / Ruby / PHP ────────────────────────────────────────────────────
def test_go_chi_route_nesting_with_chain_and_group_vars():
    d = {"routes.go": ('+r.Route("/api", func(r chi.Router) {\n+    r.Route("/users", func(r chi.Router) {\n'
                       '+        r.Get("/{id}", h)\n+    })\n+    r.With(mw).Post("/login", l)\n+})\n+r.Get("/top", t)\n')}
    assert sorted({(f.method, f.url) for f in go.extract_producer_facts(d)}) == \
        [("GET", "/api/users/{id}"), ("GET", "/top"), ("POST", "/api/login")]
    d2 = {"routes.go": '@@ -1,2 +1,3 @@\n v1 := r.Group("/api/v1")\n+v1.GET("/users/:id", h)\n'}
    assert [(f.method, f.url) for f in go.extract_producer_facts(d2)] == [("GET", "/api/v1/users/{id}")]
    assert go.extract_producer_facts({"routes_test.go": '+r.Get("/fixture", h)\n'}) == []


def test_ruby_routes_rb_prefixes_and_resources_expansion():
    d = {"config/routes.rb": (
        '+Rails.application.routes.draw do\n+  get "health/check", to: "h#c"\n+  namespace :api do\n+    scope "/v1" do\n'
        '+      resources :offers, only: [:index, :show]\n+      get "ping", to: "p#p"\n+    end\n+  end\n+end\n')}
    assert sorted({(f.method, f.url) for f in ruby.extract_producer_facts(d)}) == \
        [("GET", "/api/v1/offers"), ("GET", "/api/v1/offers/{id}"), ("GET", "/api/v1/ping"), ("GET", "/health/check")]
    assert sorted({(f.method, f.url) for f in ruby.extract_producer_facts({"config/routes.rb": "+resources :posts\n"})}) == \
        [("DELETE", "/posts/{id}"), ("GET", "/posts"), ("GET", "/posts/new"), ("GET", "/posts/{id}"),
         ("GET", "/posts/{id}/edit"), ("PATCH", "/posts/{id}"), ("POST", "/posts"), ("PUT", "/posts/{id}")]
    nested = {"config/routes.rb": '@@ -1,3 +1,4 @@\n resources :posts do\n+  resources :comments, only: %i[create]\n end\n'}
    assert [(f.method, f.url) for f in ruby.extract_producer_facts(nested)] == [("POST", "/posts/{post_id}/comments")]
    assert [(f.method, f.url) for f in ruby.extract_producer_facts({"app.rb": '+get "no/slash" do\n+end\n'})] == [], \
        "outside routes.rb the literal must be an absolute path"


def test_php_prefix_groups_and_resource_expansion():
    d = {"routes/api.php": (
        "+Route::prefix('v1')->group(function () {\n+    Route::get('users/{id}', [U::class, 'show']);\n"
        "+    Route::apiResource('posts', PostController::class);\n+});\n+Route::resource('photos', P::class)->only(['index']);\n")}
    assert sorted({(f.method, f.url) for f in php.extract_producer_facts(d)}) == \
        [("DELETE", "/v1/posts/{post}"), ("GET", "/photos"), ("GET", "/v1/posts"), ("GET", "/v1/posts/{post}"),
         ("GET", "/v1/users/{id}"), ("PATCH", "/v1/posts/{post}"), ("POST", "/v1/posts"), ("PUT", "/v1/posts/{post}")]
    d2 = {"routes/api.php": "@@ -1,3 +1,4 @@\n Route::group(['prefix' => 'admin'], function () {\n+    Route::post('users', [A::class, 'store']);\n });\n"}
    assert [(f.method, f.url) for f in php.extract_producer_facts(d2)] == [("POST", "/admin/users")]
    d3 = {"routes/api.php": "+Route::middleware('auth')->prefix('v2')\n+    ->group(function () {\n+        Route::get('me', [M::class, 'me']);\n+    });\n"}
    assert [(f.method, f.url) for f in php.extract_producer_facts(d3)] == [("GET", "/v2/me")]


# ── F. Executor — per-file diff capture ───────────────────────────────────
def test_diff_capture_pins_header_shape():
    """(6) every `git diff --cached` the executor runs carries the `-c`
    overrides that guarantee `+++ b/<path>` headers the extractors key on."""
    assert GIT_DIFF_HEADER_CONFIG == ("-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false",
                                      "-c", "core.quotePath=false")
    assert git_diff_cached_cmd("--name-only") == ["git", *GIT_DIFF_HEADER_CONFIG, "diff", "--cached", "--name-only"]
    assert git_diff_cached_cmd("--", "a b.ts")[-3:] == ["--cached", "--", "a b.ts"]


def test_claude_runner_capture_uses_pinned_git_command():
    import claude_runner

    calls: list[list[str]] = []

    def run_fn(cmd, cwd=None, deadline_seconds=None):
        calls.append(list(cmd))
        if "--name-only" in cmd:
            return NS(stdout="src/a.ts\n")
        return NS(stdout="+++ b/src/a.ts\n@@ -0,0 +1,1 @@\n+x\n")

    out = claude_runner._capture_diff_per_file("/tmp/none", run_fn)
    assert out == {"src/a.ts": "+++ b/src/a.ts\n@@ -0,0 +1,1 @@\n+x\n"}
    assert calls == [git_diff_cached_cmd("--name-only"), git_diff_cached_cmd("--", "src/a.ts")]
    assert "git_diff_cached_cmd" in inspect.getsource(claude_runner._capture_diff_per_file)
