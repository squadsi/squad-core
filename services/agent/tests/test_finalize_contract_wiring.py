"""Finalize contract-verifier WIRING (2026-06-12).

The cross-todo contract verifier (verify_spec_finalize) existed and
worked, but had NEVER run in prod: 0 contracts emitted across 201
sessions, and `diff_per_file` was empty on all 764 milestones because
NOTHING produced it. Two further silent blockers:
  1A — finalize skipped any milestone lacking `todo_idx` (milestone
       dicts carried todo_id but not todo_idx → every one dropped).
  1B — finalize never resolved stable contract ids, so the verifier
       fell back to a 0/1-skewed todo_idx.

This pins the wiring end-to-end: the way finalize NOW calls the verifier
(resolve_contract_todo_ids → key the diff/project maps by todo_id AND
todo_idx → verify) actually detects a real producer/consumer divergence
on real diffs. Plus source-pins that the diff threads through the
executor return chain and todo_idx is stamped.

These run the REAL verifier + adapters (no mocks) — that's the point:
proving the integration produces a verdict on real data.
"""
from __future__ import annotations

import inspect

from v2.contracts.schema import resolve_contract_todo_ids
from v2.contracts.verifier import verify_spec_finalize


def _py_project():
    return {"id": "proj_api", "settings": {"languages": ["python"]}}


def _contract(producer_idx: int, consumer_idx: int) -> dict:
    return {
        "id": "create_form", "type": "http_api", "status": "locked",
        "endpoint": {"method": "POST", "path": "/api/forms"},
        "producer": {"project_id": "proj_api", "todo_idx": producer_idx},
        "consumers": [{"project_id": "proj_ui", "todo_idx": consumer_idx}],
    }


def _producer_diff_correct() -> dict:
    # FastAPI route registering POST /api/forms
    return {
        "api/forms.py": (
            "+++ b/api/forms.py\n"
            "@@ -0,0 +1,2 @@\n"
            "+@app.post(\"/api/forms\")\n"
            "+def create_form(): ...\n"
        ),
    }


def _consumer_diff_divergent() -> dict:
    # Consumer calls a DIFFERENT path: /api/form (singular) — the bug.
    return {
        "client.py": (
            "+++ b/client.py\n"
            "@@ -0,0 +1,1 @@\n"
            "+requests.post(\"/api/form\", json=body)\n"
        ),
    }


def _consumer_diff_correct() -> dict:
    return {
        "client.py": (
            "+++ b/client.py\n"
            "@@ -0,0 +1,1 @@\n"
            "+requests.post(\"/api/forms\", json=body)\n"
        ),
    }


def _run_finalize_way(contracts, milestones):
    """Mirror EXACTLY what the finalize block now does: build idx→id,
    resolve stable ids, key the maps by todo_id AND todo_idx, verify."""
    idx_to_id = {
        int(m["todo_idx"]): m["todo_id"]
        for m in milestones if m.get("todo_idx") is not None and m.get("todo_id")
    }
    contracts = resolve_contract_todo_ids(contracts, idx_to_id)
    todo_diffs: dict = {}
    todo_projects: dict = {}
    for m in milestones:
        ti, tid = int(m["todo_idx"]), m["todo_id"]
        proj = {"id": m["project_id"], "settings": {"languages": ["python"]}}
        diffs = m.get("diff_per_file") or {}
        for k in ([tid] if tid else []) + [ti]:
            todo_projects[k] = proj
            todo_diffs.setdefault(k, {}).update(diffs)
    return verify_spec_finalize(
        contracts=contracts, todo_diffs=todo_diffs, todo_projects=todo_projects,
    )


# ── end-to-end: the wiring catches a real divergence ───────────────────
def test_finalize_wiring_detects_divergence(monkeypatch):
    """Producer registers POST /api/forms, consumer calls POST /api/form.
    The finalize-style call (with stable-id resolution + id/idx keying)
    must flag it — proving the whole chain works on real diffs."""
    contracts = [_contract(producer_idx=0, consumer_idx=1)]
    milestones = [
        {"todo_idx": 0, "todo_id": "todo_be", "project_id": "proj_api",
         "diff_per_file": _producer_diff_correct()},
        {"todo_idx": 1, "todo_id": "todo_fe", "project_id": "proj_ui",
         "diff_per_file": _consumer_diff_divergent()},
    ]
    result = _run_finalize_way(contracts, milestones)
    assert "create_form" in result.contract_ids_checked, (
        "the contract must actually be checked (not skipped)"
    )
    # Shadow mode never sets ok=False, but the divergence verdict must be
    # recorded so the queryable shadow log surfaces it.
    diverged = [v for v in result.verdicts if not v.get("passed")]
    assert diverged, "producer/consumer path divergence must be detected"
    assert "DIVERGENCE" in (diverged[0].get("detail") or "")


def test_finalize_wiring_passes_when_aligned(monkeypatch):
    """Same paths on both sides → no divergence verdict (no false pos)."""
    contracts = [_contract(producer_idx=0, consumer_idx=1)]
    milestones = [
        {"todo_idx": 0, "todo_id": "todo_be", "project_id": "proj_api",
         "diff_per_file": _producer_diff_correct()},
        {"todo_idx": 1, "todo_id": "todo_fe", "project_id": "proj_ui",
         "diff_per_file": _consumer_diff_correct()},
    ]
    result = _run_finalize_way(contracts, milestones)
    assert "create_form" in result.contract_ids_checked
    diverged = [v for v in result.verdicts if not v.get("passed")]
    assert not diverged, f"aligned paths must NOT flag: {diverged}"


def test_finalize_wiring_empty_diffs_is_noop(monkeypatch):
    """The legacy state: milestones with no diff_per_file → verifier
    finds nothing, doesn't false-block. (This is what prod did for
    764 milestones — now it gets real diffs instead.)"""
    contracts = [_contract(producer_idx=0, consumer_idx=1)]
    milestones = [
        {"todo_idx": 0, "todo_id": "todo_be", "project_id": "proj_api", "diff_per_file": {}},
        {"todo_idx": 1, "todo_id": "todo_fe", "project_id": "proj_ui", "diff_per_file": {}},
    ]
    result = _run_finalize_way(contracts, milestones)
    diverged = [v for v in result.verdicts if not v.get("passed")]
    assert not diverged, "empty diffs must not produce a divergence verdict"


# ── self-heal: contract endpoint reconciled to the producer's real route ──
def test_contract_gates_never_block_I1():
    """I1 (structural): NO contract gate may fail/block a task — not the
    finalize cross-todo gate, not the per-todo commit gates. Blocking =
    failing the task = forbidden. Pin the I1 non-blocking markers so a
    future edit can't silently re-introduce a refuse-and-return."""
    import inspect

    import claude_runner
    from v2.orchestration import spec_pipeline_v2
    fin = inspect.getsource(spec_pipeline_v2)
    run = inspect.getsource(claude_runner)
    # finalize cross-todo gate is non-blocking
    assert "the contract gate NEVER" in fin
    # both per-todo commit gates are non-blocking
    assert "NEVER block a commit on" in run            # lock gate
    assert "contract-conformance divergence" in run    # conformance gate


def test_finalize_wrong_method_both_sides_agree_is_stale_contract(monkeypatch):
    """contract-threeway (default on): the model wrote GET /api/forms, the
    producer built POST /api/forms and the consumer calls POST /api/forms. Code
    agrees with code, so the CONTRACT is the stale party: a proven
    `stale_contract` verdict + a PROPOSED relock event (with its reason) —
    never a silent rewrite, never a code repair."""
    contract = _contract(producer_idx=0, consumer_idx=1)
    contract["endpoint"] = {"method": "GET", "path": "/api/forms"}
    milestones = [
        {"todo_idx": 0, "todo_id": "todo_be", "project_id": "proj_api",
         "diff_per_file": _producer_diff_correct()},
        {"todo_idx": 1, "todo_id": "todo_fe", "project_id": "proj_ui",
         "diff_per_file": _consumer_diff_correct()},
    ]
    result = _run_finalize_way([contract], milestones)
    assert contract["endpoint"] == {"method": "GET", "path": "/api/forms"}, "no silent rewrite"
    assert [v["check"] for v in result.verdicts if not v.get("passed")] == ["stale_contract"]
    assert result.relocks and result.relocks[0]["status"] == "proposed"
    assert result.relocks[0]["reason"] == "code_sides_agree"
    assert result.relocks[0]["to"] == {"method": "POST", "path": "/api/forms"}


# ── source-pins: the executor → finalize plumbing ──────────────────────
def test_executor_captures_diff_per_file():
    """run_claude_code must capture + return diff_per_file."""
    import claude_runner
    assert hasattr(claude_runner, "_capture_diff_per_file"), (
        "the per-file diff helper must exist"
    )
    src = inspect.getsource(claude_runner.run_claude_code)
    assert '"diff_per_file"' in src, "run_claude_code must return diff_per_file"
    assert "_capture_diff_per_file(tmpdir, safe_run)" in src, (
        "must capture per-file diff before the commit"
    )


def test_milestone_dict_carries_todo_idx_and_diff():
    """BLOCKER 1A + GAP1: the v2 milestone result dict must carry todo_idx
    (else finalize skips it) and diff_per_file."""
    from v2.orchestration import spec_pipeline_v2
    src = inspect.getsource(spec_pipeline_v2._run_one_todo_one_project_v2)
    assert '"todo_idx":       todo_idx' in src, (
        "milestone dict must carry todo_idx or finalize drops it"
    )
    assert '"diff_per_file":  exec_result.get("diff_per_file")' in src


def test_serial_todo_forwards_diff_per_file():
    from v2.orchestration import spec_pipeline
    # body moved to _inner by terminal-write guard wrapper (2026-07-10)
    src = inspect.getsource(spec_pipeline._run_one_serial_todo_inner)
    assert '"diff_per_file": result.get("diff_per_file")' in src


def test_finalize_resolves_ids_and_logs_shadow():
    """BLOCKER 1B + Stage 2: finalize must resolve stable ids and log the
    verdict queryably."""
    from v2.orchestration import spec_pipeline_v2
    src = inspect.getsource(
        spec_pipeline_v2._finalize_per_todo_pipeline_v2_body
    )
    assert "resolve_contract_todo_ids" in src, (
        "finalize must resolve stable contract ids (BLOCKER 1B)"
    )
    assert 'kind="contract_finalize_shadow"' in src, (
        "finalize must log the verdict to llm_decisions (Stage 2)"
    )
