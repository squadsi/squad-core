"""test_grounding_ranking — SQUAD_LINE_AUDIT Subsystem 2 #5.

"Planner pre-grounding: keyword-only, recency-ranked, 25-cap, never vector,
silent '' on miss." The three fixes:
  1. atlas.db.semantic() — cosine top-k meaning search (was Phase-4 dead code),
     merged into Lever-A so a todo whose wording misses every symbol NAME still
     grounds semantically.
  2. Mandatory FOUND-NOTHING block — a silent "" read to the planner as "no
     grounding needed" and it invented paths (the #1 empty-plan root). Now the
     empty result is stated explicitly with a verify-don't-assume directive.
  3. Fail-open — semantic() returns [] when embeddings are unavailable, so the
     merge can only ADD recall, never regress the keyword path.

Source-text + AST assertions only — immune to the full-suite sys.modules
pollution that stubs atlas.embeddings (see test_no_hardcoded_max_tokens header).
"""
import ast
import pathlib

_AGENT = pathlib.Path(__file__).resolve().parents[1]
_PG = (_AGENT / "atlas" / "planner_grounding.py").read_text()
_DB = (_AGENT / "atlas" / "db.py").read_text()


# ── 1. semantic() exists + is wired into Lever A ─────────────────────────────
def test_semantic_search_exists_in_atlas_db():
    assert "def semantic(" in _DB
    # meaning search over the multi-vector cosine distance
    assert "description_embedding <=> %s::vector" in _DB
    assert "embed_text" in _DB


def test_lever_a_merges_semantic_hits():
    assert "from .db import semantic as _atlas_semantic" in _PG
    assert "_atlas_semantic(" in _PG
    # merged under the same dedup + 25-cap as the keyword hits
    seg = _PG[_PG.find("Cosine top-k merge"):_PG.find("Mandatory FOUND-NOTHING")]
    assert "seen_ids" in seg and ">= 25" in seg


# ── 2. mandatory found-nothing block (no silent "") ──────────────────────────
def test_found_nothing_block_replaces_silent_empty():
    seg = _PG[_PG.find("def _lever_a_pregrounding"):
              _PG.find("def _lever_b_url_table_resolution")]
    assert "NO INDEXED SYMBOLS MATCHED" in seg
    assert "Do NOT assume" in seg or "VERIFY each" in seg
    # the no-match path now SPEAKS — only the input-guard early returns stay ""
    assert seg.count('return ""') <= 2


# ── 3. fail-open by STRUCTURE (AST — immune to sys.modules pollution) ────────
def _semantic_fn() -> ast.FunctionDef:
    for node in ast.walk(ast.parse(_DB)):
        if isinstance(node, ast.FunctionDef) and node.name == "semantic":
            return node
    raise AssertionError("semantic() not found in atlas/db.py")


def test_semantic_is_structurally_fail_open():
    fn = _semantic_fn()
    # every except handler in semantic() returns [] (never re-raises, never
    # swallows into a partial result) → callers always get a clean degrade.
    handlers = [n for n in ast.walk(fn) if isinstance(n, ast.ExceptHandler)]
    assert handlers, "semantic() must guard its embedding/DB work"
    for h in handlers:
        returns = [s for s in ast.walk(h) if isinstance(s, ast.Return)]
        assert returns, "each except must return (fail-open), not fall through"
        for r in returns:
            assert isinstance(r.value, ast.List) and not r.value.elts, \
                "fail-open except must `return []`"


def test_semantic_guards_empty_inputs_before_any_io():
    # the empty-input guard returns [] before importing embeddings / hitting DB
    fn = _semantic_fn()
    # skip the docstring (body[0]) → first real statement is the input guard
    body = [s for s in fn.body
            if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))]
    first = body[0]
    assert isinstance(first, ast.If)
    ret = first.body[0]
    assert isinstance(ret, ast.Return)
    assert isinstance(ret.value, ast.List) and not ret.value.elts
