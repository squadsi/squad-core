"""audit2 / VERBS — the merge critic's S-2: a producer that serves the WRONG
HTTP method passes every per-todo gate.

Critic section 4, S-2 (2026-09-06, PR 461): contract `DELETE /api/items/{id}`;
the Django producer commits only

    path('api/items/<int:id>/', views.item_detail)

and the view handles GET. The urlconf row names no method, so the extracted
fact carried `ANY` — a wildcard on the extracted side of `resolve.routes_agree`
— and route_lock, `verify_producer` and `producer_completeness` ALL passed it.
The verb was never looked at by anything. Same class for Go net/http, where
`http.HandleFunc("/api/items/", h)` additionally lost its SUBTREE semantics:
the trailing slash serves every path underneath, but the fact was `/api/items`
only, so a CORRECT subtree handler tripped route_lock as drift.

What these guards pin:
  1. the verb is NARROWED when the view / handler is resolvable from the SAME
     diff (decorators, `request.method` checks, class-based handlers, DRF
     viewsets and routers, Go `switch r.Method` / `r.Method ==` / `!=`);
  2. when it is NOT resolvable the fact keeps `ANY` but is tagged
     `verb_unverified`, the verdict SAYS the method was not checked, and
     producer_completeness logs a structured advisory — the gate still PASSES
     (without the workspace the view cannot be read, and a RED here would fail
     correct producers);
  3. a Go trailing-slash pattern emits the child route alongside the root;
  4. Django's trailing slash agrees with the contract path through
     `resolve._cmp_key` (the fold that makes 1-3 safe).
"""
from __future__ import annotations

import inspect

from v2.contracts import go as go_adapter
from v2.contracts import producer_completeness, resolve, route_lock
from v2.contracts import python as py_adapter
from v2.contracts.schema import Contract, ContractParty, HttpEndpoint

_DELETE_ITEM = ("DELETE", "/api/items/{id}")


def _c(method: str, path: str) -> Contract:
    return Contract(
        id="c", endpoint=HttpEndpoint(method=method, path=path),
        producer=ContractParty(project_id="p1", todo_idx=0),
        consumers=(ContractParty(project_id="p2", todo_idx=1),),
    )


def _diff(file_path: str, body: str) -> str:
    return (f"+++ b/{file_path}\n@@ -0,0 +1,1 @@\n"
            + "\n".join(f"+{ln}" for ln in body.split("\n")))


def _files(**kw: str) -> dict:
    """`_files(**{"app/urls.py": "..."})` is not valid python, so pairs come in
    as `path=body` with `__` standing for `/` and `_dot_` for `.`."""
    return {k.replace("__", "/").replace("_dot_", "."): _diff(
        k.replace("__", "/").replace("_dot_", "."), v) for k, v in kw.items()}


def _py(files: dict) -> set:
    return {(f.method, f.url) for f in py_adapter.extract_producer_facts(files)}


def _py_flags(files: dict) -> set:
    return {(f.method, f.url, f.verb_unverified)
            for f in py_adapter.extract_producer_facts(files)}


def _go(files: dict) -> set:
    return {(f.method, f.url) for f in go_adapter.extract_producer_facts(files)}


def _go_flags(files: dict) -> set:
    return {(f.method, f.url, f.verb_unverified)
            for f in go_adapter.extract_producer_facts(files)}


_URLS = _files(app__urls_dot_py=(
    "urlpatterns = [\n"
    "    path('api/items/<int:id>/', views.item_detail),\n"
    "]"))


def _views(body: str) -> dict:
    return _files(app__views_dot_py=body)


# ── 1. THE INCIDENT: Django producer serving the wrong verb ───────────────

def test_s2_django_wrong_verb_is_now_caught_when_the_view_is_in_the_diff():
    """The exact S-2 shape: contract DELETE, the view handles GET only. Every
    per-todo gate used to pass it; now the fact carries GET and every gate
    says drift."""
    files = {**_URLS, **_views(
        "def item_detail(request, id):\n"
        "    if request.method == 'GET':\n"
        "        return JsonResponse(serialize(id))\n"
        "    return HttpResponseNotAllowed(['GET'])")}
    facts = py_adapter.extract_producer_facts(files)
    assert {(f.method, f.url) for f in facts} == {("GET", "/api/items/{id}/")}
    v = route_lock.check_party("producer", _DELETE_ITEM, facts)
    assert v and v["emitted"] == ["GET /api/items/{id}/"]
    assert producer_completeness._built(_DELETE_ITEM, facts) is False
    verdict = py_adapter.verify_producer(_c(*_DELETE_ITEM), files)[0]
    assert verdict.check == "endpoint_registered" and verdict.passed is False


def test_s2_django_right_verb_still_passes_every_gate():
    """A lone `if request.method == 'X'` is PARTIAL evidence — the same view may
    handle other verbs below the hunk — so it keeps the ANY wildcard and is
    reported as un-checked (2026-09-06 skeptic: narrowing on partial evidence
    turned a correct DELETE producer into a route_lock violation plus a
    CONTRACT_PRODUCER_MISSING redo). Every gate still passes."""
    files = {**_URLS, **_views(
        "def item_detail(request, id):\n"
        "    if request.method == 'DELETE':\n"
        "        Item.objects.filter(pk=id).delete()\n"
        "        return HttpResponse(status=204)")}
    facts = py_adapter.extract_producer_facts(files)
    assert {(f.method, f.url) for f in facts} == {("ANY", "/api/items/{id}/")}
    assert route_lock.check_party("producer", _DELETE_ITEM, facts) is None
    assert producer_completeness._built(_DELETE_ITEM, facts) is True
    assert py_adapter.verify_producer(_c(*_DELETE_ITEM), files)[0].passed is True
    # …and the un-checked verb is surfaced, never silently green
    assert producer_completeness.verb_unverified_matches(_DELETE_ITEM, facts) != []
    # CLOSED evidence still narrows: the view states its own allowed set
    closed = {**_URLS, **_views(
        "def item_detail(request, id):\n"
        "    if request.method == 'DELETE':\n"
        "        return HttpResponse(status=204)\n"
        "    return HttpResponseNotAllowed(['DELETE'])")}
    assert {(f.method, f.url) for f in py_adapter.extract_producer_facts(closed)} == {
        ("DELETE", "/api/items/{id}/")}


# ── 2. every narrowing source the critic named ────────────────────────────

def test_django_decorator_narrowing():
    assert _py({**_URLS, **_views(
        '@require_http_methods(["DELETE", "PUT"])\n'
        "def item_detail(request, id): ...")}) == {
        ("DELETE", "/api/items/{id}/"), ("PUT", "/api/items/{id}/")}
    assert _py({**_URLS, **_views(
        "@require_GET\ndef item_detail(request, id): ...")}) == {("GET", "/api/items/{id}/")}
    assert _py({**_URLS, **_views(
        "@csrf_exempt\n@require_POST\ndef item_detail(request, id): ...")}) == {
        ("POST", "/api/items/{id}/")}
    assert _py({**_URLS, **_views(
        "@require_safe\ndef item_detail(request, id): ...")}) == {
        ("GET", "/api/items/{id}/"), ("HEAD", "/api/items/{id}/")}
    # DRF function view
    assert _py({**_URLS, **_views(
        "@api_view(['DELETE'])\n@permission_classes([IsAdminUser])\n"
        "def item_detail(request, id): ...")}) == {("DELETE", "/api/items/{id}/")}


def test_django_request_method_membership_check_narrows():
    assert _py({**_URLS, **_views(
        "def item_detail(request, id):\n"
        "    if request.method in ('GET', 'DELETE'):\n"
        "        return handle(request)")}) == {
        ("GET", "/api/items/{id}/"), ("DELETE", "/api/items/{id}/")}
    assert _py({**_URLS, **_views(
        'def item_detail(request, id):\n'
        '    if request.method in ["PATCH"]:\n'
        "        return handle(request)")}) == {("PATCH", "/api/items/{id}/")}


def test_django_class_based_view_handlers_narrow():
    urls = _files(app__urls_dot_py=(
        "urlpatterns = [\n"
        "    path('api/items/<int:id>/', ItemView.as_view()),\n"
        "]"))
    files = {**urls, **_views(
        "class ItemView(APIView):\n"
        "    permission_classes = [IsAuthenticated]\n"
        "    def get(self, request, id):\n"
        "        return Response(serialize(id))\n"
        "    def delete(self, request, id):\n"
        "        return Response(status=204)")}
    assert _py(files) == {("GET", "/api/items/{id}/"), ("DELETE", "/api/items/{id}/")}
    # a class whose NAME the urlconf does not reference is not this route's
    # view → the fact stays the `ANY` wildcard, tagged unverified
    assert _py_flags({**urls, **_views(
        "class ItemViewSet(viewsets.ViewSet):\n"
        "    @action(detail=True, methods=['post'])\n"
        "    def publish(self, request, pk=None): ...")}) == {
        ("ANY", "/api/items/{id}/", True)}
    # a DRF @action(methods=[...]) on the referenced class contributes its verbs
    assert _py({**_files(app__urls_dot_py=(
        "urlpatterns = [\n"
        "    path('api/items/<int:id>/', ItemViewSet.as_view({'post': 'publish'})),\n]")),
        **_views(
        "class ItemViewSet(viewsets.ViewSet):\n"
        "    @action(detail=True, methods=['post'])\n"
        "    def publish(self, request, pk=None): ...")} ) == {("POST", "/api/items/{id}/")}


def test_django_router_register_emits_the_standard_routes():
    urls = _files(app__urls_dot_py=(
        "router = DefaultRouter()\n"
        "router.register(r'items', ItemViewSet)\n"
        "urlpatterns = [\n"
        "    path('api/', include(router.urls)),\n"
        "]"))
    # ModelViewSet ⇒ the full six, mounted under the include prefix
    assert _py({**urls, **_views(
        "class ItemViewSet(viewsets.ModelViewSet):\n"
        "    queryset = Item.objects.all()")}) == {
        ("GET", "/api/items/"), ("POST", "/api/items/"),
        ("GET", "/api/items/{id}/"), ("PUT", "/api/items/{id}/"),
        ("PATCH", "/api/items/{id}/"), ("DELETE", "/api/items/{id}/")}
    # a plain viewset is narrowed to the actions it actually defines
    assert _py({**urls, **_views(
        "class ItemViewSet(viewsets.GenericViewSet):\n"
        "    def list(self, request):\n"
        "        return Response([])\n"
        "    def destroy(self, request, pk=None):\n"
        "        return Response(status=204)")}) == {
        ("GET", "/api/items/"), ("DELETE", "/api/items/{id}/")}
    # ReadOnlyModelViewSet ⇒ list + retrieve only
    assert _py({**urls, **_views(
        "class ItemViewSet(viewsets.ReadOnlyModelViewSet):\n"
        "    queryset = Item.objects.all()")}) == {
        ("GET", "/api/items/"), ("GET", "/api/items/{id}/")}
    # viewset outside the diff ⇒ both routes, ANY, tagged unverified
    assert _py_flags(urls) == {("ANY", "/api/items/", True), ("ANY", "/api/items/{id}/", True)}
    # a router-registered producer now BUILDS the contract (it used to emit
    # nothing at all, so producer_completeness read "built nothing")
    facts = py_adapter.extract_producer_facts({**urls, **_views(
        "class ItemViewSet(viewsets.ModelViewSet):\n    queryset = Item.objects.all()")})
    assert producer_completeness._built(_DELETE_ITEM, facts) is True
    assert route_lock.check_party("producer", _DELETE_ITEM, facts) is None


# ── 3. no view in the diff → ANY is KEPT, and said out loud ───────────────

def test_django_view_absent_keeps_any_and_flags_the_unchecked_verb():
    facts = py_adapter.extract_producer_facts(_URLS)
    assert {(f.method, f.url, f.verb_unverified) for f in facts} == {
        ("ANY", "/api/items/{id}/", True)}
    # the gates still PASS — no workspace, no way to read the view …
    assert route_lock.check_party("producer", _DELETE_ITEM, facts) is None
    assert producer_completeness._built(_DELETE_ITEM, facts) is True
    verdict = py_adapter.verify_producer(_c(*_DELETE_ITEM), _URLS)[0]
    assert verdict.passed is True
    # … but the verdict says the method was never checked
    assert "VERB NOT CHECKED" in verdict.detail
    assert producer_completeness.verb_unverified_matches(_DELETE_ITEM, facts) == [
        "ANY /api/items/{id}/"]


def test_django_bare_function_view_is_any_but_VERIFIED():
    """A bare Django function view really IS dispatched every method, so `ANY`
    is the checked answer there — not an unknown. No false advisory."""
    files = {**_URLS, **_views(
        "def item_detail(request, id):\n"
        "    return JsonResponse(serialize(id))")}
    facts = py_adapter.extract_producer_facts(files)
    assert {(f.method, f.url, f.verb_unverified) for f in facts} == {
        ("ANY", "/api/items/{id}/", False)}
    assert producer_completeness.verb_unverified_matches(_DELETE_ITEM, facts) == []
    assert "VERB NOT CHECKED" not in py_adapter.verify_producer(_c(*_DELETE_ITEM), files)[0].detail


def test_django_class_view_without_handlers_in_the_diff_stays_unverified():
    """A CBV 405s every verb it has no handler for, so "no `def get/post` in
    the hunk" means the handlers are OUTSIDE it — unknown, not all-verbs."""
    files = {**_files(app__urls_dot_py=(
        "urlpatterns = [\n    path('api/items/<int:id>/', ItemView.as_view()),\n]")),
        **_views("class ItemView(APIView):\n    permission_classes = []")}
    assert _py_flags(files) == {("ANY", "/api/items/{id}/", True)}


def test_django_include_row_is_still_not_an_endpoint():
    d = _files(app__urls_dot_py=(
        "urlpatterns = [\n    path('api/', include('other.urls')),\n]"))
    assert py_adapter.extract_producer_facts(d) == []


# ── 4. Django trailing slash agrees through resolve._cmp_key ──────────────

def test_django_trailing_slash_agrees_with_the_contract_path():
    """Everything above rests on this fold: the urlconf's `/api/items/{id}/`
    and the contract's `/api/items/{id}` are ONE route."""
    assert resolve._cmp_key("/api/items/{id}/") == resolve._cmp_key("/api/items/{id}")
    assert resolve._cmp_key("/api/items/{id}/") == "/api/items/{p}"
    assert resolve.paths_agree("/api/items/{id}/", "/api/items/{id}")
    assert resolve.routes_agree("DELETE", "/api/items/{id}", "DELETE", "/api/items/{id}/")
    assert resolve.routes_agree("DELETE", "/api/items/{id}", "ANY", "/api/items/{id}/")
    # …and a genuinely different verb still disagrees
    assert not resolve.routes_agree("DELETE", "/api/items/{id}", "GET", "/api/items/{id}/")


# ── 5. Go net/http: subtree handlers ──────────────────────────────────────

_GO_SUBTREE = _files(main_dot_go=(
    "func main() {\n"
    '\thttp.HandleFunc("/api/items/", h)\n'
    "}"))


def test_s2_go_trailing_slash_is_a_subtree_and_emits_the_child_route():
    """`http.HandleFunc("/api/items/", h)` serves every path under
    `/api/items/`. The extractor stripped the slash and emitted only
    `ANY /api/items`, so a CORRECT subtree handler tripped route_lock."""
    facts = go_adapter.extract_producer_facts(_GO_SUBTREE)
    assert {(f.method, f.url) for f in facts} == {
        ("ANY", "/api/items"), ("ANY", "/api/items/{p}")}
    assert route_lock.check_party("producer", _DELETE_ITEM, facts) is None
    assert producer_completeness._built(_DELETE_ITEM, facts) is True


def test_go_exact_pattern_without_a_trailing_slash_is_not_a_subtree():
    """net/http only treats a TRAILING-slash pattern as a subtree; the exact
    pattern `/api/items` does not serve `/api/items/42`, so no child fact and
    the `DELETE /api/items/{id}` contract is still un-built."""
    facts = go_adapter.extract_producer_facts(_files(main_dot_go=(
        "func main() {\n"
        '\thttp.HandleFunc("/api/items", h)\n'
        "}")))
    assert {(f.method, f.url) for f in facts} == {("ANY", "/api/items")}
    assert route_lock.check_party("producer", _DELETE_ITEM, facts) is not None


def test_go_root_pattern_emits_no_param_only_child():
    assert _go(_files(main_dot_go='func main() {\n\thttp.HandleFunc("/", h)\n}')) == {
        ("ANY", "/")}


# ── 6. Go verb narrowing from a handler in the same diff ──────────────────

def _handlers(body: str) -> dict:
    return _files(handlers_dot_go=body)


def test_go_switch_r_method_narrows_the_subtree_verb():
    files = {**_GO_SUBTREE, **_handlers(
        "func h(w http.ResponseWriter, r *http.Request) {\n"
        "\tswitch r.Method {\n"
        "\tcase http.MethodDelete:\n"
        "\t\tdeleteItem(w, r)\n"
        "\tdefault:\n"
        '\t\thttp.Error(w, "method not allowed", 405)\n'
        "\t}\n"
        "}")}
    assert _go(files) == {("DELETE", "/api/items"), ("DELETE", "/api/items/{p}")}
    assert route_lock.check_party("producer", _DELETE_ITEM,
                                  go_adapter.extract_producer_facts(files)) is None


def test_go_negated_method_guard_narrows():
    files = {**_GO_SUBTREE, **_handlers(
        "func h(w http.ResponseWriter, r *http.Request) {\n"
        "\tif r.Method != http.MethodDelete {\n"
        '\t\thttp.Error(w, "nope", http.StatusMethodNotAllowed)\n'
        "\t\treturn\n"
        "\t}\n"
        "}")}
    assert _go(files) == {("DELETE", "/api/items"), ("DELETE", "/api/items/{p}")}


def test_go_wrong_verb_handler_is_caught():
    """The S-2 negative for Go: the handler serves GET, the contract says
    DELETE → route_lock drift, verify_producer FAIL."""
    files = {**_GO_SUBTREE, **_handlers(
        "func h(w http.ResponseWriter, r *http.Request) {\n"
        '\tif r.Method == "GET" {\n'
        "\t\tlistItems(w, r)\n"
        "\t}\n"
        "}")}
    facts = go_adapter.extract_producer_facts(files)
    assert {(f.method, f.url) for f in facts} == {
        ("GET", "/api/items"), ("GET", "/api/items/{p}")}
    v = route_lock.check_party("producer", _DELETE_ITEM, facts)
    assert v and v["emitted"] == ["GET /api/items", "GET /api/items/{p}"]
    assert go_adapter.verify_producer(_c(*_DELETE_ITEM), files)[0].passed is False


def test_go_method_receiver_handler_resolves_and_multi_case_widens():
    files = {**_files(main_dot_go=(
        "func main() {\n"
        '\tmux.HandleFunc("/api/items/", s.handleItems)\n'
        "}")), **_files(server_dot_go=(
        "func (s *Server) handleItems(w http.ResponseWriter, r *http.Request) {\n"
        "\tswitch r.Method {\n"
        "\tcase http.MethodGet, http.MethodDelete:\n"
        "\t\treturn\n"
        "\t}\n"
        "}"))}
    assert _go(files) == {("GET", "/api/items"), ("GET", "/api/items/{p}"),
                          ("DELETE", "/api/items"), ("DELETE", "/api/items/{p}")}


def test_go_handler_absent_keeps_any_and_flags_the_unchecked_verb():
    facts = go_adapter.extract_producer_facts(_GO_SUBTREE)
    assert all(f.verb_unverified for f in facts)
    verdict = go_adapter.verify_producer(_c(*_DELETE_ITEM), _GO_SUBTREE)[0]
    assert verdict.passed is True and "VERB NOT CHECKED" in verdict.detail
    # only the CHILD route agrees with `/api/items/{id}` — the subtree root
    # `/api/items` is a different path and is not reported as its builder
    assert producer_completeness.verb_unverified_matches(_DELETE_ITEM, facts) == [
        "ANY /api/items/{p}"]


def test_go_handler_with_no_method_guard_is_any_but_VERIFIED():
    files = {**_GO_SUBTREE, **_handlers(
        "func h(w http.ResponseWriter, r *http.Request) {\n"
        "\twriteJSON(w, load(r))\n"
        "}")}
    assert _go_flags(files) == {("ANY", "/api/items", False), ("ANY", "/api/items/{p}", False)}
    assert "VERB NOT CHECKED" not in go_adapter.verify_producer(_c(*_DELETE_ITEM), files)[0].detail


def test_go122_method_qualified_pattern_still_names_the_verb():
    assert _go_flags(_files(main_dot_go=(
        "func main() {\n"
        '\tmux.HandleFunc("DELETE /api/items/{id}", h)\n'
        "}"))) == {("DELETE", "/api/items/{id}", False)}


def test_go_framework_routes_are_untouched_by_the_subtree_rule():
    assert _go_flags(_files(main_dot_go='r.POST("/v1/users/:id", updateUser)')) == {
        ("POST", "/v1/users/{id}", False)}
    assert _go_flags(_files(main_dot_go=(
        'r.HandleFunc("/v1/items/", listItems).Methods("GET")'))) == {
        ("GET", "/v1/items", False)}


# ── 7. the advisory is actually wired, and the field defaults false ───────

def test_producer_completeness_logs_the_verb_unverified_advisory(monkeypatch):
    contract = {"id": "items_delete", "type": "http_api", "status": "locked",
                "endpoint": {"method": "DELETE", "path": "/api/items/{id}"},
                "producer": {"project_id": "pb", "todo_idx": 0},
                "consumers": [{"project_id": "pf", "todo_idx": 1}]}
    session = {"data": {"contracts": [contract]}}
    todo_result = {"milestones": [{"project_id": "pb", "todo_id": "",
                                   "diff_per_file": _URLS}]}
    seen: list = []

    class _Cap:
        def warning(self, event, **kw):
            seen.append((event, kw))

        def info(self, *a, **kw):
            pass

        def debug(self, *a, **kw):
            pass

    monkeypatch.setattr(producer_completeness, "_log", _Cap())
    missing = producer_completeness.find_missing_producer_endpoints(
        session=session, todo={"data": {"order_idx": 0}}, todo_result=todo_result,
        projects={"pb": {"id": "pb", "settings": {}}}, spec={}, todo_idx=0)
    assert missing == []                      # still a PASS — never a new RED
    assert [e for e, _ in seen] == ["producer_completeness_verb_unverified"]
    assert seen[0][1]["contract_id"] == "items_delete"
    assert seen[0][1]["matched"] == ["ANY /api/items/{id}/"]


def test_verb_unverified_defaults_false_for_every_other_extractor():
    from v2.contracts import csharp, typescript
    ts = typescript.extract_consumer_facts(
        {"src/a.ts": "+this.http.post('/api/items', dto);"})
    cs = csharp.extract_producer_facts(_files(Api__C_dot_cs=(
        '[Route("api/items")]\n'
        "public class ItemsController : ControllerBase {\n"
        '  [HttpDelete("{id:int}")] public IActionResult D(int id) => Ok(); }')))
    assert ts and cs
    assert not any(f.verb_unverified for f in ts + cs)
    # FastAPI / Flask / gin routes name their own verb — never unverified
    assert not any(f.verb_unverified for f in py_adapter.extract_producer_facts(
        _files(api__x_dot_py='@app.get("/v1/items")\ndef ls(): ...')))


def test_the_narrowing_is_wired_into_the_extractors_not_only_the_helpers():
    """A helper nobody calls is how S-2 survived the last audit (the Django
    regex existed but no walk used it)."""
    assert "_django_route_verbs" in inspect.getsource(py_adapter.extract_producer_facts)
    assert "_django_view_index" in inspect.getsource(py_adapter.extract_producer_facts)
    assert "_DRF_REGISTER_RE" in inspect.getsource(py_adapter.extract_producer_facts)
    assert "handler_verbs" in inspect.getsource(go_adapter.extract_producer_facts)
    # the advisory now lives in the per-project-scope judge that
    # `find_missing_producer_endpoints` delegates to (2026-09-06 hunt: the gate
    # judged one MERGED diff, so a sibling project's route satisfied this
    # project's contract)
    assert "_judge_scope(" in inspect.getsource(
        producer_completeness.find_missing_producer_endpoints)
    assert "verb_unverified_matches" in inspect.getsource(
        producer_completeness._judge_scope)
