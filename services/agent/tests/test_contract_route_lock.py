"""Layer A — binding route-lock unit tests (replays spec_43d3d7d6)."""
import importlib

import pytest

rl = importlib.import_module("v2.contracts.route_lock")


class _Fact:
    def __init__(self, method, url):
        self.method = method
        self.url = url


class _Adapter:
    def __init__(self, prod=None, cons=None):
        self._p = prod or []
        self._c = cons or []

    def extract_producer_facts(self, diff):
        return self._p

    def extract_consumer_facts(self, diff):
        return self._c


class TestCheckParty:
    def test_no_violation_when_route_matches(self):
        assert rl.check_party(
            "producer", ("POST", "/account/authenticatea-otp"),
            [_Fact("POST", "/account/authenticatea-otp")]) is None

    def test_no_violation_when_no_facts(self):
        # No emitted route = no evidence; the per-todo gate covers absence.
        assert rl.check_party("consumer", ("POST", "/a"), []) is None

    def test_violation_on_drifted_path(self):
        v = rl.check_party(
            "consumer", ("POST", "/account/authenticatea-otp"),
            [_Fact("POST", "/account/authenticate-otp")])
        assert v is not None
        assert v["canonical"]["path"] == "/account/authenticatea-otp"
        assert "POST /account/authenticate-otp" in v["emitted"]

    def test_match_is_case_and_base_insensitive(self):
        # Frontend calls ${base}/Account/Authenticatea-Otp → normalizes equal.
        assert rl.check_party(
            "consumer", ("POST", "/account/authenticatea-otp"),
            [_Fact("post", "${base}/account/authenticatea-otp")]) is None

    def test_method_drift_is_a_violation(self):
        v = rl.check_party("producer", ("POST", "/a"), [_Fact("GET", "/a")])
        assert v is not None


class TestCanonical:
    def test_skips_non_http_type(self):
        assert rl._canonical({"type": "shared_dto", "endpoint": {"method": "GET", "path": "/x"}}) is None

    def test_skips_empty_endpoint(self):
        assert rl._canonical({"type": "http_api", "endpoint": {"method": "GET", "path": "/"}}) is None

    def test_returns_method_path(self):
        assert rl._canonical(
            {"type": "http_api", "endpoint": {"method": "post", "path": "/a"}}) == ("POST", "/a")


class TestFindViolations:
    def _session(self, endpoint_path="/account/authenticatea-otp"):
        contract = {
            "id": "otp_only_login", "type": "http_api",
            "endpoint": {"method": "POST", "path": endpoint_path},
            "producer": {"project_id": "proj_api", "todo_idx": 0},
            "consumers": [{"project_id": "proj_panel", "todo_idx": 1}],
        }
        return {"id": "s", "tenant_id": "t", "data": {"spec": {"contracts": [contract]}}}

    def test_backend_drift_flagged(self, monkeypatch):
        from v2.contracts import registry
        monkeypatch.setattr(
            registry, "producer_facts_for_diff",
            lambda diff, project=None, spec_id="": [_Fact("POST", "/account/authenticateao")])
        session = self._session()
        todo = {"data": {"order_idx": 0}}
        tr = {"ok": True, "milestones": [
            {"project_id": "proj_api", "diff_per_file": {"C.cs": "+x"}}]}
        vs = rl.find_violations(session, todo, tr, {"proj_api": {"settings": {"languages": ["csharp"]}}})
        assert len(vs) == 1
        assert vs[0]["role"] == "producer"
        assert vs[0]["contract_id"] == "otp_only_login"

    def test_consumer_match_no_violation(self, monkeypatch):
        from v2.contracts import registry
        monkeypatch.setattr(
            registry, "consumer_facts_for_diff",
            lambda diff, project=None, spec_id="": [_Fact("POST", "/account/authenticatea-otp")])
        session = self._session()
        todo = {"data": {"order_idx": 1}}  # the consumer todo
        tr = {"ok": True, "milestones": [
            {"project_id": "proj_panel", "todo_idx": 1, "diff_per_file": {"s.ts": "+x"}}]}
        vs = rl.find_violations(session, todo, tr, {"proj_panel": {"settings": {"languages": ["typescript"]}}})
        assert vs == []


class TestEnforce:
    def _args(self, ok=True, adapter_prod=None):
        contract = {
            "id": "c1", "type": "http_api",
            "endpoint": {"method": "POST", "path": "/account/authenticatea-otp"},
            "producer": {"project_id": "proj_api", "todo_idx": 0},
            "consumers": [{"project_id": "proj_panel", "todo_idx": 1}],
        }
        session = {"id": "s", "tenant_id": "t", "data": {"spec": {"contracts": [contract]}}}
        todo = {"data": {"order_idx": 0}}
        tr = {"ok": ok, "milestones": [
            {"project_id": "proj_api", "diff_per_file": {"C.cs": "+x"}}]}
        projects = {"proj_api": {"settings": {"languages": ["csharp"]}}}
        return session, todo, tr, projects

    def test_returns_directive_under_budget(self, monkeypatch):
        monkeypatch.setattr(rl, "enabled", lambda *a, **k: True)
        from v2.contracts import registry
        monkeypatch.setattr(
            registry, "producer_facts_for_diff",
            lambda diff, project=None, spec_id="": [_Fact("POST", "/account/authenticateao")])
        session, todo, tr, projects = self._args()
        out = rl.enforce(session=session, todo=todo, todo_result=tr,
                         attempt_no=1, projects=projects)
        assert out is not None
        assert "CONTRACT_ROUTE_LOCK_VIOLATION" in out
        assert "/account/authenticatea-otp" in out

    def test_stops_forcing_past_budget(self, monkeypatch):
        # Budget exhausted → defer to Layer B, do NOT loop forever.
        monkeypatch.setattr(rl, "enabled", lambda *a, **k: True)
        from v2.contracts import registry
        monkeypatch.setattr(
            registry, "producer_facts_for_diff",
            lambda diff, project=None, spec_id="": [_Fact("POST", "/account/authenticateao")])
        session, todo, tr, projects = self._args()
        assert rl.enforce(session=session, todo=todo, todo_result=tr,
                          attempt_no=rl._MAX_REDOS + 1, projects=projects) is None

    def test_noop_when_flag_off(self, monkeypatch):
        monkeypatch.setattr(rl, "enabled", lambda *a, **k: False)
        session, todo, tr, projects = self._args()
        assert rl.enforce(session=session, todo=todo, todo_result=tr,
                          attempt_no=1, projects=projects) is None

    def test_noop_when_todo_failed(self, monkeypatch):
        monkeypatch.setattr(rl, "enabled", lambda *a, **k: True)
        session, todo, tr, projects = self._args(ok=False)
        assert rl.enforce(session=session, todo=todo, todo_result=tr,
                          attempt_no=1, projects=projects) is None

    def test_never_raises(self, monkeypatch):
        monkeypatch.setattr(rl, "enabled", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
        session, todo, tr, projects = self._args()
        assert rl.enforce(session=session, todo=todo, todo_result=tr,
                          attempt_no=1, projects=projects) is None


class TestFileFallbackIntegration:
    """The 2026-07-22 fix: with EMPTY project settings (the real prod shape),
    route_lock must still resolve the C# adapter from the .cs diff and catch
    the drift — no adapter mock, real extraction."""

    def test_empty_settings_project_still_enforces(self, monkeypatch):
        monkeypatch.setattr(rl, "enabled", lambda *a, **k: True)
        contract = {
            "id": "otp", "type": "http_api",
            "endpoint": {"method": "POST", "path": "/account/authenticateaotp"},
            "producer": {"project_id": "proj_api", "todo_idx": 0},
            "consumers": [{"project_id": "proj_panel", "todo_idx": 1}],
        }
        session = {"id": "s", "tenant_id": "t", "data": {"spec": {"contracts": [contract]}}}
        todo = {"data": {"order_idx": 0}}
        # Real C# producer diff that drifts (authenticateao, not authenticateaotp).
        cs_diff = (
            '+    [Route("account")]\n'
            '+    public class AuthenticationController : ControllerBase {\n'
            '+        [HttpPost("authenticateao")]\n'
            '+        public async Task<IActionResult> AuthenticateAdminOtp() { }\n'
        )
        tr = {"ok": True, "milestones": [
            {"project_id": "proj_api", "todo_idx": 0,
             "diff_per_file": {"MAS.API/Controllers/AuthenticationController.cs": cs_diff}}]}
        # EMPTY settings — the exact production shape that broke enforcement.
        projects = {"proj_api": {"id": "proj_api", "settings": {}}}
        out = rl.enforce(session=session, todo=todo, todo_result=tr,
                         attempt_no=1, projects=projects)
        assert out is not None
        assert "/account/authenticateaotp" in out

    def test_durable_contracts_and_loop_idx(self, monkeypatch):
        """2026-07-22 incident: contracts live in the specs.contracts DB column
        (NOT session.data), and the milestone todo_idx is None. route_lock must
        load durable-first and use the caller's loop idx to still enforce."""
        monkeypatch.setattr(rl, "enabled", lambda *a, **k: True)
        contract = {
            "id": "otp", "type": "http_api",
            "endpoint": {"method": "POST", "path": "/authenticatea-otp"},
            "producer": {"project_id": "proj_api", "todo_idx": 0},
            "consumers": [{"project_id": "proj_panel", "todo_idx": 1}],
        }
        # Durable column has the contract; session.data is EMPTY.
        from v2 import spec as spec_mod
        monkeypatch.setattr(spec_mod, "get_spec",
                            lambda sid: {"id": "spec_1", "contracts": [contract]})
        session = {"id": "s", "tenant_id": "t", "data": {}}
        todo = {"data": {}}  # no order_idx → must fall back to the loop idx
        cs_diff = ('+    [Route("account")]\n'
                   '+    [HttpPost("request-otp")]\n'
                   '+    public async Task<IActionResult> X() { }\n')
        tr = {"ok": True, "milestones": [
            {"project_id": "proj_api", "todo_idx": None,
             "diff_per_file": {"AuthController.cs": cs_diff}}]}
        projects = {"proj_api": {"id": "proj_api", "settings": {}}}
        out = rl.enforce(session=session, todo=todo, todo_result=tr,
                         attempt_no=1, projects=projects,
                         spec={"id": "spec_1"}, todo_idx=0)
        assert out is not None
        assert "/authenticatea-otp" in out
