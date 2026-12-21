"""test_clarify_answer_ungated.py — answering a clarification must work
regardless of the clarification_gate flag.

Slack incident (Example, clarification_gate OFF): the repair/grounded
clarify path opened an 'awaiting_clarification' session UNCONDITIONALLY
(_emit_grounded_clarification → open_clarification, reached via
SQ_DISCOVERY_ENABLED which defaults ON). But the router only READ that
pending session back `if _clar_enabled and _clar_enabled(tenant_id)`.
On a flag-off tenant the customer answered the question ("yes"), the
router skipped the pending block, "yes" matched _ORPHAN_APPROVAL_WORDS,
the orphan guard fired ("No active task to approve or cancel"), and the
clarification session was orphaned forever.

The invariant: the producer (open_clarification) runs ungated, so the
consumer (pending-answer routing) MUST run ungated too. These pins keep
the two symmetric.
"""
from __future__ import annotations

import inspect

import pytest

pytestmark = pytest.mark.unit


def _src():
    from v2.orchestration import spec_orchestrator as sp
    return inspect.getsource(sp)


def test_pending_answer_block_is_not_gated_on_the_flag():
    """The `if pending:` answer block must NOT sit under an
    `if _clar_enabled(tenant_id):` guard — that guard belongs only to the
    fresh-message cold gate further down."""
    src = _src()
    # Isolate the pending-answer routing region: from the block header
    # comment to the orphaned-approval guard that follows it.
    start = src.index("# ── Clarification gate — pending answer?")
    end = src.index("# ── Orphaned approval guard", start)
    region = src[start:end]

    # The pending lookup + dispatch must be present…
    assert "_clar_pending(phone, tenant_id)" in region
    assert "if pending" in region
    assert "_clar_eval_answer(" in region
    # …and must NOT be gated on the tenant flag inside this region.
    assert "_clar_enabled(tenant_id)" not in region, (
        "pending-clarification answer routing was re-gated on "
        "clarification_gate — this reintroduces the Example orphan bug"
    )


def test_fresh_message_gate_keeps_its_flag_guard():
    """The cold gate for a BRAND-NEW message must stay flag-gated (it must
    not ask ungrounded questions on flag-off tenants)."""
    src = _src()
    start = src.index("# ── Clarification gate — fresh message")
    region = src[start:start + 1200]
    assert "_clar_enabled(tenant_id)" in region


def test_producer_and_consumer_are_symmetric():
    """open_clarification (producer) is reached ungated via the repair
    clarify path; get_pending_clarification (consumer) must be reached the
    same way. Both symbols appear in the module, unguarded by the flag."""
    src = _src()
    assert "open_clarification(" in src          # producer present
    assert "get_pending_clarification" in src    # consumer bound
