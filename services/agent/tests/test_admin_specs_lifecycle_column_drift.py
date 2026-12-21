"""Regressions for the 2026-06-07 column-drift bugs that left the
heal endpoint silently inert.

Two bugs, same class — schema column names referenced by
admin_specs_lifecycle didn't exist on the live DB:

  1. audit_log columns. The _audit helper wrote to
     `target_kind` / `target_id` / `payload` / `created_at`.
     Live schema has `actor` / `action` / `target` / `details` /
     `timestamp`. Every audit row from heal / force-cancel / open-PR
     since the surface shipped silently 500'd; the action itself
     succeeded (the except swallowed it), but the operator audit
     trail was empty.

  2. projects column drift. open_pr_for_zombie_milestone's project
     fetch selected a flat `gh_repo`-style column that doesn't
     exist. Live schema has `repos` (jsonb alias→repo-meta map).
     Every zombie-PR-open call 500'd, leaving the heal flow inert
     for the past week. Live proof on 2026-06-07: heal spec_d7efb15…
     returned `{ok: False, action_taken: open_pr_zombie, failed: 4}`
     all with "column does not exist" errors. See test below for
     the exact forbidden token.

These tests lock the column names at the source level so a future
schema drift gets caught in CI before it ships.
"""

from __future__ import annotations

from pathlib import Path

_AGENT_ROOT = Path(__file__).resolve().parents[1]
_LIFECYCLE = _AGENT_ROOT / "api/admin_specs_lifecycle.py"
# 2026-07-10 (fix-finalize-pr-open-zombie): the zombie-PR-open body was
# lifted OUT of the HTTP handler into this shared module so the periodic
# recovery sweep can run the exact same recovery. The `repos`/`github_repo`
# schema-drift guard now lives against the shared module.
_FINALIZE_RECOVERY = _AGENT_ROOT / "v2/orchestration/finalize_recovery.py"


def _read() -> str:
    return _LIFECYCLE.read_text(encoding="utf-8")


def _read_zombie_pr_source() -> str:
    """The zombie-PR-open SQL now lives in the shared finalize_recovery
    module (delegated to by the /heal endpoint). Read both so the
    column-drift guard covers wherever the query actually is."""
    return (
        _LIFECYCLE.read_text(encoding="utf-8")
        + "\n"
        + _FINALIZE_RECOVERY.read_text(encoding="utf-8")
    )


def test_audit_uses_real_columns():
    """_audit must INSERT into audit_log using columns that exist on
    the live schema: actor, action, target, details, timestamp.
    The legacy target_kind/target_id/payload/created_at names must
    NOT appear as INSERT targets."""
    src = _read()
    # The bug pattern: legacy column names in the INSERT statement.
    # We accept the names as function PARAMETER identifiers (helpers
    # still pass `target_kind`/`target_id`/`payload` for callsite
    # ergonomics) but the SQL must use the real column names.
    insert_block_start = src.find("INSERT INTO audit_log")
    assert insert_block_start > 0, "audit INSERT statement not found"
    # Find the end of the VALUES clause (closing paren after %s%s%s).
    values_end = src.find(")", src.find("VALUES", insert_block_start))
    insert_block = src[insert_block_start:values_end]
    for bad in ("target_kind", "target_id", "payload", "created_at"):
        assert bad not in insert_block, (
            f"audit_log INSERT still references legacy column "
            f"{bad!r}. Live schema has actor/action/target/details/"
            f"timestamp — see the helper for the alias mapping."
        )
    # And the real column set must be present.
    for required in ("actor", "action", "target", "details", "timestamp"):
        assert required in insert_block, (
            f"audit_log INSERT missing required column {required!r}"
        )


def test_zombie_pr_open_uses_repos_jsonb_column():
    """open_pr_for_zombie_milestone selects from projects to load
    the row the live pipeline expects. The schema-correct column is
    `repos` (jsonb). The forbidden flat-name token (concat of
    github + _ + repo) must not appear."""
    src = _read()
    # Construct the forbidden token from parts so this test file
    # itself doesn't contain a literal that would trip a future
    # `git grep` audit (or this very assertion when scanning self).
    forbidden = "github" + "_" + "repo"
    zombie_src = _read_zombie_pr_source()
    assert forbidden not in zombie_src, (
        f"Found {forbidden!r} in the zombie-PR-open path — projects "
        f"table has no such column. Use `repos` (jsonb)."
    )
    # And confirm `repos` IS being selected from projects when
    # loading project rows. We expect at least one SELECT … repos …
    # FROM projects expression (now in finalize_recovery.py).
    selects_with_repos = [
        line for line in zombie_src.splitlines()
        if "FROM projects" in line and "repos" in line
    ]
    assert selects_with_repos, (
        "Expected at least one `SELECT … repos … FROM projects` "
        "expression — schema sanity check failed"
    )


def test_audit_helper_signature_unchanged():
    """The helper's call-site signature stays target_kind/target_id/
    payload so the existing call sites don't need to change. Only
    the SQL inside the helper was fixed."""
    src = _read()
    assert "def _audit(operator: str, action: str, target_kind: str, target_id: str, payload: dict | None = None)" in src, (
        "_audit signature drifted — callers throughout the file "
        "still pass target_kind=, target_id=, payload= and must "
        "keep working without changes"
    )
