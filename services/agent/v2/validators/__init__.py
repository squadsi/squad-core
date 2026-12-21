"""v2.validators — canonical spec/plan contract validators.

Pure-function validators that take an artifact + its grounding and
return a list of violations. No side effects. No LLM calls. No DB
writes. Callers decide whether to log (shadow mode), regenerate, or
block — the validator only produces evidence.

The 2026-05-27 design goal: replace the three ad-hoc post-hoc
backstops in spec_orchestrator (inventory-contradiction,
duplicate-work, routing-contradiction) with ONE canonical validator
running first in shadow mode, then in enforcement mode after parity
is observed in prod.
"""
from v2.validators.gate import (
    Decision,
    decide,
    enforcement_for,
    summarize,
)
from v2.validators.repair import (
    RepairOutcome,
    build_repair_feedback,
    repair_spec,
)
from v2.validators.repair import (
    is_enabled as repair_enabled,
)
from v2.validators.spec_contract import (
    Violation,
    validate_spec_contract,
)

__all__ = [
    "Violation",
    "validate_spec_contract",
    # unified gate framework (2026-06-17) — see gate.py
    "Decision",
    "decide",
    "enforcement_for",
    "summarize",
    # repair-first funnel (2026-06-18) — see repair.py
    "RepairOutcome",
    "repair_spec",
    "repair_enabled",
    "build_repair_feedback",
]
