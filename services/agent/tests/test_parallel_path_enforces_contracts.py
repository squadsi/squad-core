"""2026-07-23 root fix: the DAG-parallel execution path skipped
_enforce_contracts_after_todo (Layer A route_lock + Layer B feedforward), so a
cross-repo spec that took the parallel chain shipped route divergence
un-prevented (spec_89fc59: ZERO route_lock events). Both execution paths must
run the per-todo contract enforcement.
"""
import inspect

import v2.orchestration.spec_pipeline_v2 as sp


def test_parallel_path_calls_contract_enforcement():
    src = inspect.getsource(sp._run_one_todo_parallel_v2)
    assert "_enforce_contracts_after_todo" in src, (
        "the DAG-parallel per-todo path must run route_lock/feedforward, "
        "same as the serial path")


def test_serial_path_still_calls_contract_enforcement():
    src = inspect.getsource(sp._after_todo_pipeline_result_v2)
    assert "_enforce_contracts_after_todo" in src
