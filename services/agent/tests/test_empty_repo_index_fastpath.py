"""2026-10-17 — empty-repo indexing fast-path.

A literally-empty repo (0 code files) took ~135-161s to "index" in prod
(Example-Academy/superagent, proj_706) because the per-project + workspace LLM
context regeneration ran UNCONDITIONALLY. The fix gates that whole block on
`total_files > 0`. routers/indexing.py imports the v2/indexer chain (not importable on
local py3.9), so this is a source-level guard — the precedent for the other v2 router
tests — ensuring the fast-path isn't silently removed.
"""
from __future__ import annotations

import os

_SRC = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "routers", "indexing.py"), encoding="utf-8").read()


def test_empty_repo_fast_path_guards_the_llm_block():
    # the guard exists
    assert "if total_files == 0:" in _SRC
    # the two expensive LLM steps live under the else (total_files>0) branch — i.e. they
    # come AFTER the empty-repo guard, never run on a 0-file repo
    guard = _SRC.index("if total_files == 0:")
    assert _SRC.index("update_project_context_files", guard) > guard
    assert _SRC.index("regenerate_workspace_files", _SRC.index("else:", guard)) > guard
    # the empty branch still marks context READY (UI doesn't hang on 'generating')
    empty_block = _SRC[guard:_SRC.index("else:", guard)]
    assert "ContextFileStatus.READY" in empty_block
    assert "update_project_context_files" not in empty_block  # no LLM in the empty branch
    assert "regenerate_workspace_files" not in empty_block
