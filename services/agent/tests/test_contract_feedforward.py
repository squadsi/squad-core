"""Layer B — feed-forward contract reconcile unit tests.

Replays the spec_43d3d7d6 shape: a backend producer builds a route that
differs from the contract proposal; the module must re-pin the contract to
the producer's real route + annotate it, so a downstream frontend consumer
reads reality in its Phase-7 prompt block.
"""
import importlib

import pytest

ff = importlib.import_module("v2.contracts.feedforward")


class _FakeFact:
    def __init__(self, method, url):
        self.method = method
        self.url = url


class _FakeAdapter:
    def __init__(self, facts):
        self._facts = facts

    def extract_producer_facts(self, diff_files):
        return self._facts


class TestReconcileEndpoint:
    def test_none_when_declared_matches(self):
        assert ff.reconcile_endpoint(("POST", "/a"), {("POST", "/a")}) is None

    def test_none_on_empty_routes(self):
        assert ff.reconcile_endpoint(("POST", "/a"), set()) is None

    def test_same_path_method_drift(self):
        # GET proposed, producer built POST on the same path → adopt POST.
        assert ff.reconcile_endpoint(("GET", "/a"), {("POST", "/a")}) == ("POST", "/a")

    def test_lone_route_wholesale(self):
        # Re-pinned 2026-09-06 (audit/refutations): a lone route is adopted
        # only when it is ABOUT the declared endpoint (is_related_drift /
        # paths_agree — the finalize verifier's D5 guard); an unrelated lone
        # route (a health endpoint next to a service edit) is refused.
        assert ff.reconcile_endpoint(
            ("POST", "/proposal"), {("POST", "/account/authenticateao")}
        ) is None
        assert ff.reconcile_endpoint(
            ("POST", "/account/authenticate-otp"), {("POST", "/account/authenticateao")}
        ) == ("POST", "/account/authenticateao")

    def test_ambiguous_multiroute_is_none(self):
        assert ff.reconcile_endpoint(
            ("POST", "/x"), {("POST", "/a"), ("POST", "/b")}
        ) is None

    def test_case_insensitive_method(self):
        assert ff.reconcile_endpoint(("get", "/a"), {("post", "/a")}) == ("POST", "/a")


class TestLoadContracts:
    def test_prefers_spec_location(self):
        s = {"data": {"spec": {"contracts": [{"id": "c1"}]},
                      "contracts": [{"id": "flat"}]}}
        lst, loc = ff._load_contracts(s)
        assert loc == ("spec", "contracts")
        assert lst[0]["id"] == "c1"

    def test_falls_back_to_flat(self):
        s = {"data": {"contracts": [{"id": "flat"}]}}
        lst, loc = ff._load_contracts(s)
        assert loc == (None, "contracts")
        assert lst[0]["id"] == "flat"

    def test_empty_when_none(self):
        assert ff._load_contracts({"data": {}}) == ([], None)

    def test_handles_json_string_data(self):
        import json
        s = {"data": json.dumps({"spec": {"contracts": [{"id": "c1"}]}})}
        lst, loc = ff._load_contracts(s)
        assert lst[0]["id"] == "c1"


class TestReconcileAfterProducer:
    def _spec_session(self):
        # Backend producer todo idx 0 in project proj_api; contract proposes
        # POST /account/authenticate-otp but backend will build authenticateao.
        contract = {
            "id": "otp_only_login",
            "type": "http_api",
            "endpoint": {"method": "POST", "path": "/account/authenticate-otp"},
            "producer": {"project_id": "proj_api", "todo_idx": 0},
            "consumers": [{"project_id": "proj_panel", "todo_idx": 1}],
        }
        session = {
            "id": "sess_1", "tenant_id": "t1",
            "data": {"spec": {"contracts": [contract]}},
        }
        todo = {"data": {"order_idx": 0}}
        todo_result = {
            "ok": True,
            "milestones": [{
                "project_id": "proj_api",
                "diff_per_file": {"AuthController.cs": "+ [HttpPost(\"authenticateao\")]"},
            }],
        }
        projects = {"proj_api": {"settings": {"languages": ["csharp"]}}}
        return session, todo, todo_result, projects, contract

    def test_repins_and_annotates(self, monkeypatch):
        monkeypatch.setattr(ff, "enabled", lambda *a, **k: True)
        monkeypatch.setattr(ff, "_persist", lambda *a, **k: None)
        from v2.contracts import registry
        # 2026-09-06: extraction is FILES-FIRST via `producer_facts_for_diff`
        # (the project language is only a fallback) — inject at that seam.
        monkeypatch.setattr(
            registry, "producer_facts_for_diff",
            lambda diff, project=None, spec_id="": [_FakeFact("POST", "/account/authenticateao")])

        session, todo, todo_result, projects, contract = self._spec_session()
        out = ff.reconcile_after_producer(
            session=session, spec={"id": "spec_1"}, todo=todo,
            todo_result=todo_result, projects=projects)

        assert out is not None
        _to = out["reconciled"][0]["to"]
        assert _to["method"] == "POST" and _to["path"] == "/account/authenticateao"
        assert _to["version"] == 2   # pre-lock relock is explicit + versioned
        # The contract dict was mutated IN PLACE → the downstream consumer's
        # Phase-7 read sees the real route.
        assert contract["endpoint"]["path"] == "/account/authenticateao"
        assert "PRODUCER ALREADY IMPLEMENTED" in contract["notes"]
        assert "[relock v2]" in contract["notes"]

    def test_noop_when_flag_off(self, monkeypatch):
        monkeypatch.setattr(ff, "enabled", lambda *a, **k: False)
        session, todo, todo_result, projects, contract = self._spec_session()
        assert ff.reconcile_after_producer(
            session=session, spec={}, todo=todo,
            todo_result=todo_result, projects=projects) is None
        assert contract["endpoint"]["path"] == "/account/authenticate-otp"

    def test_noop_when_not_producer(self, monkeypatch):
        monkeypatch.setattr(ff, "enabled", lambda *a, **k: True)
        session, todo, todo_result, projects, contract = self._spec_session()
        # This todo is idx 0 in proj_api; make the contract's producer someone else.
        contract["producer"] = {"project_id": "proj_other", "todo_idx": 9}
        assert ff.reconcile_after_producer(
            session=session, spec={}, todo=todo,
            todo_result=todo_result, projects=projects) is None

    def test_noop_when_route_already_matches(self, monkeypatch):
        monkeypatch.setattr(ff, "enabled", lambda *a, **k: True)
        from v2.contracts import registry
        monkeypatch.setattr(
            registry, "adapter_for_project",
            lambda p: _FakeAdapter([_FakeFact("POST", "/account/authenticate-otp")]))
        session, todo, todo_result, projects, contract = self._spec_session()
        assert ff.reconcile_after_producer(
            session=session, spec={}, todo=todo,
            todo_result=todo_result, projects=projects) is None

    def test_noop_when_todo_failed(self, monkeypatch):
        monkeypatch.setattr(ff, "enabled", lambda *a, **k: True)
        session, todo, todo_result, projects, contract = self._spec_session()
        todo_result["ok"] = False
        assert ff.reconcile_after_producer(
            session=session, spec={}, todo=todo,
            todo_result=todo_result, projects=projects) is None

    def test_never_raises_on_bad_adapter(self, monkeypatch):
        monkeypatch.setattr(ff, "enabled", lambda *a, **k: True)
        from v2.contracts import registry
        monkeypatch.setattr(registry, "adapter_for_project",
                            lambda p: (_ for _ in ()).throw(RuntimeError("boom")))
        session, todo, todo_result, projects, contract = self._spec_session()
        assert ff.reconcile_after_producer(
            session=session, spec={}, todo=todo,
            todo_result=todo_result, projects=projects) is None
