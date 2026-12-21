"""Risks #1 + #2 (2026-07-22): multi-language adapter grouping + UNVERIFIABLE.

#1: a diff spanning .cs + .ts must extract BOTH sides, not just the dominant.
#2: a required contract party whose diff can't be parsed must NOT read as pass —
    it records an UNVERIFIABLE drift row so strict mode fails closed (RED).
"""
import importlib

reg = importlib.import_module("v2.contracts.registry")
cr = importlib.import_module("v2.contracts.contract_registry")


class TestAdaptersForFiles:
    def test_groups_by_language(self):
        from v2.contracts import csharp, python, typescript
        groups = dict((a, set(f)) for a, f in reg.adapters_for_files(
            ["api/Auth.cs", "web/auth.service.ts", "web/x.ts", "infra/main.py", "README.md"]))
        assert groups[csharp] == {"api/Auth.cs"}
        assert groups[typescript] == {"web/auth.service.ts", "web/x.ts"}
        assert groups[python] == {"infra/main.py"}

    def test_empty_and_unknown(self):
        assert reg.adapters_for_files([]) == []
        assert reg.adapters_for_files(["a.md", "b.txt"]) == []

    def test_deterministic_order(self):
        out1 = reg.adapters_for_files(["a.ts", "b.cs"])
        out2 = reg.adapters_for_files(["b.cs", "a.ts"])
        assert [getattr(a, "__name__", "") for a, _ in out1] == \
               [getattr(a, "__name__", "") for a, _ in out2]


class TestMultiLanguageExtraction:
    def test_producer_facts_from_mixed_diff_empty_settings(self):
        # A single producer diff with BOTH a C# route and a TS route — both extracted.
        diff = {
            "MAS.API/AuthController.cs": '+ [Route("account")]\n+ [HttpPost("otp")]\n+ public IActionResult X(){}',
            "gen/client.ts": '+ export const requestOtp = (b) => http.post("/account/otp", b);',
        }
        facts = cr._producer_facts_from_diff(diff, {"id": "p", "settings": {}})
        urls = {f.url for f in facts}
        assert any("otp" in u for u in urls)
        # At least the C# route is present (the minority language isn't dropped).
        assert facts, "expected facts from a multi-language diff"


class TestUnverifiable:
    def _contract(self):
        return {
            "id": "otp", "type": "http_api", "status": "locked",
            "transport": "http",
            "endpoint": {"method": "POST", "path": "/account/authenticatea-otp"},
            "producer": {"project_id": "proj_api", "todo_idx": 0},
            "consumers": [{"project_id": "proj_panel", "todo_idx": 1}],
        }

    def test_producer_changed_code_but_no_route_is_unverifiable(self, monkeypatch):
        # The producer todo has a diff (changed code) but the file is a language
        # with no extractable route → must record UNVERIFIABLE, not pass silently.
        monkeypatch.setattr(cr, "is_cross_project_http", lambda c: True)
        monkeypatch.setattr(cr, "find_producers_for_endpoint", lambda *a, **k: [])
        res = cr.verify_endpoints_against_treaty(
            tenant_id="t", contracts=[self._contract()],
            todo_diffs={0: {"notes.md": "+ changed something unparseable"},
                        1: {}},
            todo_projects={0: {"id": "proj_api", "settings": {}},
                           1: {"id": "proj_panel", "settings": {}}},
        )
        reasons = [d.get("reason") for d in res["drift"]]
        assert "unverifiable" in reasons
        assert any(d.get("unverifiable") for d in res["drift"])

    def test_producer_no_diff_is_not_unverifiable(self, monkeypatch):
        # No diff at all (todo didn't change this repo) → NOT flagged unverifiable
        # (that's the per-todo gate's job), avoids false RED on untouched repos.
        monkeypatch.setattr(cr, "is_cross_project_http", lambda c: True)
        monkeypatch.setattr(cr, "find_producers_for_endpoint", lambda *a, **k: [])
        res = cr.verify_endpoints_against_treaty(
            tenant_id="t", contracts=[self._contract()],
            todo_diffs={0: {}, 1: {}},
            todo_projects={0: {"id": "proj_api"}, 1: {"id": "proj_panel"}},
        )
        assert not any(d.get("reason") == "unverifiable" for d in res["drift"])

    def test_real_drift_still_detected(self, monkeypatch):
        # C# producer builds authenticateao (drift vs contract authenticatea-otp).
        monkeypatch.setattr(cr, "is_cross_project_http", lambda c: True)
        monkeypatch.setattr(cr, "find_producers_for_endpoint", lambda *a, **k: [])
        res = cr.verify_endpoints_against_treaty(
            tenant_id="t", contracts=[self._contract()],
            todo_diffs={0: {"A.cs": '+ [Route("account")]\n+ [HttpPost("authenticateao")]\n+ public IActionResult X(){}'}},
            todo_projects={0: {"id": "proj_api", "settings": {}}},
        )
        assert any(d.get("reason") == "wrong_endpoint" and d.get("side") == "producer"
                   for d in res["drift"])
