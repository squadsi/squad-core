"""Per-todo contract gates — 2026-09-06 audit group "per-todo-gates" (PR 461).

Pins the nine fixes that decide what a per-todo gate does with a committed
diff, in the order of the audit list:

  1. resolve.is_related_drift — no "same resource, different action" bucket.
  2. route_lock.corrective_directive — the CONSUMER line says add/conform THIS
     contract's call, never "change the route string" of an unrelated call.
  3. feedforward.reconcile_endpoint — refuses a prefix-lost lone candidate.
  4. contract_registry.audit_producer_implementation — shared routes_agree.
  5. contract_invalid.handle — idx-bound parties map to todo_ids.
  6. route_lock / feedforward / lock_semantics — PER PROJECT SCOPE.
  7. serial path — a gate rejection never flips a rejected commit complete;
     the retry gets the directive whole + drops the poisoned conversation.
  8. one `contract_enforcement_outcome` event per gate pass.
  9. double prefix — LAW line + `double_prefix_suspect` fact + route_lock log.

Resumed items (a)-(e):
  a. contract_registry._routes_agree delegates to resolve.routes_agree; the
     treaty verifier drops param-only facts (all-param-only = unverifiable).
  b. resolve._segs_match accepts dotted versions and a bare `{p}` vs `v<n>`.
  c. contract_redo.is_contract_redo knows the coherence markers; the DAG
     conversation drop reads the TODO-level error.
  d. serial retry text via `_retry_feedback`; every milestone re-plans.
  e. a CONTRACT REDO / AUTO-RETRY feedback is injected as a BINDING directive.
"""
from __future__ import annotations

import inspect
import os
from types import SimpleNamespace as NS

import pytest

from v2.contracts import (
    compiler,
    contract_invalid,
    contract_registry,
    feedforward,
    lock_semantics,
    outcome,
    producer_completeness,
    route_lock,
    scopes,
    typescript,
)
from v2.contracts.resolve import is_related_drift, routes_agree
from v2.contracts.schema import Contract
from v2.orchestration import contract_redo


class _Fact:
    def __init__(self, method, url, **kw):
        self.method, self.url = method, url
        for k, v in kw.items():
            setattr(self, k, v)


@pytest.fixture
def outcomes(monkeypatch):
    """Capture every (layer, outcome) the gates record."""
    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(outcome, "record", lambda layer, oc, **ctx: seen.append((layer, oc)))
    return seen


# ── 1. consumer drift = near-miss evidence only ───────────────────────────
_NDO = ("GET", "/api/national-day-offer/current")


def test_sibling_action_on_same_resource_is_not_drift():
    # the consumer legitimately calls the LIST action while the contract is CURRENT
    assert not is_related_drift(_NDO, "GET", "/api/national-day-offer/list")
    assert not is_related_drift(_NDO, "GET", "/national-day-offer/list")
    assert not is_related_drift(("GET", "/api/coupons/current"), "GET", "/api/coupons/validate")
    # and check_party agrees: no violation, nothing to re-do
    assert route_lock.check_party("consumer", _NDO, [_Fact("GET", "/api/national-day-offer/list")]) is None


def test_near_miss_evidence_is_still_drift():
    # the OTP typo class: difflib ratio on the last static segment
    assert is_related_drift(("POST", "/account/authenticatea-otp"), "POST", "/account/authenticate-otp")
    assert is_related_drift(("POST", "/account/authenticate-otp"), "POST", "/account/authenticatea-otp")
    # same path, wrong verb
    assert is_related_drift(_NDO, "POST", "/api/national-day-offer/current")
    # last-segment containment (singular/plural)
    assert is_related_drift(("POST", "/v1/national-day-offer"), "POST", "/v1/national-day-offers")
    # and the bucket that is gone: no `_resource_key` overlap test in the function body
    src = inspect.getsource(is_related_drift)
    assert "cres & eres" not in src and "_resource_segments" not in src


# ── 2. role-aware corrective directive ────────────────────────────────────
def test_consumer_directive_says_add_or_conform_this_contracts_call():
    d = route_lock.corrective_directive([{
        "role": "consumer", "contract_id": "ndo_current",
        "canonical": {"method": "GET", "path": "/api/national-day-offer/current"},
        "emitted": ["GET /api/national-day-offer/currnt"],
    }])
    assert "ADD or CONFORM the call for THIS contract" in d
    assert "do NOT modify any other call" in d
    assert "GET /api/national-day-offer/current" in d
    assert "Change the route string" not in d and "change the route string" not in d


def test_producer_directive_still_changes_the_route_string():
    d = route_lock.corrective_directive([{
        "role": "producer", "contract_id": "c1",
        "canonical": {"method": "POST", "path": "/account/authenticate-otp"},
        "emitted": ["POST /account/authenticateao"],
    }])
    assert "change the route string to the required value verbatim" in d
    assert "ADD or CONFORM" not in d


# ── 3. feedforward refuses a prefix-lost lone candidate ───────────────────
def test_reconcile_refuses_candidate_with_fewer_static_segments(monkeypatch):
    warned: list = []
    monkeypatch.setattr(feedforward._log, "warning", lambda ev, **kw: warned.append((ev, kw)))
    # the C# extractor lost `[Route("api/NationalDayOffer")]` outside the hunk
    assert feedforward.reconcile_endpoint(("GET", "/api/NationalDayOffer/current"), {("POST", "/current")}) is None
    assert [ev for ev, _ in warned] == ["contract_feedforward_ambiguous"]
    # a lone candidate with MORE static segments is still adopted when it is
    # ABOUT the declared endpoint (the OTP class: same resource, longer path)
    assert feedforward.reconcile_endpoint(("POST", "/account/authenticate"), {("POST", "/api/account/authenticateao")}) \
        == ("POST", "/api/account/authenticateao")
    # …but a lone route on ANOTHER resource is refused, however long (2026-09-06
    # refutation D5 — the health-route class; merge critic 3(i))
    assert feedforward.reconcile_endpoint(("POST", "/proposal"), {("POST", "/account/authenticateao")}) is None
    assert scopes.static_segment_count("/api/NationalDayOffer/current") == 3
    assert scopes.static_segment_count("/current") == 1
    assert scopes.static_segment_count("/api/v{version}/x/{id}") == 2


# ── 4. producer-impl audit uses the shared agreement rule ─────────────────
def _contract(cid, method, path, prod="proj_backend", cons="proj_frontend"):
    return {"id": cid, "type": "http_api", "status": "locked",
            "endpoint": {"path": path, "method": method},
            "producer": {"todo_idx": 0, "project_id": prod},
            "consumers": [{"todo_idx": 2, "project_id": cons}]}


def test_producer_impl_audit_is_prefix_tolerant():
    res = contract_registry.audit_producer_implementation(
        contracts=[_contract("ndo_current", "GET", "/api/NationalDayOffer/current")],
        producer_routes_by_project={"proj_backend": {("GET", "/current")}})
    assert res["checked"] == 1 and res["catches"] == []
    # a genuinely different action is still never-built
    res = contract_registry.audit_producer_implementation(
        contracts=[_contract("t", "GET", "/v1/tickets")],
        producer_routes_by_project={"proj_backend": {("GET", "/ticketsupportteam"), ("GET", "/{id}")}})
    assert [c["reason"] for c in res["catches"]] == ["no_producer_impl"]
    assert routes_agree("GET", "/api/NationalDayOffer/current", "GET", "/current")


# ── 5. CONTRACT_INVALID maps idx-bound parties to todo_ids ────────────────
def test_contract_invalid_replans_idx_bound_parties(monkeypatch):
    import v2.spec as _spec
    c = {"id": "c1", "type": "http_api", "version": 3, "status": "locked",
         "endpoint": {"method": "POST", "path": "/x"},
         "producer": {"project_id": "be", "todo_idx": 0},
         "consumers": [{"project_id": "fe", "todo_idx": 1}]}
    monkeypatch.setattr(feedforward, "load_contracts_durable", lambda *a, **k: ([c], (None, "contracts")))
    monkeypatch.setattr(feedforward, "_persist", lambda *a, **k: None)
    monkeypatch.setattr(_spec, "list_todos_for_spec",
                        lambda sid: [{"id": "t_be", "order_idx": 0}, {"id": "t_fe", "order_idx": 1}])
    replanned: dict = {}
    monkeypatch.setattr(contract_invalid, "_replan_affected",
                        lambda ids: replanned.setdefault("ids", list(ids)))
    out = contract_invalid.handle(session={}, spec={"id": "s1"},
                                  invalids=[{"contract_id": "c1", "reason": "impossible"}],
                                  pid="be", tidx=0, tid="")
    assert out["relocked"] == ["c1"]
    assert replanned["ids"] == ["t_fe"]          # the OTHER party, resolved via todo_idx
    assert out["affected"] == ["t_fe"]           # the current todo (idx 0 → t_be) excluded


def test_contract_invalid_logs_when_no_party_resolves(monkeypatch):
    import v2.spec as _spec
    c = {"id": "c1", "type": "http_api", "version": 1, "status": "locked",
         "endpoint": {"method": "POST", "path": "/x"},
         "producer": {"project_id": "be", "todo_idx": 0},
         "consumers": [{"project_id": "fe", "todo_idx": 1}]}
    monkeypatch.setattr(feedforward, "load_contracts_durable", lambda *a, **k: ([c], None))
    monkeypatch.setattr(feedforward, "_persist", lambda *a, **k: None)
    monkeypatch.setattr(_spec, "list_todos_for_spec", lambda sid: [])
    monkeypatch.setattr(contract_invalid, "_replan_affected", lambda ids: list(ids))
    warned: list = []
    monkeypatch.setattr(contract_invalid._log, "warning", lambda ev, **kw: warned.append(ev))
    out = contract_invalid.handle(session={"data": {}}, spec={"id": "s1"},
                                  invalids=[{"contract_id": "c1", "reason": "r"}], pid="be", tidx=0)
    assert out["relocked"] == ["c1"] and out["affected"] == []
    assert "contract_invalid_no_affected_despite_parties" in warned
    # the session's v2 todo_ids list is the fallback map
    m = contract_invalid._todo_ids_by_idx({"data": {"todo_pipeline_v2": {"todo_ids": ["a", "b"]}}}, {})
    assert m == {0: "a", 1: "b"}


# ── 6. multi-project todos evaluate PER PROJECT SCOPE ─────────────────────
_XC = {"id": "ndo", "type": "http_api", "status": "locked",
       "endpoint": {"method": "GET", "path": "/api/national-day-offer/current"},
       "producer": {"project_id": "proj_api", "todo_idx": 0},
       "consumers": [{"project_id": "proj_panel", "todo_idx": 0}]}
_TR = {"ok": True, "milestones": [
    {"project_id": "proj_api", "todo_idx": 0, "diff_per_file": {"C.cs": "+x"}},
    {"project_id": "proj_panel", "todo_idx": 0, "diff_per_file": {"s.ts": "+y"}},
]}
_PROJS = {"proj_api": {"settings": {"languages": ["csharp"]}},
          "proj_panel": {"settings": {"languages": ["typescript"]}}}


def test_project_scopes_split_a_multi_project_todo():
    sc = scopes.project_scopes(_TR)
    assert [p for p, _ in sc] == ["proj_api", "proj_panel"]
    assert sc[1][1] == {"s.ts": "+y"}
    assert scopes.project_scopes({"milestones": [{"project_id": "a", "diff_per_file": {}}]}) == []
    assert scopes.role_in_scope(_XC, "proj_panel", 0, "", True) == "consumer"
    assert scopes.role_in_scope(_XC, "proj_api", 0, "", True) == "producer"
    # single-project todo: exactly the reviewed rule (project not re-checked)
    assert scopes.party_in_scope({"todo_id": "t1", "project_id": "other"}, "p", 0, "t1", False)
    assert not scopes.party_in_scope({"todo_id": "t1", "project_id": "other"}, "p", 0, "t1", True)


def test_route_lock_judges_each_project_on_its_own_diff(monkeypatch):
    from v2.contracts import registry
    # BOTH sides drifted, each in its own project's diff
    monkeypatch.setattr(registry, "producer_facts_for_diff",
                        lambda diff, project=None, spec_id="": [_Fact("GET", "/api/national-day-offer/curent")]
                        if "C.cs" in diff else [])
    monkeypatch.setattr(registry, "consumer_facts_for_diff",
                        lambda diff, project=None, spec_id="": [_Fact("GET", "/api/national-day-offer/currnt")]
                        if "s.ts" in diff else [])
    session = {"id": "s", "tenant_id": "t", "data": {"spec": {"contracts": [_XC]}}}
    vs = route_lock.find_violations(session, {"data": {"order_idx": 0}}, _TR, _PROJS)
    # each party is judged on ITS project's diff (pre-fix: ONE identity — the
    # last milestone's project — so the other project's party never matched)
    assert sorted((v["role"], v["project_id"]) for v in vs) == [
        ("consumer", "proj_panel"), ("producer", "proj_api")]
    assert {v["emitted"][0] for v in vs} == {"GET /api/national-day-offer/curent",
                                             "GET /api/national-day-offer/currnt"}


def test_feedforward_repins_from_the_producer_projects_facts_only(monkeypatch):
    from v2.contracts import registry
    monkeypatch.setattr(feedforward, "enabled", lambda *a, **k: True)
    monkeypatch.setattr(feedforward, "_persist", lambda *a, **k: None)
    monkeypatch.setattr(registry, "producer_facts_for_diff",
                        lambda diff, project=None, spec_id="": [_Fact("GET", "/api/national-day-offer/live")]
                        if "C.cs" in diff else [_Fact("POST", "/panel/garbage")])
    c = {**_XC, "endpoint": {"method": "GET", "path": "/api/national-day-offer/current"}}
    session = {"id": "s", "tenant_id": "t", "data": {"spec": {"contracts": [c]}}}
    out = feedforward.reconcile_after_producer(session=session, spec={"id": "sp"},
                                               todo={"data": {"order_idx": 0}},
                                               todo_result=_TR, projects=_PROJS)
    assert out and out["reconciled"][0]["to"]["path"] == "/api/national-day-offer/live"
    assert c["endpoint"]["path"] == "/api/national-day-offer/live"   # never /panel/garbage


def test_consumer_lock_scans_the_consumer_projects_diff(monkeypatch):
    from v2.contracts import registry

    class _A:
        def extract_consumer_facts(self, sub):
            return [_Fact("GET", "/api/national-day-offer/current")] if "s.ts" in sub else []

    monkeypatch.setattr(registry, "adapters_for_files", lambda files: [(_A(), list(files))])
    c = dict(_XC)
    monkeypatch.setattr(feedforward, "load_contracts_durable", lambda *a, **k: ([c], (None, "contracts")))
    monkeypatch.setattr(feedforward, "_persist", lambda *a, **k: None)
    locked = lock_semantics.mark_consumer_locks(session={"id": "s"}, spec={"id": "sp"},
                                                todo={"data": {"order_idx": 0}},
                                                todo_result=_TR, projects=_PROJS)
    assert locked == ["ndo"] and c.get("consumer_locked") is True


# ── 7. serial path: rejection ≠ shipped; directive whole; conversation drop ─
def test_gate_rejection_never_reads_as_shipped():
    assert contract_redo.is_gate_rejection("CONTRACT_ROUTE_LOCK_VIOLATION — your code used ...")
    assert contract_redo.is_gate_rejection("CONTRACT_PRODUCER_MISSING — you are the PRODUCER")
    assert contract_redo.is_gate_rejection("real error\n\nCONTRACT_ESCALATED — the contract(s) ...")
    assert contract_redo.is_gate_rejection("contradicted_no_change: customer said broken")
    assert contract_redo.is_gate_rejection("VERBATIM_SPEC_VIOLATION: the delivered code renamed")
    assert not contract_redo.is_gate_rejection("EXECUTOR_ZERO_FILE_CHANGE: produced 0 files")
    assert contract_redo.shipped_reconcile_allowed({"ok": False, "error": "git push failed"})
    assert not contract_redo.shipped_reconcile_allowed({"ok": True, "error": ""})
    assert not contract_redo.shipped_reconcile_allowed(
        {"ok": False, "error": "CONTRACT_ROUTE_LOCK_VIOLATION — ...",
         "milestones": [{"ok": True, "commit_sha": "abc", "milestone_id": "m1"}]})


def test_serial_retry_feedback_carries_the_directive_whole():
    # Re-pinned (resumed item d): the serial path now builds its retry text
    # through the DAG driver's `_retry_feedback` (whole directive on a redo,
    # root-cause-targeted otherwise) — `serial_retry_feedback` is gone.
    from v2.orchestration import spec_pipeline_v2 as sp
    directive = "CONTRACT_PRODUCER_MISSING — build it\n- BUILD: GET " + "/very/long/path" * 40
    fb = sp._retry_feedback(2, directive)
    assert fb.startswith("CONTRACT REDO") and directive in fb
    assert not hasattr(contract_redo, "serial_retry_feedback")
    assert sp._retry_feedback(2, "boom").startswith("AUTO-RETRY")


def test_serial_conversation_drop_only_on_contract_redo(tmp_path):
    ws = tmp_path / "ws"
    (ws / ".git").mkdir(parents=True)
    conv = ws / ".git" / "_squadcode_conversation.json"
    conv.write_text("{}")
    pool = NS(is_enabled=lambda: True, workspace_path=lambda sid, pid: str(ws))
    assert contract_redo.drop_conversations_for_redo(
        prev_error="0 file changes", spec_id="s", project_ids=["p"], ws_pool=pool) == []
    assert conv.exists()
    assert contract_redo.drop_conversations_for_redo(
        prev_error="CONTRACT_ROUTE_LOCK_VIOLATION — x", spec_id="s", project_ids=["p"], ws_pool=pool) == [str(ws)]
    assert not conv.exists()


def test_serial_completion_handler_is_wired_to_the_helpers():
    from v2.orchestration import spec_pipeline_v2 as sp
    src = inspect.getsource(sp._after_todo_pipeline_result_v2)
    assert "_cr.shipped_reconcile_allowed(todo_result)" in src
    assert "if not todo_result.get(\"ok\"):\n        from v2.agents.shipped_milestone_reconcile" not in src
    assert "_retry_feedback(cur_attempts + 1, _retry_err)" in src   # re-pinned (item d): DAG's _retry_feedback, not a serial fork
    assert "_cr.drop_conversations_for_redo(" in src


# ── 8. one structured outcome event per gate pass ─────────────────────────
def test_feedforward_disabled_records_an_outcome(outcomes, monkeypatch):
    monkeypatch.setattr(feedforward, "enabled", lambda *a, **k: False)
    assert feedforward.reconcile_after_producer(session={"id": "s"}, spec={"id": "sp"}, todo={},
                                                todo_result={"ok": True}, projects={}) is None
    assert outcomes == [("feedforward", "disabled")]


def test_every_gate_records_its_early_out(outcomes, monkeypatch):
    monkeypatch.setattr(feedforward, "load_contracts_durable", lambda *a, **k: ([], None))
    monkeypatch.setattr(route_lock, "enabled", lambda *a, **k: True)
    route_lock.enforce(session={}, todo={}, todo_result={"ok": False}, attempt_no=1, projects={})
    route_lock.enforce(session={}, todo={}, todo_result={"ok": True}, attempt_no=1, projects={})
    producer_completeness.enforce(session={}, todo={}, todo_result={"ok": True}, projects={})
    lock_semantics.mark_consumer_locks(session={}, spec={}, todo={}, todo_result={"ok": True}, projects={})
    assert outcomes == [
        ("route_lock", "todo_not_ok"),
        ("route_lock", "no_contracts"), ("route_lock", "ok"),
        ("producer_completeness", "no_contracts"),
        ("lock_semantics", "no_contracts"),
    ]


def test_outcome_vocabulary_and_redo(outcomes, monkeypatch):
    monkeypatch.setattr(route_lock, "enabled", lambda *a, **k: True)
    monkeypatch.setattr(route_lock, "find_violations", lambda *a, **k: [
        {"role": "producer", "contract_id": "c", "canonical": {"method": "GET", "path": "/x"}, "emitted": ["GET /y"]}])
    assert route_lock.enforce(session={}, todo={}, todo_result={"ok": True}, attempt_no=1, projects={})
    assert route_lock.enforce(session={}, todo={}, todo_result={"ok": True}, attempt_no=3, projects={}) is None
    assert outcomes == [("route_lock", "redo"), ("route_lock", "budget_exhausted")]
    for _layer, oc in outcomes:
        assert oc in outcome.OUTCOMES
    assert outcome.EVENT == "contract_enforcement_outcome"
    for mod in (route_lock, feedforward, lock_semantics, producer_completeness):
        assert "_outcome.record(" in inspect.getsource(mod)


# ── 9. double prefix ──────────────────────────────────────────────────────
def test_consumer_law_line_forbids_repeating_the_base_segment():
    c = Contract.from_dict({"id": "ndo", "type": "http_api",
                            "endpoint": {"method": "GET", "path": "/api/national-day-offer/current"},
                            "producer": {"project_id": "a", "todo_idx": 0},
                            "consumers": [{"project_id": "b", "todo_idx": 1}]})
    d = compiler.compile_endpoint_directive(c)
    assert "If the client's base URL already ends with a segment of this path" in d
    assert "do not repeat it" in d
    assert "/api/national-day-offer/current" in compiler.contract_law_block(c, "consumer")


def _ts(body: str) -> dict:
    return {"src/a.service.ts": "+++ b/src/a.service.ts\n@@ -1,1 +1,3 @@\n"
            + "\n".join("+" + ln for ln in body.splitlines())}


def test_ts_marks_api_literal_under_api_url_head_as_double_prefix_suspect():
    facts = typescript.extract_consumer_facts(_ts(
        "this.http.get(this.apiUrl + '/api/settings/x');\n"
        "this.http.post(`${environment.apiUrl}/api/offers/current`, body);\n"
        "this.http.get('/api/plain');\n"
        "this.http.get(`${this.base}/v1/offers`);\n"))
    by_url = {f.url: f for f in facts}
    assert by_url["/api/settings/x"].double_prefix_suspect is True
    assert by_url["/api/offers/current"].double_prefix_suspect is True
    assert by_url["/api/plain"].double_prefix_suspect is False
    assert by_url["/v1/offers"].double_prefix_suspect is False
    assert typescript.ExtractedHttpFact("consumer", "GET", "/x").double_prefix_suspect is False


def test_route_lock_logs_double_prefix_suspects(monkeypatch):
    warned: list = []
    monkeypatch.setattr(route_lock._log, "warning", lambda ev, **kw: warned.append((ev, kw)))
    route_lock._log_double_prefix_suspects("proj_panel", [
        _Fact("GET", "/api/settings/x", double_prefix_suspect=True),
        _Fact("GET", "/v1/ok", double_prefix_suspect=False), _Fact("GET", "/legacy")])
    assert warned == [("contract_route_lock_double_prefix_suspect",
                       {"pid": "proj_panel", "calls": ["GET /api/settings/x"]})]
    assert "_log_double_prefix_suspects(pid_s, cons_facts)" in inspect.getsource(route_lock.find_violations)


def test_no_new_prints_in_touched_modules():
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for rel in ("v2/contracts/outcome.py", "v2/contracts/scopes.py", "v2/contracts/route_lock.py",
                "v2/contracts/feedforward.py", "v2/contracts/lock_semantics.py",
                "v2/contracts/producer_completeness.py", "v2/contracts/contract_invalid.py",
                "v2/orchestration/contract_redo.py"):
        with open(os.path.join(here, rel)) as fh:
            assert "print(" not in fh.read(), rel


# ── (a) shared agreement rule in the treaty verifier; param-only dropped ──
def test_registry_routes_agree_is_the_shared_rule():
    from v2.contracts.resolve import routes_agree as shared
    cases = [
        ("GET", "/{id}", "GET", "/api/x/{id}"),                         # all-param suffix: refused
        ("GET", "/current", "GET", "/api/NationalDayOffer/current"),   # prefix-lost: agrees
        ("GET", "/api/v{version:apiVersion}/x", "GET", "/api/v1.0/x"),  # version template
        ("POST", "/a/b", "GET", "/a/b"),                                # method differs
    ]
    for m1, p1, m2, p2 in cases:
        assert contract_registry._routes_agree(m1, p1, m2, p2) == shared(m1, p1, m2, p2), (m1, p1, m2, p2)
    assert contract_registry._routes_agree("GET", "/{id}", "GET", "/api/x/{id}") is False


def _treaty_contract():
    return {"id": "c", "type": "http_api", "status": "locked", "transport": "http",
            "endpoint": {"method": "GET", "path": "/api/NationalDayOffer/{id}"},
            "producer": {"project_id": "api", "todo_idx": 0},
            "consumers": [{"project_id": "web", "todo_idx": 1}]}


def _treaty_verify(monkeypatch, prod_facts, cons_facts):
    cr = contract_registry
    monkeypatch.setattr(cr, "is_cross_project_http", lambda c: True)
    monkeypatch.setattr(cr, "find_producers_for_endpoint", lambda *a, **k: [])
    monkeypatch.setattr(cr, "_producer_facts_from_diff", lambda d, p=None: list(prod_facts))
    monkeypatch.setattr(cr, "_cons_facts_from_diff", lambda d, p=None: list(cons_facts))
    return cr.verify_endpoints_against_treaty(
        tenant_id="t", contracts=[_treaty_contract()],
        todo_diffs={0: {"A.cs": "+x"}, 1: {"a.ts": "+y"}},
        todo_projects={0: {"id": "api", "settings": {}}, 1: {"id": "web", "settings": {}}})


def test_treaty_verify_all_param_only_is_unverifiable_never_conformance(monkeypatch):
    # producer `/{id}` (class [Route] outside the hunk) + consumer `${base}/${id}`
    res = _treaty_verify(monkeypatch, [_Fact("GET", "/{id}")], [_Fact("GET", "${base}/${id}")])
    by_side = {d["side"]: d for d in res["drift"]}
    assert set(by_side) == {"producer", "consumer"}
    for d in by_side.values():
        assert d["reason"] == "unverifiable" and d["unverifiable"] is True
        assert d["param_only"] is True and d["no_facts"] is False   # P1.5-skipped, stays residual
    assert not any(d["reason"] == "wrong_endpoint" for d in res["drift"])


def test_treaty_verify_drops_param_only_facts_before_judging(monkeypatch):
    # A param-only sibling fact next to the real call must neither hide a
    # conforming call nor be judged itself.
    res = _treaty_verify(
        monkeypatch,
        [_Fact("GET", "/{id}"), _Fact("GET", "/api/NationalDayOffer/{id}")],
        [_Fact("GET", "${base}/${id}"), _Fact("GET", "/api/NationalDayOffer/{id}")])
    assert res["drift"] == [] and res["checked"] == 2
    # ...and a param-only PRODUCER concrete route never feeds the diff-vs-diff net
    res = _treaty_verify(
        monkeypatch, [_Fact("GET", "/{id}")], [_Fact("GET", "/api/NationalDayOffer/{id}")])
    assert not [d for d in res["drift"] if d["side"] == "consumer"]


# ── (b) version segments: dotted + bare template ─────────────────────────
def test_segs_match_dotted_versions_and_bare_param_template():
    from v2.contracts.resolve import _segs_match, paths_agree
    assert _segs_match("v{p}", "v1.0") and _segs_match("v1.0", "v{p}")
    assert _segs_match("{p}", "v1") and _segs_match("v2.1.3", "{p}")
    assert not _segs_match("{p}", "users") and not _segs_match("v{p}", "version1")
    assert routes_agree("GET", "/api/v{version:apiVersion}/offers", "GET", "/api/v1.0/offers")
    assert routes_agree("GET", "/api/{version}/offers", "GET", "/api/v1/offers")
    assert not routes_agree("GET", "/api/{p}/offers", "GET", "/api/users/offers")
    assert paths_agree("/v1.0/offers", "/api/v{version}/offers")   # prefix-lost + dotted


# ── (c) coherence directives are redos; the DAG drop reads the todo error ─
def test_is_contract_redo_knows_the_coherence_markers():
    assert contract_redo.is_contract_redo("ROUTE_COHERENCE_VIOLATION — you RENAMED/REMOVED a backend route")
    assert contract_redo.is_contract_redo("SELECTOR_COHERENCE_VIOLATION — you changed a default")
    assert contract_redo.is_contract_redo("CONTRACT_ROUTE_LOCK_VIOLATION — x")
    assert not contract_redo.is_contract_redo("git push failed")
    fb = contract_redo.contract_redo_feedback("SELECTOR_COHERENCE_VIOLATION — wire the branch")
    assert fb.startswith("CONTRACT REDO") and "coherence rule" in fb and "wire the branch" in fb
    assert contract_redo.is_gate_rejection("ROUTE_COHERENCE_VIOLATION — x")   # never flipped 'complete'
    from v2.orchestration import spec_pipeline_v2 as sp
    assert sp._retry_feedback(2, "ROUTE_COHERENCE_VIOLATION — restore it").startswith("CONTRACT REDO")


def test_conversation_drop_reads_the_todo_level_error():
    cr = contract_redo
    assert cr.wants_conversation_drop({"error": "CONTRACT_ROUTE_LOCK_VIOLATION — x", "milestones": [{"error": ""}]})
    assert cr.wants_conversation_drop({"error": "SELECTOR_COHERENCE_VIOLATION — x", "milestones": []})
    assert cr.wants_conversation_drop({"error": "", "milestones": [{"error": "execution produced 0 files"}]})
    assert cr.wants_conversation_drop({"error": "", "milestones": [{"error": "contract_violation (legacy)"}]})
    assert not cr.wants_conversation_drop({"error": "git push failed", "milestones": [{"error": "timeout"}]})
    assert not cr.wants_conversation_drop({})
    from v2.orchestration import spec_pipeline_v2 as sp
    src = inspect.getsource(sp._run_one_todo_parallel_v2)
    assert "_cr.wants_conversation_drop(todo_result)" in src
    assert 'for _ms in (result.get("milestones") or [])' not in src


# ── (d) serial retry: whole directive, never clipped; every milestone re-plans ─
def test_serial_retry_keeps_the_directive_whole_and_replans_every_milestone():
    from v2.orchestration import spec_pipeline_v2 as sp
    src = inspect.getsource(sp._after_todo_pipeline_result_v2)
    assert "retry_feedback = _retry_feedback(cur_attempts + 1, _retry_err)" in src
    # the contract-redo branch comes FIRST so the verbatim / 0-file / plan_verify
    # overrides below can never clip the directive
    i_guard = src.index("if _cr.is_contract_redo(_retry_err):")
    i_verbatim = src.index('elif "verbatim_spec_violation" in _retry_err.lower():')
    assert i_guard < i_verbatim
    assert '_cr.mark_contract_redo_replan(m.get("id") or "", todo_result.get("error"))' in src
    assert '+ " — try a different approach."' not in src   # the generic serial fork is gone


def test_mark_contract_redo_replan_only_on_a_redo(monkeypatch):
    calls = []
    import db as _db
    class _Cur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params): calls.append((sql, params))
    monkeypatch.setattr(_db, "get_cursor", lambda: _Cur())
    assert contract_redo.mark_contract_redo_replan("m1", "ROUTE_COHERENCE_VIOLATION — x") is True
    assert calls and "plan_error" in calls[0][1][0]
    assert contract_redo.mark_contract_redo_replan("m1", "git push failed") is False
    assert len(calls) == 1


# ── (e) a pipeline directive is injected as BINDING, not customer feedback ─
def test_feedback_section_binding_for_directives_customer_otherwise():
    for fb in ("CONTRACT REDO — the previous attempt ...", "AUTO-RETRY — the previous attempt FAILED.", "  AUTO-RETRY x"):
        lines = contract_redo.feedback_section(fb)
        assert lines[0] == "## Corrective directive from the previous attempt (binding)"
        assert lines[1] == fb
        assert "DISCARDED" in lines[3] and "IN FULL" in lines[3]
        assert "on top of your previous work" not in "\n".join(lines)
    lines = contract_redo.feedback_section("please make the button red")
    assert lines[0] == "## Revision feedback from customer"
    assert "on top of your previous work on this branch" in lines[3]


def test_serial_executor_prompt_uses_feedback_section():
    from v2.orchestration import spec_pipeline as sp1
    src = inspect.getsource(sp1._run_one_serial_todo_inner)
    assert "_credo.feedback_section(feedback)" in src
    assert '"## Revision feedback from customer"' not in src
    assert sp1._credo is contract_redo
