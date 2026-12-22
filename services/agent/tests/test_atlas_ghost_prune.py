"""test_atlas_ghost_prune — SQUAD_LINE_AUDIT Subsystem 2 #1.

"Atlas rows NEVER deleted — ghost symbols + stale line numbers presented as
truth (delete_project has zero callers; line-shift creates a NEW row)."

The fix is a per-pass DELTA-DELETE wired into extract_for_repo:
  • upsert_node's conflict key includes COALESCE(line_start,0), so a symbol that
    MOVES lines upserts a NEW row and orphans the old one (a ghost). upsert also
    bumps indexed_at=NOW() on conflict, so every CURRENT symbol is fresh.
  • After the pass, delete rows whose indexed_at predates the pass — the ghosts.
  • SAFETY: scoped to files FULLY re-indexed this pass. A crashed extractor
    (continue) or any failed upsert marks the file NOT prune-eligible, so a
    partial/failed pass deletes NOTHING. This is the whole point — a wrong move
    here would wipe live grounding for every tenant.

Source-text + AST assertions only — immune to full-suite sys.modules pollution.
"""
import ast
import pathlib

_AGENT = pathlib.Path(__file__).resolve().parents[1]
_DB = (_AGENT / "atlas" / "db.py").read_text()
_EX = (_AGENT / "atlas" / "extractors" / "__init__.py").read_text()


# ── the delete primitive: stale-only, scoped, guarded ────────────────────────
def _fn(src: str, name: str) -> ast.FunctionDef:
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"{name} not found")


def test_delete_primitive_is_stale_only_and_scoped():
    fn = _fn(_DB, "delete_stale_nodes_after_pass")
    body = ast.get_source_segment(_DB, fn)
    # deletes ONLY rows older than the pass, scoped to the given files + project
    assert "indexed_at < %s" in body
    assert "file_path = ANY(%s)" in body
    assert "workspace_id = %s" in body and "project_id = %s" in body
    # never a blanket DELETE of the file/project
    assert "DELETE FROM project_atlas" in body


def test_delete_primitive_refuses_unbounded_scope():
    # empty file_paths OR None `before` → return 0 BEFORE any DELETE (else the
    # scope would broaden to a mass delete).
    fn = _fn(_DB, "delete_stale_nodes_after_pass")
    body = ast.get_source_segment(_DB, fn)
    assert "if not fps or before is None:" in body
    guard_i = body.find("if not fps or before is None:")
    delete_i = body.find("DELETE FROM project_atlas")
    assert 0 < guard_i < delete_i, "the guard must precede the DELETE"


# ── the wiring: prune ONLY fully-reindexed files, never on a bad pass ────────
def test_extract_captures_pass_start_timestamp():
    assert "_pass_start" in _EX
    assert "SELECT NOW()" in _EX


def test_partial_or_crashed_file_is_not_prune_eligible():
    # 2026-12-22: the per-file pass moved to _extract_files (parallel summaries)
    body = ast.get_source_segment(_EX, _fn(_EX, "_extract_files"))
    # a per-row upsert failure flips the file's ok flag False
    assert "ok_all = ok_all and ok" in body
    # only a clean, non-empty file is added to the prune set
    assert "if ok_all and futs:" in body
    assert "fully_indexed.append(rel_path)" in body
    # the crashed-extractor path `continue`s BEFORE the append (no eligibility)
    assert "continue" in body
    assert "_fully_indexed" in ast.get_source_segment(_EX, _fn(_EX, "extract_for_repo"))


def test_prune_call_is_guarded_by_timestamp_and_eligible_files():
    ex = _fn(_EX, "extract_for_repo")
    body = ast.get_source_segment(_EX, ex)
    assert "if _pass_start is not None and _fully_indexed:" in body
    assert "delete_stale_nodes_after_pass(" in body
    # it feeds ONLY the fully-indexed set + the pass-start timestamp
    call_i = body.find("delete_stale_nodes_after_pass(")
    seg = body[call_i:call_i + 400]
    assert "file_paths=_fully_indexed" in seg
    assert "before=_pass_start" in seg


def test_prune_is_best_effort_never_fails_reindex():
    ex = _fn(_EX, "extract_for_repo")
    body = ast.get_source_segment(_EX, ex)
    prune_i = body.find("if _pass_start is not None and _fully_indexed:")
    seg = body[prune_i:]
    assert "ghost-prune failed" in seg  # the failure is caught + logged, not raised
