"""2026-09-13: the #1 reason cross-project contracts NEVER verified green (0
'both sides conform' in 3 days of prod; 100% of drift was `unverifiable`/
`no_facts`, ZERO `wrong_endpoint`) — the verifier extracts routes from the DIFF
HUNK only, so a C# endpoint whose class-level `[Route("...")]` prefix sits
OUTSIDE the changed hunk extracts as param-only / no-facts → a FALSE
`unverifiable` drift → a needless repair/"revising" loop.

Fix: when the diff yields nothing judgeable, re-extract from the FULL current
file (passed as `party_full_files`) so the class prefix resolves. These tests
pin: (1) a param-only producer is rescued by the full file, (2) a no-facts
producer/consumer is rescued, (3) a REAL wrong_endpoint is NEVER masked (the
fallback only fires when the diff had no judgeable facts)."""
import importlib

cr = importlib.import_module("v2.contracts.contract_registry")


class _Fact:
    def __init__(self, method, url):
        self.method, self.url = method, url


def _contract(method="GET", path="/b2b/sublibrary/{companyId}"):
    return {"id": "c1", "type": "http_api", "status": "locked", "transport": "http",
            "endpoint": {"method": method, "path": path},
            "producer": {"project_id": "api", "todo_idx": 0},
            "consumers": [{"project_id": "panel", "todo_idx": 1}]}


def _patch_common(mp):
    mp.setattr(cr, "is_cross_project_http", lambda c: True)
    mp.setattr(cr, "find_producers_for_endpoint", lambda *a, **k: [])
    # consumer conforms (matching call) so only the producer side is under test
    mp.setattr(cr, "_cons_facts_from_diff",
               lambda d, p=None: [_Fact("GET", "/b2b/sublibrary/{companyId}")])


def _has_producer_drift(res):
    return [d for d in res["drift"] if d["side"] == "producer"]


def test_param_only_producer_is_rescued_by_full_file(monkeypatch):
    _patch_common(monkeypatch)

    def _pfacts(diff_dict, project=None):
        vals = " ".join(str(v) for v in (diff_dict or {}).values())
        if "FULL_FILE" in vals:                       # whole-file blob: prefix resolves
            return [_Fact("GET", "/b2b/sublibrary/{companyId}")]
        return [_Fact("GET", "/{p}")]                 # diff hunk: class [Route] lost
    monkeypatch.setattr(cr, "_producer_facts_from_diff", _pfacts)

    diffs = {0: {"B2BLibraryController.cs": "+ [HttpGet(\"{companyId}\")]"}}
    projects = {0: {"id": "api", "settings": {}}}

    # WITHOUT the full file → false `unverifiable` drift (today's prod bug)
    res_no = cr.verify_endpoints_against_treaty(
        tenant_id="t", contracts=[_contract()], todo_diffs=diffs, todo_projects=projects)
    prod = _has_producer_drift(res_no)
    assert prod and prod[0]["unverifiable"] is True

    # WITH the full file → the class prefix resolves → NO producer drift
    res_yes = cr.verify_endpoints_against_treaty(
        tenant_id="t", contracts=[_contract()], todo_diffs=diffs, todo_projects=projects,
        party_full_files={0: {"B2BLibraryController.cs": "FULL_FILE"}})
    assert _has_producer_drift(res_yes) == []


def test_no_facts_producer_is_rescued_by_full_file(monkeypatch):
    _patch_common(monkeypatch)

    def _pfacts(diff_dict, project=None):
        vals = " ".join(str(v) for v in (diff_dict or {}).values())
        if "FULL_FILE" in vals:
            return [_Fact("GET", "/b2b/sublibrary/{companyId}")]
        return []                                     # diff hunk: nothing extractable
    monkeypatch.setattr(cr, "_producer_facts_from_diff", _pfacts)

    diffs = {0: {"B2BLibraryController.cs": "+ [HttpGet]"}}
    projects = {0: {"id": "api", "settings": {}}}

    res_no = cr.verify_endpoints_against_treaty(
        tenant_id="t", contracts=[_contract()], todo_diffs=diffs, todo_projects=projects)
    prod = _has_producer_drift(res_no)
    assert prod and prod[0].get("no_facts") is True

    res_yes = cr.verify_endpoints_against_treaty(
        tenant_id="t", contracts=[_contract()], todo_diffs=diffs, todo_projects=projects,
        party_full_files={0: {"B2BLibraryController.cs": "FULL_FILE"}})
    assert _has_producer_drift(res_yes) == []


def test_real_wrong_endpoint_is_NOT_masked_by_full_file(monkeypatch):
    # The producer diff has a CONCRETE, judgeable, WRONG route → the fallback must
    # NOT fire (pfacts is non-empty and not param-only), so the real drift stands
    # even when a full file is supplied. Guards against the fix hiding true drift.
    _patch_common(monkeypatch)

    def _pfacts(diff_dict, project=None):
        vals = " ".join(str(v) for v in (diff_dict or {}).values())
        if "FULL_FILE" in vals:
            return [_Fact("GET", "/b2b/sublibrary/{companyId}")]   # would "fix" if used
        return [_Fact("GET", "/totally/wrong/route")]              # concrete + wrong
    monkeypatch.setattr(cr, "_producer_facts_from_diff", _pfacts)

    diffs = {0: {"B2BLibraryController.cs": "+ [HttpGet(\"/totally/wrong/route\")]"}}
    projects = {0: {"id": "api", "settings": {}}}

    res = cr.verify_endpoints_against_treaty(
        tenant_id="t", contracts=[_contract()], todo_diffs=diffs, todo_projects=projects,
        party_full_files={0: {"B2BLibraryController.cs": "FULL_FILE"}})
    prod = _has_producer_drift(res)
    assert prod and prod[0]["reason"] == "wrong_endpoint"        # NOT masked
    assert prod[0]["emitted_endpoint"] == ("GET", "/totally/wrong/route")


def test_REAL_csharp_class_route_resolved_from_full_file(monkeypatch):
    # END-TO-END with the REAL C# adapter (no _producer_facts_from_diff mock) —
    # the load-bearing claim: a whole-file blob resolves the class-level [Route]
    # prefix that a method-only diff hunk loses. This is the actual prod-defect
    # regression pin; it would fail if csharp.py stopped resolving prefixes.
    monkeypatch.setattr(cr, "is_cross_project_http", lambda c: True)
    monkeypatch.setattr(cr, "find_producers_for_endpoint", lambda *a, **k: [])
    monkeypatch.setattr(cr, "_cons_facts_from_diff",             # isolate producer
                        lambda d, p=None: [_Fact("GET", "/b2b/library/{id}")])

    contract = {"id": "c1", "type": "http_api", "status": "locked", "transport": "http",
                "endpoint": {"method": "GET", "path": "/b2b/library/{id}"},
                "producer": {"project_id": "api", "todo_idx": 0},
                "consumers": [{"project_id": "panel", "todo_idx": 1}]}
    # diff hunk: ONLY the new method — class-level [Route("b2b/library")] is absent
    diffs = {0: {"Controllers/B2BLibraryController.cs":
                 "+    [HttpGet(\"{id}\")]\n+    public IActionResult Get(int id) => Ok();\n"},
             1: {"panel.ts": "+ get"}}
    projects = {0: {"id": "api", "settings": {}}, 1: {"id": "panel", "settings": {}}}

    # WITHOUT full file → the real adapter yields a param-only fact → false unverifiable
    res_no = cr.verify_endpoints_against_treaty(
        tenant_id="t", contracts=[contract], todo_diffs=diffs, todo_projects=projects)
    prod_no = [d for d in res_no["drift"] if d["side"] == "producer"]
    assert prod_no and prod_no[0]["unverifiable"] is True, res_no["drift"]

    # WITH the full controller source → class [Route] resolves → NO producer drift
    full = {0: {"Controllers/B2BLibraryController.cs":
                "using Microsoft.AspNetCore.Mvc;\n"
                "namespace X {\n[ApiController]\n[Route(\"b2b/library\")]\n"
                "public class B2BLibraryController : ControllerBase\n{\n"
                "    [HttpGet(\"{id}\")]\n    public IActionResult Get(int id) => Ok();\n}\n}\n"}}
    res_yes = cr.verify_endpoints_against_treaty(
        tenant_id="t", contracts=[contract], todo_diffs=diffs, todo_projects=projects,
        party_full_files=full)
    assert [d for d in res_yes["drift"] if d["side"] == "producer"] == [], res_yes["drift"]


def test_consumer_no_facts_is_rescued_by_full_file(monkeypatch):
    monkeypatch.setattr(cr, "is_cross_project_http", lambda c: True)
    monkeypatch.setattr(cr, "find_producers_for_endpoint", lambda *a, **k: [])
    monkeypatch.setattr(cr, "_producer_facts_from_diff",
                        lambda d, p=None: [_Fact("GET", "/b2b/sublibrary/{companyId}")])

    def _cfacts(diff_dict, project=None):
        vals = " ".join(str(v) for v in (diff_dict or {}).values())
        if "FULL_FILE" in vals:
            return [_Fact("GET", "/b2b/sublibrary/{companyId}")]
        return []                                     # diff hunk: call not extractable
    monkeypatch.setattr(cr, "_cons_facts_from_diff", _cfacts)

    diffs = {0: {"api.cs": "+ producer"}, 1: {"panel.service.ts": "+ get"}}
    projects = {0: {"id": "api", "settings": {}}, 1: {"id": "panel", "settings": {}}}

    res_no = cr.verify_endpoints_against_treaty(
        tenant_id="t", contracts=[_contract()], todo_diffs=diffs, todo_projects=projects)
    cons_no = [d for d in res_no["drift"] if d["side"] == "consumer"]
    assert cons_no and cons_no[0].get("no_facts") is True

    res_yes = cr.verify_endpoints_against_treaty(
        tenant_id="t", contracts=[_contract()], todo_diffs=diffs, todo_projects=projects,
        party_full_files={1: {"panel.service.ts": "FULL_FILE"}})
    assert [d for d in res_yes["drift"] if d["side"] == "consumer"] == []
