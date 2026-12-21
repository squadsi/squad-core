"""Phase 7 test: planner sees relevant contracts in its prompt.

We can't run the full planner without a real LLM, so this test
exercises the SOURCE-LEVEL guarantees: the contract injection code
exists, references the right session-data keys, and produces the
expected prompt block format.
"""

from __future__ import annotations

from pathlib import Path


def test_planner_injects_contracts_block():
    """Source check: _plan_milestone must contain the contract
    injection block that builds a 'CONTRACTS YOU MUST SATISFY'
    section into planner_context."""
    path = (
        Path(__file__).resolve().parents[1]
        / "v2" / "orchestration" / "spec_pipeline.py"
    )
    src = path.read_text(encoding="utf-8")
    # The injection lives inside _plan_milestone.
    assert "Phase 7: inject cross-todo contracts" in src, (
        "_plan_milestone is missing the Phase 7 contract injection — "
        "planner won't see relevant contracts and will hit the "
        "commit gate without knowing why."
    )
    assert "CONTRACTS YOU MUST SATISFY" in src, (
        "injection block exists but the holy-book heading was "
        "renamed — keep it stable for prompt-cache effectiveness."
    )
    assert "_planner_extra_parts.append" in src, (
        "injection must extend planner_extra_parts so the contract "
        "actually reaches the planner prompt."
    )


def test_planner_filters_contracts_by_party():
    """The injection must filter contracts so a todo only sees the
    contracts IT participates in (as producer or consumer) — not
    every contract in the spec. This keeps the prompt focused and
    keeps unrelated context out of the cache."""
    path = (
        Path(__file__).resolve().parents[1]
        / "v2" / "orchestration" / "spec_pipeline.py"
    )
    src = path.read_text(encoding="utf-8")
    # Anchor on the party-detection pattern.
    assert "_is_party" in src
    assert "producer" in src and "consumers" in src
    assert "todo_idx" in src


def test_planner_reads_contracts_from_session_not_db():
    """Contracts live inside session.data (Phase 1) — NOT in a
    specs.contracts SQL column. Verify the injection reads from
    session.data, not from a DB SELECT."""
    path = (
        Path(__file__).resolve().parents[1]
        / "v2" / "orchestration" / "spec_pipeline.py"
    )
    src = path.read_text(encoding="utf-8")
    # The injection must not SELECT contracts from a column.
    # (We removed that path because the column doesn't exist.)
    assert "SELECT contracts FROM specs" not in src, (
        "injection still queries a `contracts` column that doesn't "
        "exist — contracts live in session.data."
    )
    # Positive check: reads from session.data.
    assert "_ct_session_data = session.get(" in src
