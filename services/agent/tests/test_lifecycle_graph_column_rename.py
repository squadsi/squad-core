"""Regression for the 2026-06-04 lifecycle_graph column-name drift fix.

The schema (migration 013_missing_tables.py) created `lifecycle_edges`
with columns `source_node_id` + `target_node_id`. The code in
`memory/lifecycle_graph.py` had always queried `from_node_id` +
`to_node_id` — a latent bug since the table was created. Every call
raised `column "from_node_id" does not exist`, and the daemon-thread
catch in `workspace_updater._bg_lifecycle` swallowed the error
silently.

This regression locks both halves of the fix:
  1. Every SQL site in memory/lifecycle_graph.py uses the schema's
     actual column names.
  2. workspace_updater's daemon-thread catch logs a full traceback
     so future drift can't hide.
"""

from __future__ import annotations

from pathlib import Path

_AGENT_ROOT = Path(__file__).resolve().parents[1]


def _read(rel: str) -> str:
    return (_AGENT_ROOT / rel).read_text(encoding="utf-8")


def test_lifecycle_graph_uses_schema_column_names():
    src = _read("memory/lifecycle_graph.py")
    # The schema column names — these MUST appear.
    assert "source_node_id" in src
    assert "target_node_id" in src
    # The stale names — these MUST NOT appear anywhere in the
    # production file (they're the bug we just removed).
    assert "from_node_id" not in src, (
        "lifecycle_graph.py still references `from_node_id` — that "
        "column does not exist in the schema (migration 013 created "
        "`source_node_id`)."
    )
    assert "to_node_id" not in src, (
        "lifecycle_graph.py still references `to_node_id` — that "
        "column does not exist in the schema (migration 013 created "
        "`target_node_id`)."
    )


def test_lifecycle_graph_creates_table_with_expected_columns():
    """Schema check: migration 013 IS the source of truth — verify the
    DDL we're matching against."""
    src = _read("alembic/versions/013_missing_tables.py")
    assert "CREATE TABLE" in src and "lifecycle_edges" in src
    assert "source_node_id" in src
    assert "target_node_id" in src


def test_workspace_updater_no_longer_swallows_lifecycle_failures():
    """The daemon-thread catch must emit a full traceback so future
    column drift / SQL errors surface immediately. Pre-fix this was a
    bare `print(... e)` that hid the type + stack."""
    src = _read("workspace/workspace_updater.py")
    # Must use traceback.format_exc() so the FULL stack appears.
    assert "traceback.format_exc()" in src or "_lg_tb.format_exc()" in src, (
        "workspace_updater no longer prints a stack trace for "
        "lifecycle failures — future SQL drift would silently break "
        "the lifecycle graph for months again."
    )
    # The new log line must distinguish FAILED so log-grep is reliable.
    assert "Lifecycle build FAILED" in src
