"""Tests for v2.contracts.verifier — the cross-language orchestrator.

Covers Phase 5 (per-todo commit gate) and Phase 6 (cross-todo finalize
verifier).

Shadow vs strict mode is the rollout knob. Default shadow until prod
telemetry shows the verifier doesn't false-positive.
"""

from __future__ import annotations

from v2.contracts.verifier import verify_spec_finalize, verify_todo_against_contracts


def _ts_project() -> dict:
    return {
        "id": "proj_frontend",
        "settings": {"languages": ["typescript"]},
    }


def _cs_project() -> dict:
    return {
        "id": "proj_backend",
        "settings": {"languages": ["csharp"]},
    }


def _contract_dict(
    method: str = "POST",
    path: str = "/v1/magic-templates",
    cid: str = "c1",
    producer_pid: str = "proj_backend",
    producer_idx: int = 0,
    consumer_pid: str = "proj_frontend",
    consumer_idx: int = 1,
) -> dict:
    return {
        "id": cid,
        "transport": "http",
        "endpoint": {"method": method, "path": path},
        "producer": {"project_id": producer_pid, "todo_idx": producer_idx},
        "consumers": [{"project_id": consumer_pid, "todo_idx": consumer_idx}],
    }


# ─────────────────────────────────────────────────────────────────────
# 2. Per-todo gate — producer side (C#)
# ─────────────────────────────────────────────────────────────────────

def test_producer_gate_happy_csharp():
    contracts = [_contract_dict()]
    diff_files = {
        "Controllers/M.cs": (
            "+++ b/Controllers/M.cs\n"
            "@@ -0,0 +1,3 @@\n"
            "+[Route(\"v1/magic-templates\")]\n"
            "+public class M : ControllerBase {\n"
            "+    [HttpPost] public IActionResult Create() => Ok();\n"
        ),
    }
    result = verify_todo_against_contracts(
        contracts=contracts,
        todo_idx=0,
        project=_cs_project(),
        diff_files=diff_files,
    )
    assert result.ok is True
    assert "c1" in result.contract_ids_checked
    assert any(v["passed"] for v in result.verdicts)


def test_producer_gate_wrong_path_csharp():
    contracts = [_contract_dict()]
    diff_files = {
        "Controllers/M.cs": (
            "+++ b/Controllers/M.cs\n"
            "@@ -0,0 +1,3 @@\n"
            "+[Route(\"v1/wrong\")]\n"
            "+public class M : ControllerBase {\n"
            "+    [HttpPost] public IActionResult Create() => Ok();\n"
        ),
    }
    result = verify_todo_against_contracts(
        contracts=contracts,
        todo_idx=0,
        project=_cs_project(),
        diff_files=diff_files,
    )
    assert result.ok is False
    assert "c1" in result.error_message


# ─────────────────────────────────────────────────────────────────────
# 3. Per-todo gate — consumer side (TypeScript)
# ─────────────────────────────────────────────────────────────────────

def test_consumer_gate_happy_typescript():
    contracts = [_contract_dict()]
    diff_files = {
        "src/app/services/templates.service.ts": (
            "+++ b/src/app/services/templates.service.ts\n"
            "@@ -0,0 +1,1 @@\n"
            "+this.http.post('/v1/magic-templates', body);\n"
        ),
    }
    result = verify_todo_against_contracts(
        contracts=contracts,
        todo_idx=1,
        project=_ts_project(),
        diff_files=diff_files,
    )
    assert result.ok is True


def test_consumer_gate_wrong_url_typescript():
    contracts = [_contract_dict()]
    diff_files = {
        "src/app/services/x.ts": (
            "+++ b/src/app/services/x.ts\n"
            "@@ -0,0 +1,1 @@\n"
            "+this.http.post('/v1/templates', body);\n"
        ),
    }
    result = verify_todo_against_contracts(
        contracts=contracts,
        todo_idx=1,
        project=_ts_project(),
        diff_files=diff_files,
    )
    assert result.ok is False
    assert "/v1/magic-templates" in result.error_message


# ─────────────────────────────────────────────────────────────────────
# 4. No matching role → skip without failing
# ─────────────────────────────────────────────────────────────────────

def test_gate_skips_when_todo_not_party_to_contract():
    """Todo 2 is in neither producer nor consumer position — must skip."""
    contracts = [_contract_dict(producer_idx=0, consumer_idx=1)]
    diff_files = {
        "Random.cs": (
            "+++ b/Random.cs\n"
            "@@ -0,0 +1,1 @@\n"
            "+// nothing to do with the contract\n"
        ),
    }
    result = verify_todo_against_contracts(
        contracts=contracts,
        todo_idx=2,
        project=_cs_project(),
        diff_files=diff_files,
    )
    assert result.ok is True
    assert result.contract_ids_checked == []  # nothing checked


# ─────────────────────────────────────────────────────────────────────
# 5. No adapter for project language → graceful skip
# ─────────────────────────────────────────────────────────────────────

def test_gate_no_adapter_returns_ok_with_warning():
    contracts = [_contract_dict()]
    project = {"id": "proj_x", "settings": {"languages": ["erlang"]}}
    result = verify_todo_against_contracts(
        contracts=contracts,
        todo_idx=0,
        project=project,
        diff_files={},
    )
    assert result.ok is True  # skip, don't block
    assert "no contract adapter" in result.error_message


# ─────────────────────────────────────────────────────────────────────
# 6. Cross-todo finalize verifier (Phase 6)
# ─────────────────────────────────────────────────────────────────────

def test_finalize_verifier_happy_cross_language():
    """Producer (C#) registers POST /v1/magic-templates; consumer
    (TypeScript) calls POST /v1/magic-templates. Cross-language
    verification passes."""
    contracts = [_contract_dict()]
    todo_diffs = {
        0: {  # producer
            "Controllers/M.cs": (
                "+++ b/Controllers/M.cs\n"
                "@@ -0,0 +1,3 @@\n"
                "+[Route(\"v1/magic-templates\")]\n"
                "+public class M : ControllerBase {\n"
                "+    [HttpPost] public IActionResult Create() => Ok();\n"
            ),
        },
        1: {  # consumer
            "src/app/x.ts": (
                "+++ b/src/app/x.ts\n"
                "@@ -0,0 +1,1 @@\n"
                "+this.http.post('/v1/magic-templates', body);\n"
            ),
        },
    }
    todo_projects = {0: _cs_project(), 1: _ts_project()}
    result = verify_spec_finalize(
        contracts=contracts,
        todo_diffs=todo_diffs,
        todo_projects=todo_projects,
    )
    assert result.ok is True


def test_finalize_verifier_catches_divergence():
    """Producer registers /v1/magic-templates; consumer calls
    /v1/templates. Cross-todo divergence — REFUSE all PRs."""
    contracts = [_contract_dict()]
    todo_diffs = {
        0: {
            "Controllers/M.cs": (
                "+++ b/Controllers/M.cs\n"
                "@@ -0,0 +1,3 @@\n"
                "+[Route(\"v1/magic-templates\")]\n"
                "+public class M : ControllerBase {\n"
                "+    [HttpPost] public IActionResult Create() => Ok();\n"
            ),
        },
        1: {
            "src/app/x.ts": (
                "+++ b/src/app/x.ts\n"
                "@@ -0,0 +1,1 @@\n"
                "+this.http.post('/v1/templates', body);\n"
            ),
        },
    }
    todo_projects = {0: _cs_project(), 1: _ts_project()}
    result = verify_spec_finalize(
        contracts=contracts,
        todo_diffs=todo_diffs,
        todo_projects=todo_projects,
    )
    assert result.ok is False
    assert "DIVERGENCE" in result.error_message
    assert "/v1/magic-templates" in result.error_message
    assert "/v1/templates" in result.error_message


def test_commit_gate_flags_wrong_method_graft_shadow():
    """Executor-discipline: the producer todo's diff implements the same-name
    SIBLING `register_via_mobile` instead of the contract's `account/register`
    (prod spec_3eb1b632). Flagged on the per-todo COMMIT gate — the reliable
    hook (diff + project in hand), unlike the finalize verifier (checked=[]).
    Observability only: result.grafts records it; the signal never blocks."""
    contracts = [_contract_dict(method="POST", path="account/register")]
    diff_files = {
        "Controllers/AuthenticationController.cs": (
            "+++ b/Controllers/AuthenticationController.cs\n"
            "@@ -0,0 +1,3 @@\n"
            "+[Route(\"Account\")]\n"
            "+public class AuthenticationController : ControllerBase {\n"
            "+    [HttpPost(\"register_via_mobile\")] public IActionResult R() => Ok();\n"
        ),
    }
    result = verify_todo_against_contracts(
        contracts=contracts, todo_idx=0, project=_cs_project(),
        diff_files=diff_files,
    )
    assert result.grafts, "the wrong-method graft must be flagged at commit"
    g = result.grafts[0]
    assert g["contract_route"] == "account/register"
    assert any("register_via_mobile" in r for r in g["built_instead"])
    # The repair BRAIN: a precise re-execution directive rides the record.
    assert "POST account/register" in g["repair_directive"]
    assert "register_via_mobile" in g["repair_directive"]


def test_finalize_verifier_no_contracts_is_noop():
    result = verify_spec_finalize(
        contracts=[],
        todo_diffs={},
        todo_projects={},
    )
    assert result.ok is True
    assert result.contract_ids_checked == []
