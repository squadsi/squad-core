"""2026-07-22 — the 3-point fix after a spec shipped GREEN despite divergence.

#1 the RED/GREEN status must honor the FINALIZE GATE's diff-vs-diff detection,
   not only STEP C's treaty verifier (which had a blind spot → GREEN).
#2 the treaty verifier gains a diff-vs-diff producer↔consumer net.
#3 endpoint matching tolerates a controller-prefix difference (a C# route
   extracted without its class [Route("account")] prefix).
"""
import importlib

cs = importlib.import_module("v2.contracts.contract_status")
cr = importlib.import_module("v2.contracts.contract_registry")


class TestStatusHonorsFinalize:  # #1
    def test_finalize_diverged_step_c_blind_is_red(self):
        assert cs.contracts_ok({"attempted": 0, "residual": []}, [],
                               finalize_diverged=True) is False

    def test_finalize_diverged_stays_red_even_after_a_step_c_repair(self):
        # 2026-09-06: the finalize gate is never re-run after STEP C (which
        # re-verifies only its own treaty view), so a repair of some OTHER
        # contract must not read as GREEN for the diverged one.
        assert cs.contracts_ok({"attempted": 1, "residual": []}, [],
                               finalize_diverged=True) is False

    def test_no_divergence_is_green(self):
        assert cs.contracts_ok({"attempted": 0, "residual": []}, [],
                               finalize_diverged=False) is True


class TestPrefixTolerantMatching:  # #3
    def test_missing_controller_prefix_is_same_endpoint(self):
        assert cr._routes_agree("POST", "/authenticatea-otp",
                                "POST", "/account/authenticatea-otp") is True
        assert cr._endpoint_matches("POST", "/account/authenticatea-otp",
                                    "POST", "/authenticatea-otp") is True

    def test_different_action_still_drifts(self):
        assert cr._routes_agree("POST", "/account/authenticatea-passwordless",
                                "POST", "/authenticatea-otp") is False

    def test_method_difference_never_matches(self):
        assert cr._routes_agree("GET", "/account/x", "POST", "/account/x") is False

    def test_path_params_unify(self):
        assert cr._routes_agree("GET", "/users/{id}", "GET", "/users/{formId}") is True


class _Fact:
    def __init__(self, method, url):
        self.method, self.url = method, url


class TestDiffVsDiffNet:  # #2
    def _contract(self):
        return {"id": "c", "type": "http_api", "status": "locked", "transport": "http",
                "endpoint": {"method": "POST", "path": "/authenticatea-otp"},
                "producer": {"project_id": "api", "todo_idx": 0},
                "consumers": [{"project_id": "web", "todo_idx": 1}]}

    def test_consumer_matching_stale_treaty_but_not_producer_is_drift(self, monkeypatch):
        # Treaty says /authenticatea-otp; producer really built
        # /account/authenticatea-otp (prefix); consumer calls
        # /account/authenticatea-passwordless — matches neither → drift.
        monkeypatch.setattr(cr, "is_cross_project_http", lambda c: True)
        monkeypatch.setattr(cr, "find_producers_for_endpoint", lambda *a, **k: [])
        monkeypatch.setattr(cr, "_producer_facts_from_diff",
                            lambda d, p=None: [_Fact("POST", "/account/authenticatea-otp")])
        monkeypatch.setattr(cr, "_cons_facts_from_diff",
                            lambda d, p=None: [_Fact("POST", "/account/authenticatea-passwordless")])
        res = cr.verify_endpoints_against_treaty(
            tenant_id="t", contracts=[self._contract()],
            todo_diffs={0: {"A.cs": "+x"}, 1: {"a.ts": "+y"}},
            todo_projects={0: {"id": "api", "settings": {}}, 1: {"id": "web", "settings": {}}})
        assert any(d["side"] == "consumer" and d["reason"] == "wrong_endpoint"
                   for d in res["drift"])

    def test_consumer_agreeing_with_producer_modulo_prefix_is_clean(self, monkeypatch):
        # Producer /account/authenticatea-otp, consumer /account/authenticatea-otp
        # (both concrete, agree) → no drift.
        monkeypatch.setattr(cr, "is_cross_project_http", lambda c: True)
        monkeypatch.setattr(cr, "find_producers_for_endpoint", lambda *a, **k: [])
        monkeypatch.setattr(cr, "_producer_facts_from_diff",
                            lambda d, p=None: [_Fact("POST", "/account/authenticatea-otp")])
        monkeypatch.setattr(cr, "_cons_facts_from_diff",
                            lambda d, p=None: [_Fact("POST", "/account/authenticatea-otp")])
        res = cr.verify_endpoints_against_treaty(
            tenant_id="t", contracts=[self._contract()],
            todo_diffs={0: {"A.cs": "+x"}, 1: {"a.ts": "+y"}},
            todo_projects={0: {"id": "api", "settings": {}}, 1: {"id": "web", "settings": {}}})
        assert not [d for d in res["drift"] if d["side"] == "consumer"]
