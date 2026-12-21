"""Durable contract persistence WIRING (2026-06-13).

Contracts used to live ONLY in session.data.spec.contracts, which
expires with the session — so verify_spec_finalize found 0 contracts in
201 specs. This adds a durable `specs.contracts` column and reads it
durable-first at finalize. Source-pins (no DB needed) so a refactor
can't silently re-break the durability.
"""
from __future__ import annotations

import inspect


def test_spec_columns_includes_contracts():
    """_SPEC_COLUMNS must list contracts so create_spec RETURNs it and
    get_spec hydrates it."""
    from v2 import spec
    assert "contracts" in spec._SPEC_COLUMNS


def test_create_spec_accepts_and_writes_contracts():
    """create_spec must accept a contracts kwarg AND insert it as JSON."""
    from v2 import spec
    sig = inspect.signature(spec.create_spec)
    assert "contracts" in sig.parameters
    src = inspect.getsource(spec.create_spec)
    assert "\"contracts\"" in src  # in the cols list
    assert "Json(contracts or [])" in src  # written as JSONB


def test_persist_spec_bundle_threads_contracts():
    """persist_spec_bundle must accept contracts and pass it to create_spec."""
    from v2 import spec
    sig = inspect.signature(spec.persist_spec_bundle)
    assert "contracts" in sig.parameters
    src = inspect.getsource(spec.persist_spec_bundle)
    assert "contracts=contracts or []" in src


def test_orchestrator_passes_contracts_at_all_persist_sites():
    """All persist_spec_bundle call sites in the orchestrator must pass
    contracts=parsed.get('contracts', []) — else a path silently drops
    them. There are 3 known sites (initial, multi-project, revise)."""
    from v2.orchestration import spec_orchestrator
    src = inspect.getsource(spec_orchestrator)
    n = src.count("contracts=parsed.get(\"contracts\", [])")
    assert n >= 3, (
        f"expected >=3 persist sites passing contracts, found {n} — "
        f"a persist_spec_bundle call is dropping contracts"
    )


def test_finalize_reads_contracts_durable_first():
    """The finalize contract gate must read specs.contracts (durable)
    BEFORE the session locations, so an expired session still verifies."""
    from v2.orchestration import spec_pipeline_v2
    src = inspect.getsource(spec_pipeline_v2)
    # durable read present
    assert "_ct_durable" in src
    assert "get_spec as _get_spec_ct" in src
    # and it's the FIRST candidate (durable-first)
    cand_idx = src.index("_ct_candidates = (")
    after = src[cand_idx:cand_idx + 200]
    assert "_ct_durable," in after.split("(", 1)[1][:80], (
        "durable contracts must be the first candidate"
    )


def test_finalize_shadow_logs_evidence_fields():
    """The shadow log must carry contracts_total / derived_ids /
    multi_project so the strict-flip can be armed on data."""
    from v2.orchestration import spec_pipeline_v2
    src = inspect.getsource(spec_pipeline_v2)
    assert "\"contracts_total\":" in src
    assert "\"derived_ids\":" in src
    assert "\"multi_project\":" in src


def test_spec_gen_injects_derived_contracts():
    """spec_generator must call derive + merge before validation, and
    strip the _derived marker before persistence."""
    from v2.agents import spec_generator
    src = inspect.getsource(spec_generator)
    assert "from v2.contracts.derive import" in src
    assert "merge_derived_contracts" in src
    assert "c.pop(\"_derived\", None)" in src


def test_migration_058_present():
    """The migration that adds the column + loop tables must exist with
    the right revision chain."""
    import os
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(
        here, "alembic", "versions", "058_contracts_and_loop_traces.py"
    )
    assert os.path.isfile(path), "migration 058 missing"
    with open(path) as f:
        body = f.read()
    assert 'revision = "058"' in body
    assert 'down_revision = "057"' in body
    assert "ADD COLUMN IF NOT EXISTS" in body and "contracts" in body
    assert "CREATE TABLE IF NOT EXISTS loop_runs" in body
    assert "CREATE TABLE IF NOT EXISTS loop_iterations" in body
