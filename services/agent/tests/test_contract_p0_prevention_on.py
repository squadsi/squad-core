"""P0 of the contract-100% program (2026-07-22): turn ON the build-time
prevention that was already built but default-OFF / reading the wrong source.

- P0.1 durable-read: the planner's Phase-7 "CONTRACTS YOU MUST SATISFY" block
  must read the specs.contracts DB column (durable), not session.data only —
  else a resumed session plans blind and the repos diverge (OTP incident).
- P0.2 flip: contract_route_lock (Layer A, binding re-do) and
  contract_feedforward (Layer B, reality propagation) default ON.
"""
import v2.contracts.feedforward as ff
import v2.contracts.route_lock as rl


def test_route_lock_default_on():
    # No flags module wired in this test env → falls to the default arg.
    assert rl.enabled("") is True


def test_feedforward_default_on():
    assert ff.enabled("") is True


def test_planner_injection_reads_durable_first():
    # Read the source file DIRECTLY (not via import) — importing the heavy
    # spec_pipeline module pollutes v2.spec for sibling tests' monkeypatches.
    import pathlib
    src = pathlib.Path("v2/orchestration/spec_pipeline.py").read_text()
    block = src[src.index("Phase 7: inject cross-todo contracts"):]
    block = block[:5000]
    # the Phase-7 contract block must pull from the durable column…
    assert "load_contracts_durable" in block
    # durable candidate is the FIRST entry in the candidates tuple
    cand = block[block.index("_ct_raw_candidates = ("):]
    assert "_ct_durable" in cand[:80]
