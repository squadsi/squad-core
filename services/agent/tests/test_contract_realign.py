"""Consumer→contract auto-realign (P3-corrective, 2026-06-28).

Pins the pure planning + patching core of v2.contracts.realign: the
drift finder is conservative (only acts on an unambiguous method-drift or
a lone wrong call), the patch apply is deterministic (unique-substring or
no-op), and the orchestrator shadow-plans without writing / applies +
re-stages only when told to. The LLM + git are injected as callbacks, so
none of this touches a network or a repo.
"""
from __future__ import annotations

from types import SimpleNamespace

from v2.contracts import realign


def _fact(method, url, file_path="src/api.ts", snippet=None, line_no=1):
    return SimpleNamespace(
        method=method, url=url, file_path=file_path,
        raw_snippet=snippet if snippet is not None else f"{method} {url}",
        line_no=line_no,
    )


# ── find_drift ─────────────────────────────────────────────────────────
def test_find_drift_same_path_wrong_method():
    """The incident: contract GET /v1/filterCourses, consumer calls POST
    the same path → that POST fact is the unambiguous drift target."""
    facts = [_fact("POST", "/v1/filterCourses")]
    out = realign.find_drift("GET", "/v1/filterCourses", facts)
    assert out is facts[0]


def test_find_drift_exact_match_is_noop():
    """A correct call exists → nothing to realign."""
    facts = [_fact("GET", "/v1/filterCourses")]
    assert realign.find_drift("GET", "/v1/filterCourses", facts) is None


def test_find_drift_lone_related_wrong_call():
    """Exactly one consumer call to a RELATED path (EQUAL last segment) with
    the wrong method → the drift target. Re-pinned 2026-09-06
    (audit/refutations): the substring rule (`form` in `forms`, `filter` in
    `filters`) paired a contract with a correct DIFFERENT call and rewrote it
    in apply mode — relatedness now requires equal last segments."""
    facts = [_fact("POST", "/v1/api/forms")]
    out = realign.find_drift("GET", "/api/forms", facts)
    assert out is facts[0]
    assert realign.find_drift("GET", "/api/forms", [_fact("POST", "/api/form")]) is None


def test_find_drift_lone_unrelated_call_returns_none():
    """A single call to a totally unrelated endpoint must NOT be mistaken
    for the contract's drifted call — we never re-point an unrelated call."""
    facts = [_fact("POST", "/v1/auth/login")]
    assert realign.find_drift("GET", "/v1/filterCourses", facts) is None


def test_find_drift_ambiguous_same_path_returns_none():
    """Two calls to the same path with the wrong method → ambiguous, do
    not guess."""
    facts = [
        _fact("POST", "/v1/filterCourses", file_path="a.ts"),
        _fact("PUT", "/v1/filterCourses", file_path="b.ts"),
    ]
    assert realign.find_drift("GET", "/v1/filterCourses", facts) is None


def test_find_drift_multiple_unrelated_calls_returns_none():
    """No same-path drift and several calls → not a lone-call case, so no
    unambiguous target."""
    facts = [_fact("GET", "/v1/a"), _fact("GET", "/v1/b")]
    assert realign.find_drift("GET", "/v1/filterCourses", facts) is None


def test_find_drift_empty_and_bad_input():
    assert realign.find_drift("GET", "/v1/x", []) is None
    assert realign.find_drift("", "/v1/x", [_fact("GET", "/v1/x")]) is None
    assert realign.find_drift("GET", "", [_fact("GET", "/v1/x")]) is None


def test_find_drift_normalizes_host_and_trailing_slash():
    facts = [_fact("POST", "https://api.example.com/v1/filterCourses/")]
    out = realign.find_drift("GET", "/v1/filterCourses", facts)
    assert out is facts[0]


# ── realign_targets ────────────────────────────────────────────────────
class _Adapter:
    """Minimal adapter stub exposing extract_consumer_facts."""
    def __init__(self, facts):
        self._facts = facts

    def extract_consumer_facts(self, diff_files):
        return self._facts


def _contract(cid="filterCourses", method="GET", path="/v1/filterCourses"):
    return {"id": cid, "endpoint": {"method": method, "path": path}}


def _consumer_fail_verdict(cid="filterCourses"):
    return {
        "contract_id": cid, "role": "consumer", "check": "endpoint_called",
        "passed": False, "advisory": False,
    }


def test_realign_targets_pairs_failed_consumer_with_drift():
    facts = [_fact("POST", "/v1/filterCourses")]
    targets = realign.realign_targets(
        contracts=[_contract()],
        verdicts=[_consumer_fail_verdict()],
        diff_files={"src/api.ts": "diff"},
        adapter=_Adapter(facts),
    )
    assert len(targets) == 1
    assert targets[0]["contract_id"] == "filterCourses"
    assert targets[0]["method"] == "GET"
    assert targets[0]["fact"] is facts[0]


def test_realign_targets_ignores_passed_consumer():
    v = _consumer_fail_verdict()
    v["passed"] = True
    assert realign.realign_targets(
        contracts=[_contract()], verdicts=[v],
        diff_files={}, adapter=_Adapter([_fact("POST", "/v1/filterCourses")]),
    ) == []


def test_realign_targets_ignores_producer_failure():
    """Producer divergence is reconciled at finalize, NOT rewritten here."""
    v = _consumer_fail_verdict()
    v["role"] = "producer"
    assert realign.realign_targets(
        contracts=[_contract()], verdicts=[v],
        diff_files={}, adapter=_Adapter([_fact("POST", "/v1/filterCourses")]),
    ) == []


def test_realign_targets_ignores_advisory():
    v = _consumer_fail_verdict()
    v["advisory"] = True
    assert realign.realign_targets(
        contracts=[_contract()], verdicts=[v],
        diff_files={}, adapter=_Adapter([_fact("POST", "/v1/filterCourses")]),
    ) == []


def test_realign_targets_no_adapter_facts_is_empty():
    assert realign.realign_targets(
        contracts=[_contract()], verdicts=[_consumer_fail_verdict()],
        diff_files={}, adapter=_Adapter([]),
    ) == []


# ── apply_patch ────────────────────────────────────────────────────────
def test_apply_patch_unique_replace():
    src = "const r = await axios.post('/v1/filterCourses', body)\n"
    out = realign.apply_patch(
        src, "axios.post('/v1/filterCourses', body)",
        "axios.get('/v1/filterCourses', { params })",
    )
    assert out == "const r = await axios.get('/v1/filterCourses', { params })\n"


def test_apply_patch_not_found_is_none():
    assert realign.apply_patch("abc", "xyz", "q") is None


def test_apply_patch_non_unique_is_none():
    assert realign.apply_patch("a a", "a", "b") is None


def test_apply_patch_noop_and_empty_is_none():
    assert realign.apply_patch("abc", "a", "a") is None
    assert realign.apply_patch("abc", "", "b") is None


# ── run_realign (orchestrator) ─────────────────────────────────────────
def _target():
    return {
        "contract_id": "filterCourses", "method": "GET",
        "path": "/v1/filterCourses",
        "fact": _fact("POST", "/v1/filterCourses", file_path="src/api.ts",
                      snippet="axios.post('/v1/filterCourses', body)"),
    }


def test_run_realign_shadow_plans_without_writing():
    writes, adds = [], []
    src = "const r = await axios.post('/v1/filterCourses', body)\n"
    recs = realign.run_realign(
        [_target()],
        read_file=lambda rel: src,
        write_file=lambda rel, txt: writes.append((rel, txt)),
        git_add=lambda rel: adds.append(rel),
        llm_call=lambda msgs: {
            "old": "axios.post('/v1/filterCourses', body)",
            "new": "axios.get('/v1/filterCourses', { params: body })",
        },
        apply=False,
    )
    assert recs[0]["status"] == "shadow-planned"
    assert recs[0]["applied"] is False
    assert writes == [] and adds == []   # shadow MUST NOT touch the file


def test_run_realign_apply_writes_and_stages():
    writes, adds = [], []
    src = "const r = await axios.post('/v1/filterCourses', body)\n"
    recs = realign.run_realign(
        [_target()],
        read_file=lambda rel: src,
        write_file=lambda rel, txt: writes.append((rel, txt)),
        git_add=lambda rel: adds.append(rel),
        llm_call=lambda msgs: {
            "old": "axios.post('/v1/filterCourses', body)",
            "new": "axios.get('/v1/filterCourses', { params: body })",
        },
        apply=True,
    )
    assert recs[0]["status"] == "applied" and recs[0]["applied"] is True
    assert len(writes) == 1 and "axios.get" in writes[0][1]
    assert adds == ["src/api.ts"]


def test_run_realign_non_unique_patch_is_skipped():
    recs = realign.run_realign(
        [_target()],
        read_file=lambda rel: "x x",          # 'old' won't be found
        write_file=lambda rel, txt: (_ for _ in ()).throw(AssertionError("wrote!")),
        git_add=lambda rel: None,
        llm_call=lambda msgs: {"old": "axios.post('/v1/filterCourses', body)", "new": "y"},
        apply=True,
    )
    assert recs[0]["status"] == "patch-not-unique-or-noop"
    assert recs[0]["applied"] is False


def test_run_realign_unreadable_file_is_skipped():
    recs = realign.run_realign(
        [_target()],
        read_file=lambda rel: None,
        write_file=lambda rel, txt: None,
        git_add=lambda rel: None,
        llm_call=lambda msgs: {"old": "a", "new": "b"},
        apply=True,
    )
    assert recs[0]["status"] == "file-unreadable"


def test_run_realign_llm_returns_nothing():
    recs = realign.run_realign(
        [_target()],
        read_file=lambda rel: "axios.post('/v1/filterCourses', body)",
        write_file=lambda rel, txt: None,
        git_add=lambda rel: None,
        llm_call=lambda msgs: None,
        apply=True,
    )
    assert recs[0]["status"] == "no-llm-patch"


def test_run_realign_never_raises_on_callback_error():
    def _boom(rel):
        raise RuntimeError("disk gone")
    recs = realign.run_realign(
        [_target()],
        read_file=_boom,
        write_file=lambda rel, txt: None,
        git_add=lambda rel: None,
        llm_call=lambda msgs: {"old": "a", "new": "b"},
        apply=True,
    )
    assert recs[0]["status"].startswith("error:")


# ── tool schema sanity ─────────────────────────────────────────────────
def test_realign_tool_shape():
    fn = realign.REALIGN_TOOL["function"]
    assert fn["name"] == "submit_realign"
    assert set(fn["parameters"]["required"]) == {"old", "new"}


# ── source-pin: the gate wires the realign in, non-blocking ────────────
def test_commit_gate_invokes_realign():
    import inspect

    import claude_runner
    src = inspect.getsource(claude_runner)
    assert "from v2.contracts import realign" in src
    assert "realign_targets" in src and "run_realign" in src
    assert "SQ_CONTRACT_REALIGN" in src
    assert "_realign_llm_call" in src
