"""Risk #3 (2026-07-22): a route that interpolates a constant/base-path living
in ANOTHER file can't be judged wrong from the diff alone — it is UNVERIFIABLE
(fail-closed), never a FALSE 'wrong endpoint' that triggers a wrong repair."""
import importlib

cr = importlib.import_module("v2.contracts.contract_registry")


class TestDetector:
    def test_concrete_paths_are_resolved(self):
        assert cr._is_unresolved_route("/account/authenticatea-otp") is False
        assert cr._is_unresolved_route("/v1/users/{id}") is False

    def test_interpolations_are_unresolved(self):
        assert cr._is_unresolved_route("${BASE_PATH}/otp") is True
        assert cr._is_unresolved_route("{{api}}/x") is True
        assert cr._is_unresolved_route("`${b}/x`") is True

    def test_constant_member_reference_is_unresolved(self):
        assert cr._is_unresolved_route("AUTH_ENDPOINTS.LOGIN") is True


class _Fact:
    def __init__(self, method, url):
        self.method, self.url = method, url


class TestVerifierMarksUnverifiable:
    def _contract(self):
        return {"id": "c", "type": "http_api", "status": "locked", "transport": "http",
                "endpoint": {"method": "POST", "path": "/account/authenticatea-otp"},
                "producer": {"project_id": "api", "todo_idx": 0},
                "consumers": [{"project_id": "web", "todo_idx": 1}]}

    def test_unresolved_consumer_route_is_unverifiable_not_wrong(self, monkeypatch):
        monkeypatch.setattr(cr, "is_cross_project_http", lambda c: True)
        monkeypatch.setattr(cr, "find_producers_for_endpoint", lambda *a, **k: [])
        # consumer extracts an unresolved templated route (constant in another file)
        monkeypatch.setattr(cr, "_cons_facts_from_diff",
                            lambda d, p=None: [_Fact("POST", "${BASE}/${Routes.Otp}")])
        monkeypatch.setattr(cr, "_producer_facts_from_diff", lambda d, p=None: [])
        res = cr.verify_endpoints_against_treaty(
            tenant_id="t", contracts=[self._contract()],
            todo_diffs={1: {"auth.service.ts": "+ this.http.post(`${BASE}/${Routes.Otp}`, b)"}},
            todo_projects={1: {"id": "web", "settings": {}}})
        cons_rows = [d for d in res["drift"] if d["side"] == "consumer"]
        assert cons_rows and cons_rows[0]["reason"] == "unverifiable"
        assert cons_rows[0]["unverifiable"] is True

    def test_concrete_wrong_route_still_wrong_endpoint(self, monkeypatch):
        monkeypatch.setattr(cr, "is_cross_project_http", lambda c: True)
        monkeypatch.setattr(cr, "find_producers_for_endpoint", lambda *a, **k: [])
        monkeypatch.setattr(cr, "_cons_facts_from_diff",
                            lambda d, p=None: [_Fact("POST", "/account/request-otp")])
        monkeypatch.setattr(cr, "_producer_facts_from_diff", lambda d, p=None: [])
        res = cr.verify_endpoints_against_treaty(
            tenant_id="t", contracts=[self._contract()],
            todo_diffs={1: {"auth.service.ts": "+ post"}},
            todo_projects={1: {"id": "web", "settings": {}}})
        cons_rows = [d for d in res["drift"] if d["side"] == "consumer"]
        assert cons_rows and cons_rows[0]["reason"] == "wrong_endpoint"
