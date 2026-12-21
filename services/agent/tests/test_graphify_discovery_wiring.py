"""2026-10-16 — graphify grounding WIRED into discovery, shipped ON + ON-SAFE.

Before falling back to the canned "which page?", discovery localizes the request in
the code graph and, when it grounds, replies with what it found. fable's ON-safety
revisions are asserted here (off-loop, budget, only-cloned, filter-safe reply, cleanup,
real code default). Source assertions — both files import the v2.* chain (no standalone
load on py3.9); the pure graphify_grounding engine has its own behavioral tests.
"""
from __future__ import annotations

import os

_AGENT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel: str) -> str:
    return open(os.path.join(_AGENT, rel), encoding="utf-8").read()


# ── the grounding module ──────────────────────────────────────────────────
def test_module_builds_graph_cached_and_never_raises():
    s = _read("v2/graphify_discovery.py")
    assert '["graphify", "extract", ".", "--code-only"]' in s
    assert "timeout=_BUILD_TIMEOUT_S" in s and "_GRAPH_TTL_S" in s
    assert "except FileNotFoundError" in s and "cli_missing" in s
    assert "subprocess.TimeoutExpired" in s


def test_graph_refresh_is_tied_to_repo_head_not_a_clock():
    # founder: refresh when the code is re-indexed / new commits land, not on a 24h timer
    s = _read("v2/graphify_discovery.py")
    assert "def _repo_head_sha" in s and '["git", "rev-parse", "HEAD"]' in s
    # cache valid only when it was built for the CURRENT HEAD (sha sidecar)
    assert "_read_sidecar(sidecar) == head" in s
    assert 'fh.write(head)' in s   # stamps the commit the graph was built for


def test_module_cleans_working_tree_and_excludes_artifacts():
    # fable R5: a stray graphify-out/ in the reused clone could land in a customer PR
    s = _read("v2/graphify_discovery.py")
    assert "shutil.rmtree(outdir, ignore_errors=True)" in s and "finally:" in s
    assert "graphify-out/" in s and ".git" in s and "info" in s and "exclude" in s


def test_module_runs_graph_load_off_the_event_loop():
    # fable R3: json.load of a huge graph must not block the loop
    s = _read("v2/graphify_discovery.py")
    assert "asyncio.to_thread(ensure_graph" in s
    assert "asyncio.to_thread(lambda p=gp: localize" in s


def test_localize_is_off_loop_budgeted_and_only_already_cloned():
    s = _read("v2/orchestration/spec_orchestrator.py")
    loc = s.split("async def _graphify_localize", 1)[1].split("\n    def ", 1)[0]
    assert "asyncio.to_thread(self._resolve_cloned_repo_paths" in loc   # R3 off-loop resolution
    assert "asyncio.wait_for(" in loc and "SQ_GRAPHIFY_TOTAL_BUDGET_S" in loc  # R4 total budget
    assert "asyncio.TimeoutError" in loc and "return {}" in loc
    res = s.split("def _resolve_cloned_repo_paths", 1)[1].split("\n    async def ", 1)[0]
    assert "mgr.is_cloned(alias)" in res and "continue" in res         # R4 never clone inline
    assert "mgr._get_repo_path(alias)" in res                          # R4 re-review: no inline pull/reset


def test_grounded_question_uses_stems_not_basenames_with_extensions():
    # fable R2 (re-review): a basename WITH extension (.ts/.cs) trips the filter → emit
    # the STEM. Behavioural proof the filter accepts it: test_graphify_question_filter.
    s = _read("v2/orchestration/spec_orchestrator.py")
    gq = s.split("def _graphify_grounded_question", 1)[1].split("\n    def ", 1)[0]
    assert '.split(".")[0]' in gq and "[:299]" in gq   # file STEM (no extension) + length cap
    assert 'h.get("symbol")' in gq and "فهمت طلبك" in gq
    assert "_re.sub" in gq                             # per-label sanitize (strip path tokens)


def test_budget_and_other_flags_registered():
    reg = _read("flags/registry.json")
    for f in ("SQ_GRAPHIFY_GRAPH_TTL_S", "SQ_GRAPHIFY_BUILD_TIMEOUT_S", "SQ_GRAPHIFY_TOTAL_BUDGET_S"):
        assert f'"{f}"' in reg


def test_agent_image_installs_pinned_graphify_cli():
    # graphifyy is pinned in requirements.txt and installed (with its deps)
    # from the hashed requirements.lock — no ad-hoc pip line in the Dockerfile.
    df = _read("Dockerfile")
    assert "--require-hashes -r requirements.lock" in df
    assert "pip install --no-cache-dir graphifyy" not in df
    assert "graphifyy==0.9.91" in _read("requirements.txt")
    assert "graphifyy==0.9.91 " in _read("requirements.lock")
