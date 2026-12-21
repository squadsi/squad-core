"""v2/validators/gate.py — the unified spec-validation gate framework.

WHY THIS EXISTS
===============
Spec validation grew into ~70 independent checks across three layers
(spec_generator._validate_spec_json, validators.spec_contract,
orchestration backstops, contracts.schema/verifier) with FOUR different
result shapes and THREE severity philosophies, no shared contract, and a
block-vs-shadow decision made per-site. The consequences were the recurring
production failures of June 2026:

  - too-STRICT gates false-rejected valid specs (format='binary',
    decomposition keyword false-positive, `:id` path rejection, allowlist
    hard-fails on valid-but-unlisted contract types/methods/statuses);
  - too-LAX gates silently shipped broken specs (coverage gaps logged but
    not blocked, verifier shadow-by-default, a regen "recovered into worse",
    a third ship path bypassing every gate entirely).

This module is the single shared contract every gate emits into, and the
single place that decides ship-vs-fail. It does NOT itself know any specific
rule — it provides the vocabulary (Violation + Severity), the per-code
ENFORCEMENT policy (shadow|warn|strict), and the reconciler (decide()).

THE MODEL
=========
Every check emits zero or more `Violation(code, severity, message, …)`.
`severity` is the check's INTRINSIC opinion of how bad the finding is.
`enforcement` is the OPERATIONAL policy for that code (shadow during
rollout, strict once proven) — decoupled so a code can be promoted from
shadow→strict with a registry/env change, never a code edit at the call
site. `decide()` combines them into one Decision the caller obeys.

Severity (intrinsic):
  - "block": the spec is wrong/incomplete; must not ship as-is.
  - "drop":  one todo is bad but droppable; the spec can proceed without it.
  - "warn":  advisory; never affects shipping.

Enforcement (operational, per code):
  - "strict": a block-severity violation of this code FAILS the spec.
  - "warn":   logged as a warning; never fails (a half-promoted code).
  - "shadow": logged for telemetry only; invisible to the decision.

decide(violations) -> Decision(ship, blocking, dropped, warned, shadowed,
reason). The ONLY thing a caller needs to read is `decision.ship`.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Iterable, Optional

# Re-export the existing Violation so the whole codebase has ONE type.
from v2.validators.spec_contract import Violation

SEVERITIES = ("block", "drop", "warn")
ENFORCEMENTS = ("strict", "warn", "shadow")

# ── Per-code enforcement registry ────────────────────────────────────
#
# Default enforcement for each violation code. A code absent from this map
# falls back to _DEFAULT_ENFORCEMENT. Promote a code shadow→strict HERE (or
# via env, below) after its shadow logs are clean — never by editing the
# check that emits it.
#
# Rollout discipline (mirrors the original validators/__init__ design goal):
# a NEW coverage/quality check ships "shadow", earns "strict" on evidence.
# A long-proven structural check (malformed JSON, missing required field)
# ships "strict" immediately — it has no false-positive surface.
_ENFORCEMENT: dict[str, str] = {
    # ── Structural — always strict (no false-positive surface) ──
    "spec_not_dict":              "strict",
    "intent_missing":             "strict",
    "todos_not_list":             "strict",
    "todo_not_object":            "strict",
    "todo_no_description":        "strict",
    "contract_schema_invalid":    "strict",

    # ── Coverage — strict as of 2026-06-17 (the under-cover fix) ──
    "INVENTORY_GAPS_WITH_ZERO_TODOS":   "strict",
    "INVENTORY_GAPS_PARTIALLY_COVERED": "strict",
    "AFFECTED_PROJECT_DROPPED":         "strict",

    # ── Duplicate-work drops — strict as of 2026-07-03 ──
    # The "specs keep redoing merged work" day: the validator flagged
    # 5/5 todos on spec_2038811e as TODO_DUPLICATES_COMPLETE (drop) and
    # default-warn enforcement shipped them anyway — the customer got a
    # full do-over plan for PRs that were already open. Strict here means
    # the repair funnel actually REMOVES those todos (see repair_spec);
    # all-duplicates specs turn into an honest "already built, pending
    # merge" clarify instead of duplicate work.
    # (TODO_MISSING_REQUIRED_FIELD deliberately stays at default warn —
    # promoting it dropped title-only todos in the funnel tests; it earns
    # strict on its own evidence, not as a passenger of this fix.)
    "TODO_DUPLICATES_COMPLETE":    "strict",

    # ── Heuristic / keyword gates — WARN, not strict ──
    # These are substring/keyword heuristics with a proven false-positive
    # history (decomposition, research-only). Keep them VISIBLE (warn) but
    # never let a keyword guess hard-fail a customer spec. Promote to strict
    # only if a structural (non-keyword) reformulation replaces them.
    "spec_decomposition_failed":  "warn",
    "spec_unactionable_research": "warn",

    # ── Contract taxonomy allowlists — WARN (the "next-binary" class) ──
    # A valid-but-unlisted contract type/status/method/transport/path must
    # never hard-fail the whole spec (the format='binary' lesson). Surface
    # it; don't block on it.
    "contract_unknown_type":      "warn",
    "contract_unknown_status":    "warn",
    "contract_unknown_method":    "warn",
    "contract_unknown_transport": "warn",
    "contract_nonstandard_path":  "warn",

    # ── Cross-todo contract conformance — shadow (verifier rollout) ──
    "contract_divergence":        "shadow",
    "contract_not_locked":        "shadow",
}

_DEFAULT_ENFORCEMENT = "warn"


def enforcement_for(code: str) -> str:
    """Resolve the enforcement policy for a violation code.

    Resolution order:
      1. Per-code env override SQ_GATE_<CODE>=shadow|warn|strict (operator
         can dial any single code without a deploy — the kill switch /
         promotion lever).
      2. Global override SQ_GATE_MODE=shadow forces EVERY code to shadow
         (panic switch: disable all enforcement, log only).
      3. The static registry above.
      4. _DEFAULT_ENFORCEMENT.
    """
    global_mode = (os.getenv("SQ_GATE_MODE") or "").strip().lower()
    if global_mode == "shadow":
        return "shadow"

    per_code = (os.getenv(f"SQ_GATE_{code.upper()}") or "").strip().lower()
    if per_code in ENFORCEMENTS:
        return per_code

    return _ENFORCEMENT.get(code, _DEFAULT_ENFORCEMENT)


@dataclass(frozen=True)
class Decision:
    """The reconciled ship/fail outcome over a set of violations.

    Callers read `ship`. The buckets exist for logging + customer messaging.
    """
    ship: bool
    blocking: tuple[Violation, ...] = ()   # block-severity AND strict → failed it
    dropped: tuple[Violation, ...] = ()    # drop-severity, enforced → remove todo
    warned: tuple[Violation, ...] = ()     # surfaced but non-fatal
    shadowed: tuple[Violation, ...] = ()   # telemetry only
    reason: str = ""

    @property
    def dropped_todo_idxs(self) -> tuple[int, ...]:
        return tuple(
            v.todo_idx for v in self.dropped if v.todo_idx is not None
        )


def decide(violations: Iterable[Violation]) -> Decision:
    """Reconcile violations into one ship/fail decision.

    A violation FAILS the spec iff severity=='block' AND its code's
    enforcement=='strict'. severity=='drop' under strict/warn enforcement
    routes the todo to removal (caller acts) without failing the spec.
    Everything else is surfaced (warn) or hidden (shadow).
    """
    blocking: list[Violation] = []
    dropped: list[Violation] = []
    warned: list[Violation] = []
    shadowed: list[Violation] = []

    for v in violations:
        enf = enforcement_for(v.code)
        if enf == "shadow":
            shadowed.append(v)
            continue
        if v.severity == "block":
            if enf == "strict":
                blocking.append(v)
            else:  # warn enforcement — surface, don't fail
                warned.append(v)
        elif v.severity == "drop":
            # drop is ACTIONED (todo removed by repair_spec) only under
            # strict enforcement — heuristic codes still earning trust
            # stay visible (warn) without silently deleting a customer's
            # todo. It never fails the spec by itself.
            if enf == "strict":
                dropped.append(v)
            else:
                warned.append(v)
        else:  # warn severity
            warned.append(v)

    ship = not blocking
    reason = ""
    if blocking:
        reason = "; ".join(f"{v.code}: {v.message}" for v in blocking[:5])

    return Decision(
        ship=ship,
        blocking=tuple(blocking),
        dropped=tuple(dropped),
        warned=tuple(warned),
        shadowed=tuple(shadowed),
        reason=reason,
    )


def summarize(violations: Iterable[Violation]) -> dict:
    """Compact, log-friendly rollup (by_code + severity counts + enforcement
    breakdown) — the shape the orchestrator's shadow log already emits, so it
    can be swapped in without changing dashboards."""
    vs = list(violations)
    by_code: dict[str, int] = {}
    sev = {"block": 0, "drop": 0, "warn": 0}
    enf = {"strict": 0, "warn": 0, "shadow": 0}
    for v in vs:
        by_code[v.code] = by_code.get(v.code, 0) + 1
        if v.severity in sev:
            sev[v.severity] += 1
        e = enforcement_for(v.code)
        if e in enf:
            enf[e] += 1
    return {"total": len(vs), "by_code": by_code,
            "severities": sev, "enforcement": enf}
