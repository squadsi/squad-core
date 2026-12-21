"""Audit-2 guard tests for the C# / ASP.NET contract extractor (PR 461).

Every diff below is a REAL unified diff (`diff --git` + `---`/`+++` +
`@@` hunk headers) of the shape the customer repos produce — the four
holes the merge critic left open after the extractors-remaining branch
landed, each of which turns a CORRECT todo into a false
`endpoint_registered` / `endpoint_called` FAIL (or a prefix-lost fact
that feedforward now refuses):

  C-1  a chained minimal-API registration whose RECEIVER sits on its own
       line (`var g = app.MapGroup("/api/offers");` / `offers` /
       `.MapGet("/current", …)`) → the group prefix was lost and the fact
       was `GET /current`.
  C-2  a class-level `[Route]` PREFIX-ONLY change with the action
       attributes on CONTEXT lines → zero facts, so
       `verify_producer(GET /api/v2/offers/current)` failed
       `endpoint_registered` on a todo that did exactly what the contract
       asked.
  C-3  a method-level absolute `[Route("~/legacy/offers/{id}")]` reaching
       the combine through the `method_routes` path → `~` survived and the
       param was duplicated (`GET /~/legacy/offers/{id}/{id}`).
  C-4  real-but-unsupported forms — `[AcceptVerbs(…)]`, the `Attribute`
       suffix (`[HttpGetAttribute("x")]`), `app.MapMethods(…)`,
       `GetStringAsync/GetStreamAsync/GetByteArrayAsync`, and the
       `new HttpRequestMessage { Method = …, RequestUri = new Uri(…) }`
       object-initializer.
"""

from __future__ import annotations

import pytest

from v2.contracts import csharp
from v2.contracts.schema import Contract, ContractParty, HttpEndpoint

pytestmark = pytest.mark.unit


def _p(files):
    return {(f.method, f.url) for f in csharp.extract_producer_facts(files)}


def _c(files):
    return {(f.method, f.url) for f in csharp.extract_consumer_facts(files)}


def _contract(method: str, path: str) -> Contract:
    return Contract(
        id="c1",
        endpoint=HttpEndpoint(method=method, path=path),
        producer=ContractParty(project_id="be", todo_idx=0),
        consumers=(ContractParty(project_id="fe", todo_idx=1),),
    )


def _diff(path: str, hunk: str, body: str) -> str:
    return (f"diff --git a/{path} b/{path}\n"
            f"--- a/{path}\n"
            f"+++ b/{path}\n"
            f"{hunk}\n{body}")


# ── C-1. chained minimal API, receiver on its OWN line ────────────────────

def test_c1_mapgroup_var_receiver_on_own_line_keeps_the_prefix():
    """`var offers = app.MapGroup("/api/offers");` then a bare `offers` line
    then `.MapGet("/current", …)`. Was `GET /current` — a prefix-LOST fact
    that feedforward's static-segment rule now refuses outright."""
    d = {"Program.cs": _diff(
        "Program.cs", "@@ -12,3 +12,6 @@ var app = builder.Build();",
        " var app = builder.Build();\n"
        '+var offers = app.MapGroup("/api/offers");\n'
        "+offers\n"
        '+    .MapGet("/current", () => Results.Ok());\n'
        " app.Run();\n")}
    assert _p(d) == {("GET", "/api/offers/current")}


def test_c1_two_chained_registrations_under_one_receiver():
    """Two+ `.MapGet`/`.MapPost` continuation lines under ONE receiver — each
    carries the group prefix, and neither is emitted twice."""
    d = {"Program.cs": _diff(
        "Program.cs", "@@ -20,2 +20,7 @@",
        '+var offers = app.MapGroup("/api/offers");\n'
        "+offers\n"
        '+    .MapGet("/current", () => Results.Ok())\n'
        '+    .MapPost("/", (OfferDto dto) => Results.Created())\n'
        '+    .MapDelete("/{id}", (int id) => Results.NoContent());\n')}
    assert _p(d) == {("GET", "/api/offers/current"),
                     ("POST", "/api/offers"),
                     ("DELETE", "/api/offers/{id}")}


def test_c1_app_receiver_on_own_line():
    """The same wrap with `app` itself as the receiver — an absolute path,
    emitted once."""
    d = {"Program.cs": _diff(
        "Program.cs", "@@ -8,2 +8,5 @@",
        "+app\n"
        '+    .MapGet("/api/offers/current", () => Results.Ok())\n'
        '+    .MapPut("/api/offers/{id}", (int id) => Results.Ok());\n')}
    assert _p(d) == {("GET", "/api/offers/current"), ("PUT", "/api/offers/{id}")}


def test_c1_chained_mapgroup_across_lines_still_joins():
    """`app.MapGroup("/api")` on one line, `.MapGet("/x", …)` on the next —
    the inline-chain case wrapped by dotnet-format."""
    d = {"Program.cs": _diff(
        "Program.cs", "@@ -3,2 +3,4 @@",
        '+app.MapGroup("/api")\n'
        '+    .MapGet("/offers", () => Results.Ok());\n')}
    assert _p(d) == {("GET", "/api/offers")}


def test_c1_removed_chain_line_does_not_split_the_chain():
    """`-  .MapGet("/old", …)` / `+  .MapGet("/new", …)` under a context
    receiver — the removed line is skipped, the added one keeps the prefix."""
    d = {"Program.cs": _diff(
        "Program.cs", "@@ -5,4 +5,4 @@",
        ' var offers = app.MapGroup("/api/offers");\n'
        " offers\n"
        '-    .MapGet("/old", () => Results.Ok());\n'
        '+    .MapGet("/new", () => Results.Ok());\n')}
    assert _p(d) == {("GET", "/api/offers/new")}


# ── C-2. class-level [Route] prefix-only change, actions on CONTEXT lines ──

_C2_PREFIX_CHANGE = _diff(
    "Controllers/OffersController.cs", "@@ -1,10 +1,10 @@",
    " [ApiController]\n"
    '-[Route("api/offers")]\n'
    '+[Route("api/v2/offers")]\n'
    " public class OffersController : ControllerBase\n"
    " {\n"
    '     [HttpGet("current")]\n'
    "     public IActionResult Current() => Ok();\n"
    "\n"
    '     [HttpPost("")]\n'
    "     public IActionResult Create(OfferDto dto) => Ok();\n"
    " }\n")


def test_c2_class_route_prefix_change_emits_every_action_under_it():
    """The todo did exactly what the contract asked: it moved the controller
    prefix. Every action of that class now serves the NEW prefix, so each is
    a fact even though its attribute lines are unchanged CONTEXT."""
    assert _p({"Controllers/OffersController.cs": _C2_PREFIX_CHANGE}) == {
        ("GET", "/api/v2/offers/current"), ("POST", "/api/v2/offers")}


def test_c2_verify_producer_passes_on_the_prefix_move():
    """The false FAIL this closes: non-advisory `endpoint_registered` said the
    diff had no matching registration on a correct todo."""
    v = csharp.verify_producer(
        _contract("GET", "/api/v2/offers/current"),
        {"Controllers/OffersController.cs": _C2_PREFIX_CHANGE})
    assert v[0].check == "endpoint_registered"
    assert v[0].passed is True, v[0].detail


def test_c2_untouched_action_under_untouched_class_still_emits_nothing():
    """The rule the fix must NOT break: no attribute, no declaration and no
    body of the action changed, and the class prefix line is CONTEXT →
    zero facts (a field-only edit is not a route registration)."""
    d = {"Controllers/OffersController.cs": _diff(
        "Controllers/OffersController.cs", "@@ -1,9 +1,10 @@",
        " [ApiController]\n"
        ' [Route("api/offers")]\n'
        " public class OffersController : ControllerBase\n"
        " {\n"
        "     private readonly IOfferService _svc;\n"
        "+    private readonly ILogger<OffersController> _log;\n"
        "\n"
        '     [HttpGet("current")]\n'
        "     public IActionResult Current() => Ok();\n"
        " }\n")}
    assert _p(d) == set()


def test_c2_new_class_after_the_changed_one_resets_the_added_prefix():
    """The added-prefix licence is scoped to ITS class: a second controller
    whose own `[Route]` is untouched does not inherit it, and its untouched
    action stays silent."""
    d = {"Controllers/Multi.cs": _diff(
        "Controllers/Multi.cs", "@@ -1,10 +1,10 @@",
        '-[Route("api/offers")]\n'
        '+[Route("api/v2/offers")]\n'
        " public class OffersController : ControllerBase {\n"
        '     [HttpGet("current")]\n'
        "     public IActionResult Current() => Ok();\n"
        " }\n"
        ' [Route("api/admin")]\n'
        " public class AdminController : ControllerBase {\n"
        '     [HttpGet("stats")]\n'
        "     public IActionResult Stats() => Ok();\n"
        " }\n")}
    assert _p(d) == {("GET", "/api/v2/offers/current")}


# ── C-3. absolute method-level [Route("~/…")] ─────────────────────────────

def test_c3_absolute_tilde_method_route_wins_and_never_duplicates_the_param():
    """`[Route("~/legacy/offers/{id}")]` + `[HttpGet("{id}")]`: the absolute
    route REPLACES the controller prefix (that is what `~/` means) and the
    verb template is not appended on top of it. Was
    `GET /~/legacy/offers/{id}/{id}`."""
    d = {"Controllers/OffersController.cs": _diff(
        "Controllers/OffersController.cs", "@@ -1,4 +1,8 @@",
        ' [Route("api/offers")]\n'
        " public class OffersController : ControllerBase {\n"
        '+    [Route("~/legacy/offers/{id}")]\n'
        '+    [HttpGet("{id}")]\n'
        "+    public IActionResult Get(int id) => Ok();\n"
        " }\n")}
    facts = _p(d)
    assert facts == {("GET", "/legacy/offers/{id}")}
    assert not any("~" in u for _, u in facts), facts
    assert not any(u.count("{id}") > 1 for _, u in facts), facts


def test_c3_absolute_slash_method_route_also_replaces_the_prefix():
    """The `/`-absolute sibling of the same shape."""
    d = {"Controllers/OffersController.cs": _diff(
        "Controllers/OffersController.cs", "@@ -1,4 +1,7 @@",
        ' [Route("api/offers")]\n'
        " public class OffersController : ControllerBase {\n"
        '+    [Route("/health/offers")]\n'
        '+    [HttpGet("{id}")]\n'
        "+    public IActionResult H(int id) => Ok();\n"
        " }\n")}
    assert _p(d) == {("GET", "/health/offers")}


def test_c3_bare_verb_under_absolute_route_is_unchanged():
    """The shape that already worked stays working (regression pin)."""
    d = {"Controllers/OffersController.cs": _diff(
        "Controllers/OffersController.cs", "@@ -1,4 +1,7 @@",
        ' [Route("api/offers")]\n'
        " public class OffersController : ControllerBase {\n"
        '+    [Route("~/legacy/offers")]\n'
        "+    [HttpGet]\n"
        "+    public IActionResult L() => Ok();\n"
        " }\n")}
    assert _p(d) == {("GET", "/legacy/offers")}


def test_c3_relative_method_route_above_a_templated_verb_is_still_a_prefix():
    """The legacy-seed shape (`[Route("v1/users")]` above `[HttpGet("{id}")]`,
    class line outside the hunk) must keep behaving as a CLASS prefix — only
    the ABSOLUTE form is exempted."""
    d = {"Controllers/UsersController.cs": _diff(
        "Controllers/UsersController.cs", "@@ -30,2 +30,4 @@",
        '+    [Route("v1/users")]\n'
        '+    [HttpGet("{id}")]\n'
        "+    public IActionResult Get(int id) => Ok();\n")}
    assert _p(d) == {("GET", "/v1/users/{id}")}


def test_c3_combine_route_strips_tilde_from_the_class_prefix_too():
    """The other path into the same bug: a `~/`-prefixed CLASS template must
    not leak its `~` into the combined route."""
    assert csharp._combine_route("~/legacy", "x") == "/legacy/x"
    assert csharp._combine_route("~/legacy", "") == "/legacy"
    assert csharp._combine_route("api/offers", "~/legacy/{id}") == "/legacy/{id}"


# ── C-4. unsupported-but-real forms ───────────────────────────────────────

def test_c4_accept_verbs_with_and_without_a_route_argument():
    """`[AcceptVerbs("GET", "POST")]` (template from the class prefix) and
    `[AcceptVerbs("GET", "POST", Route = "x")]` (named template)."""
    d = {"Controllers/OffersController.cs": _diff(
        "Controllers/OffersController.cs", "@@ -1,4 +1,10 @@",
        ' [Route("api/offers")]\n'
        " public class OffersController : ControllerBase {\n"
        '+    [AcceptVerbs("GET", "POST")]\n'
        "+    public IActionResult Index() => Ok();\n"
        '+    [AcceptVerbs("GET", "POST", Route = "upsert")]\n'
        "+    public IActionResult Upsert() => Ok();\n"
        " }\n")}
    assert _p(d) == {("GET", "/api/offers"), ("POST", "/api/offers"),
                     ("GET", "/api/offers/upsert"), ("POST", "/api/offers/upsert")}


def test_c4_accept_verbs_beside_a_sibling_route_attribute():
    """A bare `[AcceptVerbs(...)]` takes its template from the sibling
    `[Route("…")]`, exactly like a bare `[HttpPost]` does."""
    d = {"Controllers/OffersController.cs": _diff(
        "Controllers/OffersController.cs", "@@ -1,4 +1,7 @@",
        ' [Route("api/offers")]\n'
        " public class OffersController : ControllerBase {\n"
        '+    [AcceptVerbs("PUT", "PATCH")]\n'
        '+    [Route("bulk")]\n'
        "+    public IActionResult Bulk() => Ok();\n"
        " }\n")}
    assert _p(d) == {("PUT", "/api/offers/bulk"), ("PATCH", "/api/offers/bulk")}


def test_c4_attribute_suffix_forms():
    """`[HttpGetAttribute("a")]` / `[RouteAttribute("b")]` — the CLR name of
    the same attributes; C# lets you spell either."""
    d = {"Controllers/OffersController.cs": _diff(
        "Controllers/OffersController.cs", "@@ -1,4 +1,9 @@",
        ' [RouteAttribute("api/offers")]\n'
        " public class OffersController : ControllerBase {\n"
        '+    [HttpGetAttribute("a")]\n'
        "+    public IActionResult A() => Ok();\n"
        "+    [HttpPostAttribute]\n"
        '+    [RouteAttribute("b")]\n'
        "+    public IActionResult B() => Ok();\n"
        " }\n")}
    assert _p(d) == {("GET", "/api/offers/a"), ("POST", "/api/offers/b")}


def test_c4_map_methods_array_and_list_forms():
    """`app.MapMethods("/x", new[] { "GET", "POST" }, handler)` and the
    `new List<string> { … }` spelling."""
    d = {"Program.cs": _diff(
        "Program.cs", "@@ -1,2 +1,5 @@",
        '+app.MapMethods("/api/offers/{id}", new[] { "PATCH" }, (int id) => Results.Ok());\n'
        '+app.MapMethods("/api/offers", new List<string> { "GET", "POST" }, () => Results.Ok());\n'
        '+app.MapMethods("/api/opaque", verbs, () => Results.Ok());\n')}
    assert _p(d) == {("PATCH", "/api/offers/{id}"),
                     ("GET", "/api/offers"), ("POST", "/api/offers")}


def test_c4_map_methods_under_a_map_group_receiver():
    """MapMethods joins the group prefix like every other Map verb."""
    d = {"Program.cs": _diff(
        "Program.cs", "@@ -1,2 +1,4 @@",
        '+var offers = app.MapGroup("/api/offers");\n'
        '+offers.MapMethods("/{id}", new[] { "GET", "DELETE" }, H);\n')}
    assert _p(d) == {("GET", "/api/offers/{id}"), ("DELETE", "/api/offers/{id}")}


def test_c4_consumer_get_string_stream_bytearray_async():
    """`GetStringAsync` / `GetStreamAsync` / `GetByteArrayAsync` are real
    HttpClient calls; the no-slash rule of `GetAsync` applies (a cache key is
    not a route)."""
    d = {"Services/OfferClient.cs": _diff(
        "Services/OfferClient.cs", "@@ -1,2 +1,6 @@",
        '+var s = await _http.GetStringAsync("/api/offers/current");\n'
        '+var t = await _http.GetStreamAsync("/api/offers/export");\n'
        '+var b = await _http.GetByteArrayAsync("/api/offers/pdf");\n'
        '+var k = await _cache.GetStringAsync("offers:current");\n')}
    assert _c(d) == {("GET", "/api/offers/current"), ("GET", "/api/offers/export"),
                     ("GET", "/api/offers/pdf")}


def test_c4_consumer_verify_passes_on_get_string_async():
    """The false `endpoint_called` FAIL this closes."""
    d = {"Services/OfferClient.cs": _diff(
        "Services/OfferClient.cs", "@@ -1,2 +1,3 @@",
        '+var s = await _http.GetStringAsync("/api/offers/current");\n')}
    v = csharp.verify_consumer(_contract("GET", "/api/offers/current"), d)
    assert v[0].check == "endpoint_called"
    assert v[0].passed is True, v[0].detail


def test_c4_consumer_http_request_message_object_initializer():
    """`new HttpRequestMessage { Method = …, RequestUri = new Uri("…",
    UriKind.Relative) }` and the `new Uri(baseUri, "…")` two-argument form —
    only the constructor spelling was covered."""
    d = {"Services/OfferClient.cs": _diff(
        "Services/OfferClient.cs", "@@ -1,2 +1,5 @@",
        "+var m = new HttpRequestMessage { Method = HttpMethod.Post, "
        'RequestUri = new Uri("/api/offers", UriKind.Relative) };\n'
        "+var m2 = new HttpRequestMessage { Method = HttpMethod.Put, "
        'RequestUri = new Uri(baseUri, "/api/offers/1") };\n')}
    assert _c(d) == {("POST", "/api/offers"), ("PUT", "/api/offers/1")}


def test_c4_consumer_http_request_message_multiline_initializer():
    """The formatted spelling every dotnet-format repo produces, with the
    `"/api/offers/" + id` concatenation folded to a param."""
    d = {"Services/OfferClient.cs": _diff(
        "Services/OfferClient.cs", "@@ -10,2 +10,9 @@",
        "+var req = new HttpRequestMessage\n"
        "+{\n"
        "+    Method = HttpMethod.Delete,\n"
        '+    RequestUri = new Uri("/api/offers/" + id, UriKind.Relative),\n'
        "+};\n"
        "+var res = await _http.SendAsync(req);\n")}
    assert _c(d) == {("DELETE", "/api/offers/{p}")}


def test_c4_consumer_initializer_without_a_method_defaults_to_get():
    """`HttpRequestMessage`'s own default verb is GET — same fallback the
    `SendAsync` path already uses."""
    d = {"Services/OfferClient.cs": _diff(
        "Services/OfferClient.cs", "@@ -1,2 +1,5 @@",
        "+var req = new HttpRequestMessage\n"
        "+{\n"
        '+    RequestUri = new Uri("/api/offers/current", UriKind.Relative),\n'
        "+};\n")}
    assert _c(d) == {("GET", "/api/offers/current")}


def test_c4_constructor_form_still_emits_exactly_once():
    """Regression: the ctor spelling must not double-emit now that the
    initializer spelling is also read."""
    d = {"Services/OfferClient.cs": _diff(
        "Services/OfferClient.cs", "@@ -1,2 +1,3 @@",
        '+var r = await _http.SendAsync(new HttpRequestMessage(HttpMethod.Put, "/api/x"));\n')}
    facts = csharp.extract_consumer_facts(d)
    assert [(f.method, f.url) for f in facts] == [("PUT", "/api/x")]


def test_c2_licence_does_not_leak_into_a_later_hunk():
    """The added-prefix licence covers the actions that share the hunk with the
    changed `[Route]` line. A LATER hunk — whose enclosing class git may not
    name in the `@@` function context — starts clean, so an untouched action
    there still emits nothing."""
    d = {"Controllers/OffersController.cs": (
        "diff --git a/Controllers/OffersController.cs b/Controllers/OffersController.cs\n"
        "--- a/Controllers/OffersController.cs\n"
        "+++ b/Controllers/OffersController.cs\n"
        "@@ -1,6 +1,6 @@\n"
        " [ApiController]\n"
        '-[Route("api/offers")]\n'
        '+[Route("api/v2/offers")]\n'
        " public class OffersController : ControllerBase\n"
        " {\n"
        '     [HttpGet("current")]\n'
        "     public IActionResult Current() => Ok();\n"
        "@@ -80,4 +80,5 @@\n"
        '     [HttpGet("archive")]\n'
        "     public IActionResult Archive() => Ok();\n"
        "     private int _n;\n")}
    assert _p(d) == {("GET", "/api/v2/offers/current")}


def test_c3_absolute_route_under_two_class_routes_emits_one_fact():
    """An absolute `[Route("~/…")]` ignores every class prefix — it must not be
    emitted once per class-level `[Route]`."""
    d = {"Controllers/ItemsController.cs": _diff(
        "Controllers/ItemsController.cs", "@@ -1,5 +1,8 @@",
        ' [Route("api/items")]\n'
        ' [Route("api/v2/items")]\n'
        " public class ItemsController : ControllerBase {\n"
        '+    [Route("~/legacy/items/{id}")]\n'
        '+    [HttpGet("{id}")]\n'
        "+    public IActionResult Get(int id) => Ok();\n"
        " }\n")}
    facts = csharp.extract_producer_facts(d)
    assert [(f.method, f.url) for f in facts] == [("GET", "/legacy/items/{id}")]
