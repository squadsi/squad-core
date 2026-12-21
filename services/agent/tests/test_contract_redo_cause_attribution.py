"""test_contract_redo_cause_attribution — SISA 2026-10-17.

Root (contract-redo exhaustion blind spot): when a contract-enforcement gate
flips a todo to an internal re-do, it stamps ``todo_result["error"]`` with a
directive whose first token is a stable uppercase marker (the REDO_MARKERS
family in v2/orchestration/contract_redo.py — CONTRACT_PRODUCER_MISSING,
CONTRACT_ROUTE_LOCK_VIOLATION, CONTRACT_ESCALATED, ROUTE_COHERENCE_VIOLATION,
SELECTOR_COHERENCE_VIOLATION, ROUTE_NOT_SERVED). NONE of those markers matched
``_CASCADE_CAUSE_PATTERNS`` → when such a directive was the TERMINAL todo error
it classified "unknown".

The LIVE path (spec_984af46a0f384f2d, whose only retained events were
"producer redo attempt 1/2 — missing POST /api/courses/course"): the directive
is the error on attempts 1-2, but ``exhaustion_error.stash_last_real_error``
REFUSES to preserve an "unknown"-classified error (it is in that module's
_SKIP_CAUSES), so when the final attempt fails with an empty error the terminal
collapses to the literal "exhausted retries" → "unknown". The real
executor-compliance failure (the producer built nothing for a required endpoint
/ drifted a route / broke a sibling route or selector across EVERY redo) was
invisible to SISA's squad backlog and fed the ledger's blind bucket.

Fix: a new ``_CASCADE_CAUSE_PATTERNS`` entry (placed LAST) maps that marker
family to the EXISTING ``executor_no_writes`` cause (owner=("executor","squad")).
A new cause key is impossible here — CAUSE_OWNER lives in
observability/failure_ledger.py, a DENY_PATH — so a fresh key would land
owner="unknown" and improve nothing. The change is pure attribution: it only
turns a blind "unknown" into a real executor-owned cause; it never flips ok /
not-ok and inherits executor_no_writes' cascade-exemption.

These tests pin the red→green on the live path-2 (stash preservation) AND a
direct classifier assert for all six markers, plus a false-match guard that a
bare "contract"-ish token is NOT swept into the bucket.
"""
from __future__ import annotations

from v2.agents.exhaustion_error import exhaustion_error, stash_last_real_error
from v2.orchestration.spec_pipeline_v2 import _classify_failure_cause

# A representative producer-missing directive, as producer_completeness.redo_directive
# emits it (its first token is the stable marker; the body follows).
_PRODUCER_MISSING = (
    "CONTRACT_PRODUCER_MISSING — you are the PRODUCER for the endpoint(s) below, "
    "but your changes do NOT implement them.\n"
    "- BUILD: POST /api/courses/course  (contract `c1`)  (you built NOTHING for it)"
)

# All six REDO_MARKERS family directives (first-token marker shown in context).
_SIX_MARKER_ERRORS = (
    _PRODUCER_MISSING,
    "CONTRACT_ROUTE_LOCK_VIOLATION — your code used a route that does NOT match the contract",
    "CONTRACT_ESCALATED — the contract(s) you flagged CONTRACT_INVALID were upheld",
    "ROUTE_COHERENCE_VIOLATION — you RENAMED/REMOVED a backend route a sibling calls",
    "SELECTOR_COHERENCE_VIOLATION — you changed a default/mode selector the view never renders",
    "ROUTE_NOT_SERVED — this project calls backend route(s) that NO project serves",
)


def _unknown_classifier(_err: str) -> str:
    """Stand-in for the PRE-FIX classifier: these markers matched nothing, so
    they all read 'unknown'. Used to reproduce the RED blind-spot behavior."""
    return "unknown"


# ── RED: the pre-fix world ───────────────────────────────────────────────────
def test_red_contract_directive_was_dropped_and_blind():
    """RED: when the classifier can't bucket the directive (its pre-fix state),
    the cross-attempt stash refuses to preserve it, so an empty final error
    collapses to the bare literal — the 'unknown' blind spot the founder hits."""
    stash = stash_last_real_error(None, 0, _PRODUCER_MISSING, _unknown_classifier)
    assert stash == {}  # dropped: "unknown" is in _SKIP_CAUSES
    assert exhaustion_error("", stash.get("0")) == "exhausted retries"
    assert _classify_failure_cause("exhausted retries") == "unknown"


# ── GREEN: after the fix ─────────────────────────────────────────────────────
def test_green_producer_missing_classifies_executor_no_writes():
    """GREEN: the real classifier now attributes the producer-missing directive
    to the executor instead of the blind bucket."""
    assert _classify_failure_cause(_PRODUCER_MISSING) == "executor_no_writes"


def test_green_contract_directive_preserved_across_exhaustion():
    """GREEN (the LIVE path-2): with the real classifier the directive is now
    attributable, so the stash PRESERVES it across attempts; an empty final
    error then falls back to it and classifies as a real executor cause — no
    more collapse to 'exhausted retries'/unknown."""
    stash = stash_last_real_error(None, 0, _PRODUCER_MISSING, _classify_failure_cause)
    assert stash.get("0", "").startswith("CONTRACT_PRODUCER_MISSING")
    terminal = exhaustion_error("", stash.get("0"))
    assert terminal.startswith("CONTRACT_PRODUCER_MISSING")
    assert _classify_failure_cause(terminal) == "executor_no_writes"


def test_green_all_six_redo_markers_attributed_to_executor():
    """GREEN: every member of the REDO_MARKERS family is lifted out of 'unknown'
    and attributed to the executor (owner=('executor','squad'))."""
    for err in _SIX_MARKER_ERRORS:
        assert _classify_failure_cause(err) == "executor_no_writes", err[:40]


# ── Regression guard: no bare-"contract" over-match ──────────────────────────
def test_benign_contract_mention_not_swept_into_bucket():
    """A benign error merely MENTIONING a contract-ish token (not a gate redo
    directive) must NOT be swept into executor_no_writes — we match the specific
    marker tokens, never the bare 'contract_' prefix (the 2026-09-06
    CONTRACT_STATUS_ENUM false-match lesson)."""
    assert _classify_failure_cause("ContractStatusEnum value updated in the model") != "executor_no_writes"
    assert _classify_failure_cause("updated contract_status_enum column default") != "executor_no_writes"
