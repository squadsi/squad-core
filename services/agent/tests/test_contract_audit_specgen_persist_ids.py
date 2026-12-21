"""Contract enforcement audit (2026-09-06), group `specgen-persist-ids` (PR 461).

Five spec-gen → persist → execution gaps, each pinned here:

  1. `parsed["dag"]` and the degraded-spec marker are persisted into
     `specs.analysis` (both orchestrator analysis_blob sites) and the DAG
     driver reads them back row-first / analysis-second, so a multi-project
     spec without contracts SERIALIZES and explicit dag edges reach the DAG.
  2. `persist_spec_bundle` stamps the stable `todo_id` onto every contract
     party from the created rows' `order_idx` and re-writes specs.contracts;
     every matcher prefers `todo_id`; `_todo_identity` reads the top-level
     `order_idx` column before the loop index.
  3. `_strip_unsolicited_test_todos` and the other spec_generator helpers
     read the hardened todo shape (data.title / data.todo_type /
     project_ids + data.edit_project_ids), and re-validating a hardened spec
     keeps title + todo_type.
  4. `multi_project_requires_contracts` no longer short-circuits the dag
     range/cycle checks (the fast-path degrade ships on that sole reason).
  5. `repair._drop_todos_and_rebind` rebinds `dag[]` and `coverage[]`
     addressees through the same old→new map as the contract parties.
"""
from __future__ import annotations

import contextlib
import inspect
import json
import pathlib

import pytest

from v2 import dag_builder
from v2.agents import spec_generator as sg
from v2.contracts import feedforward, persist_ids, rebind, route_lock
from v2.orchestration import planner_park
from v2.validators import repair

pytestmark = pytest.mark.unit

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_ORCH_SRC = (_ROOT / "v2/orchestration/spec_orchestrator.py").read_text()
_PIPE_SRC = (_ROOT / "v2/orchestration/spec_pipeline_v2.py").read_text()
_SG_SRC = (_ROOT / "v2/agents/spec_generator.py").read_text()


# ── 1. dag[] + degraded marker: persisted, read back, honoured by the DAG ──

def test_analysis_extras_carries_dag_and_degraded_marker():
    out = persist_ids.analysis_extras({
        "dag": [{"prerequisite": 0, "dependent": 1, "reason": "migration first"}, "junk"],
        "contracts_degraded": True,
    })
    assert out == {"dag": [{"prerequisite": 0, "dependent": 1, "reason": "migration first"}],
                   "contracts_inferred": "forced_serial"}
    # an explicit marker wins; no marker + not degraded → ""
    assert persist_ids.analysis_extras({"contracts_inferred": "forced_serial"})["contracts_inferred"] == "forced_serial"
    assert persist_ids.analysis_extras({"todos": []}) == {"dag": [], "contracts_inferred": ""}
    assert persist_ids.analysis_extras(None) == {"dag": [], "contracts_inferred": ""}


def test_both_orchestrator_analysis_blob_sites_persist_the_extras():
    """Both persist_spec_bundle call sites (the job path and the repair/ship
    path) build an analysis_blob; each must spread the extras in."""
    assert _ORCH_SRC.count("**_analysis_extras(parsed)") == 3   # job path + repair/ship path + revise path
    assert _ORCH_SRC.count("analysis_blob = {") == 2
    # …and the FOURTH persist site (the spec-first path) folds them in through
    # the shared helper — it used to pass per_project_analysis alone, so a
    # degraded multi-project spec lost its ordering entirely (2026-09-07 hunt)
    assert "analysis=_analysis_with_extras(parsed)" in _ORCH_SRC
    from v2.contracts.persist_ids import analysis_with_extras
    out = analysis_with_extras({"per_project_analysis": {"p": {"x": 1}},
                                "dag": [{"prerequisite": 0, "dependent": 1}],
                                "contracts_degraded": True})
    assert out["p"] == {"x": 1}
    assert out["dag"] == [{"prerequisite": 0, "dependent": 1}]
    assert out["contracts_inferred"] == "forced_serial"


def test_dag_inputs_reads_row_first_then_analysis():
    row = {"contracts": [{"id": "c"}],
           "analysis": {"dag": [{"prerequisite": 0, "dependent": 1}],
                        "contracts_inferred": "forced_serial"}}
    assert persist_ids.dag_inputs(row) == (
        [{"id": "c"}], [{"prerequisite": 0, "dependent": 1}], "forced_serial")
    # a session-shaped spec that still carries the keys at the top level wins
    top = {"dag": [{"prerequisite": 1, "dependent": 0}], "contracts_inferred": "x",
           "analysis": {"dag": [{"prerequisite": 0, "dependent": 1}], "contracts_inferred": "forced_serial"}}
    assert persist_ids.dag_inputs(top) == ([], [{"prerequisite": 1, "dependent": 0}], "x")
    # analysis as a JSON string (session copies) still decodes
    js = {"analysis": json.dumps({"dag": [{"prerequisite": 0, "dependent": 2}], "contracts_inferred": "forced_serial"})}
    assert persist_ids.dag_inputs(js) == ([], [{"prerequisite": 0, "dependent": 2}], "forced_serial")
    # a bare DB row (no analysis keys) → empty, never None
    assert persist_ids.dag_inputs({"id": "spec_x", "contracts": None, "analysis": {}}) == ([], [], "")
    assert persist_ids.dag_inputs(None) == ([], [], "")


def test_pipeline_dag_driver_uses_dag_inputs():
    """The old reads were `(spec or {}).get("dag")` / `.get("contracts_inferred")`
    on the DB row — keys the specs table never had."""
    assert "_spec_contracts, _spec_dag_deps, _contracts_inferred = _dag_inputs(spec)" in _PIPE_SRC
    assert '(spec or {}).get("dag")' not in _PIPE_SRC
    assert '(spec or {}).get("contracts_inferred")' not in _PIPE_SRC


def _todos(n):
    return [{"id": f"t{i}", "order_idx": i, "description": f"todo {i}",
             "project_ids": ["pa" if i % 2 == 0 else "pb"],
             "data": {"title": f"T{i}", "edit_project_ids": ["pa" if i % 2 == 0 else "pb"],
                      "depends_on_todos": [], "touches_files_glob": []}}
            for i in range(n)]


def test_forced_serial_from_persisted_marker_serializes_cross_project_todos():
    todos = _todos(3)
    contracts, deps, inferred = persist_ids.dag_inputs(
        {"contracts": [], "analysis": persist_ids.analysis_extras({"contracts_degraded": True})})
    res = dag_builder.compute_layers(todos, use_file_overlap=False, contracts=contracts,
                                     explicit_deps=deps, contracts_inferred=inferred)
    assert res.ok and [list(L.node_ids) for L in res.layers] == [[0], [1], [2]]
    # and WITHOUT the marker the same spec would have run in parallel
    par = dag_builder.compute_layers(todos, use_file_overlap=False, contracts=[], explicit_deps=[], contracts_inferred="")
    assert par.max_parallelism == 3


def test_explicit_dag_edges_from_analysis_reach_the_dag():
    todos = _todos(2)
    _, deps, inferred = persist_ids.dag_inputs(
        {"analysis": persist_ids.analysis_extras({"dag": [{"prerequisite": 1, "dependent": 0}]})})
    res = dag_builder.compute_layers(todos, use_file_overlap=False, contracts=[],
                                     explicit_deps=deps, contracts_inferred=inferred)
    assert res.ok and [list(L.node_ids) for L in res.layers] == [[1], [0]]


# ── 2. stable todo_id stamped at persist time; matchers prefer it ─────────

_CONTRACTS = [{
    "id": "offer_current", "type": "http_api", "status": "locked",
    "endpoint": {"method": "GET", "path": "/v1/offer/current"},
    "producer": {"project_id": "pb", "todo_idx": 1},
    "consumers": [{"project_id": "pa", "todo_idx": 0}],
}]


def test_idx_to_todo_id_keys_on_order_idx_not_position():
    rows = [{"id": "todo_b", "order_idx": 1}, {"id": "todo_a", "order_idx": 0}, {"id": "", "order_idx": 2}, "junk"]
    assert persist_ids.idx_to_todo_id(rows) == {1: "todo_b", 0: "todo_a"}


def test_stamp_contract_todo_ids_stamps_every_party():
    stamped, changed = persist_ids.stamp_contract_todo_ids(
        _CONTRACTS, [{"id": "todo_a", "order_idx": 0}, {"id": "todo_b", "order_idx": 1}])
    assert changed
    assert stamped[0]["producer"]["todo_id"] == "todo_b"
    assert stamped[0]["consumers"][0]["todo_id"] == "todo_a"
    assert "todo_id" not in _CONTRACTS[0]["producer"], "pure — input never mutated"
    # nothing to stamp → unchanged, no update
    assert persist_ids.stamp_contract_todo_ids([], [{"id": "x", "order_idx": 0}]) == ([], False)
    assert persist_ids.stamp_contract_todo_ids(_CONTRACTS, []) == (_CONTRACTS, False)


def test_persist_spec_bundle_rewrites_contracts_with_todo_ids(monkeypatch):
    import v2.spec as vs

    calls: dict = {}

    @contextlib.contextmanager
    def _cur():
        class _C:
            def execute(self, *a, **k): pass
            def fetchall(self): return []
            def fetchone(self): return None
        yield _C()

    monkeypatch.setattr(vs.db, "get_cursor", _cur)
    monkeypatch.setattr(vs, "create_spec", lambda **kw: {"id": "spec_1", "contracts": kw["contracts"], "analysis": kw["analysis"]})
    monkeypatch.setattr(vs, "create_todos_bulk", lambda spec_id, todos: [
        {"id": "todo_a", "spec_id": spec_id, "order_idx": 0},
        {"id": "todo_b", "spec_id": spec_id, "order_idx": 1},
    ])

    def _update(spec_id, **kw):
        calls["update"] = (spec_id, kw)
        return {"id": spec_id, **kw}
    monkeypatch.setattr(vs, "update_spec", _update)

    bundle = vs.persist_spec_bundle(
        session_id="s", user_message="m", analysis={"intent": "x"},
        todos=[{"description": "a"}, {"description": "b"}], contracts=_CONTRACTS)
    assert calls["update"][0] == "spec_1" and list(calls["update"][1]) == ["contracts"]
    stamped = calls["update"][1]["contracts"]
    assert stamped[0]["producer"]["todo_id"] == "todo_b"
    assert stamped[0]["consumers"][0]["todo_id"] == "todo_a"
    assert bundle["spec"]["contracts"] is stamped, "the returned spec carries the stamped column"
    assert 'from v2.contracts.persist_ids import' in inspect.getsource(vs.persist_spec_bundle)


def test_persist_spec_bundle_skips_update_without_contracts(monkeypatch):
    import v2.spec as vs

    @contextlib.contextmanager
    def _cur():
        class _C:
            def execute(self, *a, **k): pass
            def fetchall(self): return []
        yield _C()
    monkeypatch.setattr(vs.db, "get_cursor", _cur)
    monkeypatch.setattr(vs, "create_spec", lambda **kw: {"id": "spec_2", "contracts": []})
    monkeypatch.setattr(vs, "create_todos_bulk", lambda spec_id, todos: [{"id": "todo_a", "order_idx": 0}])
    monkeypatch.setattr(vs, "update_spec", lambda *a, **k: pytest.fail("no contracts → no UPDATE"))
    assert vs.persist_spec_bundle(session_id="s", user_message="m", todos=[{"description": "a"}])["spec"]["id"] == "spec_2"


def test_todo_identity_reads_top_level_order_idx_first():
    tr = {"milestones": [{"project_id": "pa", "todo_id": "todo_x", "todo_idx": 7}]}
    # top-level column beats data.order_idx, the loop index and the milestone
    assert feedforward._todo_identity({"order_idx": 3, "data": {"order_idx": 9}}, tr, todo_idx=0) == ("pa", 3, "todo_x")
    # legacy data.order_idx still honoured
    assert feedforward._todo_identity({"data": {"order_idx": 2}}, tr, todo_idx=0)[1] == 2
    # nothing on the todo → loop index → milestone
    assert feedforward._todo_identity({"data": {}}, tr, todo_idx=1)[1] == 1
    assert feedforward._todo_identity({}, tr)[1] == 7


def test_every_party_matcher_prefers_the_stable_todo_id():
    party = {"project_id": "pa", "todo_idx": 0, "todo_id": "todo_a"}
    # same (project, idx) but a different stable id → NOT a match (id wins)
    assert not feedforward._party_matches(party, "pa", 0, "todo_z")
    assert feedforward._party_matches(party, "pb", 5, "todo_a")
    # no id on one side → positional fallback
    assert feedforward._party_matches({"project_id": "pa", "todo_idx": 0}, "pa", 0, "todo_a")
    c = {"producer": party, "consumers": [{"project_id": "pb", "todo_idx": 1, "todo_id": "todo_b"}]}
    assert planner_park.contract_is_party(c, project_id="zz", todo_idx=None, todo_id="todo_b")
    assert not planner_park.contract_is_party(c, project_id="pa", todo_idx=0, todo_id="todo_q")
    assert route_lock._is_producer is feedforward._is_producer
    assert route_lock._party_matches is feedforward._party_matches
    assert "_party_matches(" in inspect.getsource(planner_park.contract_is_party)
    assert planner_park.contract_todo_idx(None, {"order_idx": 4, "data": {"order_idx": 0}}) == 4


# ── 3. spec_generator helpers read the hardened shape ─────────────────────

_HARDENED = [
    {"description": "Add the endpoint", "project_ids": ["pb"],
     "data": {"title": "Backend endpoint", "todo_type": "code_change", "edit_project_ids": ["pb"]}},
    {"description": "Full regression test of Apple Pay", "project_ids": ["pa"],
     "data": {"title": "اختبار شامل لتدفق Apple Pay", "todo_type": "verification", "edit_project_ids": ["pa"]}},
]


def test_strip_unsolicited_test_todos_sees_hardened_todo_type():
    parsed = {"todos": [dict(t, data=dict(t["data"])) for t in _HARDENED]}
    assert sg._strip_unsolicited_test_todos(parsed, "add apple pay checkout") == 1
    assert [t["data"]["title"] for t in parsed["todos"]] == ["Backend endpoint"]
    # raw shape still works; an explicit test verb keeps them
    raw = {"todos": [{"title": "t", "description": "d", "todo_type": "test_update"}]}
    assert sg._strip_unsolicited_test_todos(raw, "please add tests for checkout") == 0
    assert sg._strip_unsolicited_test_todos(raw, "fix checkout") == 1


def test_distinct_edit_projects_and_reprompt_read_hardened_shape():
    parsed = {"todos": _HARDENED}
    assert sg._spec_distinct_edit_projects(parsed) == ["pb", "pa"]
    assert sg._multi_project_needs_contracts(parsed)
    prompt = sg._contracts_reprompt("base", parsed, ["pb", "pa"])
    assert "'Backend endpoint' → edits pb" in prompt
    # JSON-string ids (DB rows) still decode through the shared reader
    assert rebind.todo_edit_ids({"edit_project_ids": '["pa", "pb"]'}) == ["pa", "pb"]
    assert rebind.todo_field({"data": {"todo_type": "migration"}}, "todo_type") == "migration"
    assert rebind.todo_field({"title": "", "data": {"title": "x"}}, "title") == ""
    assert rebind.todo_field("junk", "title", None) is None


def test_implicit_forced_serial_fallback_and_multi_component_gate_use_the_helper():
    """Both blocks iterate hardened todos; the raw `edit_project_ids` key was
    dead there, so `contracts_inferred=forced_serial` was NEVER annotated."""
    assert "for pid in _todo_edit_ids(t):" in _SG_SRC
    assert 'for p in (t.get("edit_project_ids") or [])' not in _SG_SRC
    assert 'for pid in (t.get("edit_project_ids") or [])' not in _SG_SRC
    assert 'tt = str(_todo_field(t, "todo_type") or "")' in _SG_SRC
    # the hardening loop itself reads through the helpers (re-validation safe)
    src = inspect.getsource(sg._validate_spec_json)
    assert 'title = str(_todo_field(t, "title") or "")' in src
    assert "raw_edit = _todo_edit_ids(t)" in src
    assert src.count('_todo_field(t, "todo_type")') == 2


def _spec(dag=None, contracts=None):
    d = {
        "intent": "Add a current-offer endpoint and show it in the UI.",
        "todos": [
            {"title": "Backend endpoint", "description": "Add GET /v1/offer/current to OfferController.",
             "todo_type": "code_change", "edit_project_ids": ["pb"], "risk": "low"},
            {"title": "Frontend banner", "description": "Render OfferBanner from GET /v1/offer/current.",
             "todo_type": "code_change", "edit_project_ids": ["pa"], "risk": "low"},
        ],
        "scope_hint": "targeted",
    }
    if dag is not None:
        d["dag"] = dag
    if contracts is not None:
        d["contracts"] = contracts
    return d


def test_revalidating_a_hardened_spec_keeps_title_and_todo_type():
    d = _spec(contracts=[dict(_CONTRACTS[0], producer={"project_id": "pb", "todo_idx": 0},
                              consumers=[{"project_id": "pa", "todo_idx": 1}])])
    ok, why = sg._validate_spec_json(d, {"pa", "pb"})
    assert ok, why
    first = [(t["data"]["title"], t["data"]["todo_type"], t["project_ids"]) for t in d["todos"]]
    ok, why = sg._validate_spec_json(d, {"pa", "pb"})   # second pass on the HARDENED shape
    assert ok, why
    assert [(t["data"]["title"], t["data"]["todo_type"], t["project_ids"]) for t in d["todos"]] == first
    assert first[0][0] == "Backend endpoint" and first[1][1] == "code_change"


# ── 4. dag validation runs before the multi-project-requires-contracts return ──

def test_dag_range_error_beats_missing_contracts():
    ok, why = sg._validate_spec_json(_spec(dag=[{"prerequisite": 5, "dependent": 0}]), {"pa", "pb"})
    assert not ok and "dag[0].prerequisite=5 out of range" in why
    assert not sg._error_is_only_missing_contracts(why)


def test_dag_cycle_error_beats_missing_contracts():
    ok, why = sg._validate_spec_json(
        _spec(dag=[{"prerequisite": 0, "dependent": 1}, {"prerequisite": 1, "dependent": 0}]), {"pa", "pb"})
    assert not ok and "cycle" in why
    assert not sg._error_is_only_missing_contracts(why)


def test_valid_dag_still_yields_the_sole_missing_contracts_reason():
    d = _spec(dag=[{"prerequisite": 0, "dependent": 1}])
    ok, why = sg._validate_spec_json(d, {"pa", "pb"})
    assert not ok and why.startswith("multi_project_requires_contracts")
    assert sg._error_is_only_missing_contracts(why)
    assert d["dag"] == [{"prerequisite": 0, "dependent": 1}], "the validated dag survives the degrade"


def test_multi_project_return_is_positioned_after_the_dag_checks():
    src = inspect.getsource(sg._validate_spec_json)
    assert src.index("dag-cycle validator crashed") < src.index("multi_project_requires_contracts: spec touches")
    assert src.index("dag[{i}].prerequisite={dep.prerequisite} out of ") < src.index("multi_project_requires_contracts: spec touches")


# ── 5. repair drop rebinds dag[] + coverage[] through the same map ────────

def test_drop_todos_and_rebind_rebinds_dag_and_coverage():
    todos = [
        {"id": "t0", "description": "a", "data": {"title": "Title Zero"}},
        {"id": "t1", "description": "b", "data": {"title": "Title One"}},
        {"id": "t2", "description": "c", "data": {"title": "Title Two"}},
    ]
    spec = {
        "todos": todos,
        "contracts": [{"id": "c", "producer": {"project_id": "pb", "todo_idx": 0},
                       "consumers": [{"project_id": "pa", "todo_idx": 2}]}],
        "dag": [{"prerequisite": 0, "dependent": 1}, {"prerequisite": 1, "dependent": 2},
                {"prerequisite": 0, "dependent": 2, "reason": "seed"}],
        "coverage": [
            {"component": "A", "status": "missing", "addressed_by_todo_id": "t1"},
            {"component": "B", "status": "partial", "addressed_by_todo_id": "t2"},
            {"component": "C", "status": "missing", "addressed_by_todo_id": 2},
            {"component": "D", "status": "missing", "addressed_by_todo": "Title One"},
            {"component": "E", "status": "complete", "skip_reason": "exists"},
        ],
    }
    out = repair._drop_todos_and_rebind(spec, todos, {1})
    assert [t["id"] for t in out["todos"]] == ["t0", "t2"]
    assert out["contracts"][0]["consumers"][0]["todo_idx"] == 1
    assert out["dag"] == [{"prerequisite": 0, "dependent": 1, "reason": "seed"}]
    cov = {e["component"]: e for e in out["coverage"]}
    assert "addressed_by_todo_id" not in cov["A"], "named the DROPPED todo → cleared"
    assert cov["B"]["addressed_by_todo_id"] == "t2", "stable id of a survivor is untouched"
    assert cov["C"]["addressed_by_todo_id"] == 1, "positional reference remapped old→new"
    assert "addressed_by_todo" not in cov["D"]
    assert cov["E"] == {"component": "E", "status": "complete", "skip_reason": "exists"}
    # pure: the input spec is untouched
    assert spec["dag"][1] == {"prerequisite": 1, "dependent": 2}
    assert spec["coverage"][0]["addressed_by_todo_id"] == "t1"
    src = inspect.getsource(repair._drop_todos_and_rebind)
    # ONE old→new remap for contracts + dag (`rebind_after_compaction`), never a
    # second dag pass; coverage keeps its own rebinder
    assert "rebind_after_compaction(" in src and "rebind_dag_after_drop(" not in src
    assert "rebind_coverage_after_drop(" in src


def test_rebind_after_compaction_shares_the_dag_rebinder():
    d = {"contracts": [], "dag": [{"prerequisite": 1, "dependent": 2}, {"prerequisite": 0, "dependent": 1}]}
    rebind.rebind_after_compaction(d, [1, 2], 3)
    assert d["dag"] == [{"prerequisite": 0, "dependent": 1}]
    assert "rebind_dag_after_drop(" in inspect.getsource(rebind.rebind_after_compaction)
