"""Cross-todo contract enforcement.

A `Contract` is the LANGUAGE-NEUTRAL description of an interface that
crosses todo boundaries — typically an HTTP endpoint that one todo
(the producer) implements and another todo (the consumer) calls.

The contract is the "holy book": every layer of the pipeline reads it
and enforces it. Per-language adapters (TypeScript, C#, Python, …)
translate the contract into AST queries against the target language.

Phase 0 ships:
  - `schema`   — Contract / JsonShape / HttpEndpoint dataclasses
  - `dag`      — Todo dependency resolver (topological sort)
  - validators with deterministic error messages

Later phases wire spec_gen emission, planner injection, commit-time
AST gates, and the cross-todo finalize verifier — see the rollout
plan committed in feat(contracts): phase 0.
"""

from .dag import TodoDep, resolve_dag
from .schema import (
    Contract,
    ContractAuth,
    ContractBehavior,
    ContractBoundary,
    ContractError,
    ContractNames,
    ContractParty,
    ContractResponse,
    ContractSchema,
    ContractVerification,
    HttpEndpoint,
    JsonShape,
    validate_contract,
    validate_contracts,
)

__all__ = [
    "Contract",
    "ContractAuth",
    "ContractBehavior",
    "ContractBoundary",
    "ContractError",
    "ContractNames",
    "ContractParty",
    "ContractResponse",
    "ContractSchema",
    "ContractVerification",
    "HttpEndpoint",
    "JsonShape",
    "TodoDep",
    "resolve_dag",
    "validate_contract",
    "validate_contracts",
]
