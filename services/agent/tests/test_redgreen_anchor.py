"""test_redgreen_anchor — SQUAD_LINE_AUDIT Subsystem 5 #5.

"redgreen parent=HEAD^1 corrupts the delta on accumulated branches." HEAD^1 is
only the second-to-last commit, so on a multi-commit branch (a multi-todo spec
or a multi-commit fix) `parent..HEAD` captures ONLY the last commit — the red
side is already partly fixed and the generated test can't reproduce the bug
(false 'inconclusive'). Fix: anchor at the branch's PRE-SPEC base via
`git merge-base HEAD <default-branch>`, falling back to HEAD^1 only when the
base can't be resolved.

Part 3 of the activating-proof work. Applied to BOTH redgreen probes (the shadow
redgreen + the reproduce-verify gate); the shadow probe also gets the spec-keyed
checkout fix (sibling of #381).
"""
import ast
import pathlib
import types

_AGENT = pathlib.Path(__file__).resolve().parents[1]
_V2 = (_AGENT / "v2" / "orchestration" / "spec_pipeline_v2.py").read_text()


def _mk(returncode=0, stdout=""):
    return types.SimpleNamespace(returncode=returncode, stdout=stdout)


# ── the anchor resolver (pure fn, behavioural) ───────────────────────────────
def _load_parent_fn():
    import pytest
    pytest.importorskip("structlog")
    from v2.orchestration.spec_pipeline_v2 import _redgreen_parent_sha
    return _redgreen_parent_sha


def test_anchors_at_merge_base_not_head_parent():
    fn = _load_parent_fn()
    BASE = "b" * 40
    HEAD = "h" * 40

    def git(*args):
        if args[:1] == ("symbolic-ref",):
            return _mk(0, "origin/main\n")
        if args[:2] == ("merge-base", "HEAD"):
            return _mk(0, BASE + "\n")
        if args == ("rev-parse", "HEAD"):
            return _mk(0, HEAD + "\n")
        return _mk(1, "")
    # returns the fork point, NOT HEAD^1
    assert fn(git) == BASE


def test_falls_back_to_head_parent_when_no_base_branch():
    fn = _load_parent_fn()
    P1 = "p" * 40

    def git(*args):
        if args[:1] == ("symbolic-ref",):
            return _mk(1, "")           # no origin/HEAD
        if args[:1] == ("rev-parse",) and args[1:2] == ("--verify",):
            return _mk(1, "")           # no origin/main|master
        if args == ("rev-parse", "HEAD^1"):
            return _mk(0, P1 + "\n")
        return _mk(1, "")
    assert fn(git) == P1


def test_degenerate_merge_base_equals_head_falls_back():
    fn = _load_parent_fn()
    HEAD = "h" * 40
    P1 = "p" * 40

    def git(*args):
        if args[:1] == ("symbolic-ref",):
            return _mk(0, "origin/main\n")
        if args[:2] == ("merge-base", "HEAD"):
            return _mk(0, HEAD + "\n")   # == HEAD → degenerate
        if args == ("rev-parse", "HEAD"):
            return _mk(0, HEAD + "\n")
        if args == ("rev-parse", "HEAD^1"):
            return _mk(0, P1 + "\n")
        return _mk(1, "")
    assert fn(git) == P1


# ── the wiring (source — both probes use the resolver, not HEAD^1) ───────────
def test_both_probes_use_the_resolver():
    # three call sites (shadow redgreen + reproduce-verify gate + the honest-
    # completion stub-verdict diff) — all go through the resolver, not raw HEAD^1
    assert _V2.count("_redgreen_parent_sha(_git)") == 3
    # the raw HEAD^1 rev-parse only survives inside the resolver's fallback
    assert _V2.count('_git("rev-parse", "HEAD^1")') == 0


def test_shadow_probe_is_spec_keyed():
    fn = _fn_src("_shadow_redgreen_blocking")
    assert 'workspace_pool.workspace_path(spec_id, project_id)' in fn
    assert 'workspace_path(sid, project_id)' not in fn


def _fn_src(name: str) -> str:
    for node in ast.walk(ast.parse(_V2)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return ast.get_source_segment(_V2, node)
    raise AssertionError(f"{name} not found")
