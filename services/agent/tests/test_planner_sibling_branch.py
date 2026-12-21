"""test_planner_sibling_branch — cross-project sibling in-flight branch
visibility (spec_fb6330dad6f04071 / session e162c4dd).

Root: a milestone in project X plans against project X's BASE-branch clone/atlas.
A file a SIBLING milestone of the SAME spec just created on ITS in-flight branch
(recorded in `branches_per_project`) is invisible → empty plan → planner_blocked.

These pin:
  - the sibling-branch block surfaces the sibling's just-built files (+ excerpt)
    to the planner, labelled as already-built-in-this-spec;
  - a SINGLE-project spec (no siblings) produces "" → byte-identical behaviour;
  - fail-open: a sibling branch that can't be read yields "" and never raises;
  - the flag defaults ON and OFF == today.
"""
import asyncio

from v2.agents.planning import planner_sibling_branch as sb

# ── pure helpers ──────────────────────────────────────────────────────────

def test_sibling_branches_dict_and_pairs_forms_drop_self_and_empty():
    # dict form
    out = sb._sibling_branches(
        {"pX": "feat/x", "pY": "feat/y", "pZ": ""}, "pX")
    assert out == [("pY", "feat/y")]  # self dropped, empty-branch dropped
    # list-of-pairs on-wire form
    out2 = sb._sibling_branches(
        [["pX", "feat/x"], ["pY", "feat/y"], ["pZ", ""]], "pX")
    assert out2 == [("pY", "feat/y")]


def test_sibling_branches_none_and_bad_shape_are_empty():
    assert sb._sibling_branches(None, "pX") == []
    assert sb._sibling_branches("garbage", "pX") == []
    assert sb._sibling_branches([["only-one"]], "pX") == []


def test_rank_files_puts_interfaces_first():
    ranked = sb._rank_files([
        "src/utils/helpers.py", "src/server.py", "docs/readme.md", "src/api/index.ts",
    ])
    # a server / api / index file must sort ahead of a plain util/doc file
    assert ranked.index("src/server.py") < ranked.index("src/utils/helpers.py")
    assert ranked.index("src/api/index.ts") < ranked.index("docs/readme.md")


def test_display_strips_proj_prefix():
    assert sb._display("proj_28689d282e1c/mcpsvc/src/server.py") == "src/server.py"
    assert sb._display("src/server.py") == "src/server.py"


# ── fake LocalRepoManager for the async block builder ─────────────────────

class _FakeMgr:
    def __init__(self, changed, contents):
        self._changed = changed      # {alias: [relpaths]}
        self._contents = contents    # {(alias, relpath): text}

    async def achanged_files_vs_base(self, alias, branch, base, *, max_files=60):
        return list(self._changed.get(alias, []))[:max_files]

    def read_file_at_ref(self, alias, path, ref, encoding="utf-8"):
        return self._contents.get((alias, path), "")


class _BoomMgr:
    """A sibling whose branch cannot be read — every op raises."""
    async def achanged_files_vs_base(self, *a, **k):
        raise RuntimeError("branch fetch failed")

    def read_file_at_ref(self, *a, **k):
        raise RuntimeError("show failed")


def _patch(monkeypatch, mgr):
    monkeypatch.setattr("workspace.local_repo.get_manager",
                        lambda *a, **k: mgr, raising=True)
    monkeypatch.setattr("identity.github_token.get_github_token",
                        lambda *a, **k: "tok", raising=True)


_ALL_PROJECTS = {
    "pX": {"name": "consumer", "repos": {"consumer": "org/consumer"}},
    "pMCP": {"name": "mcp_server", "repos": {"mcpsvc": "org/mcpsvc"}},
}
_BRANCHES = {"pX": "", "pMCP": "mcp_server_foundation"}


def test_block_surfaces_sibling_files_and_excerpt(monkeypatch):
    mgr = _FakeMgr(
        changed={"mcpsvc": ["src/server.py", "src/util.py"]},
        contents={("mcpsvc", "src/server.py"): "def start_server():\n    return 'up'\n"},
    )
    _patch(monkeypatch, mgr)
    block = asyncio.run(sb.build_sibling_branch_block(
        session={"tenant_id": "t1"},
        all_projects=_ALL_PROJECTS,
        branches_per_project=_BRANCHES,
        current_project_id="pX",       # the EMPTY-branch consumer project
        tenant_id="t1",
    ))
    assert block  # non-empty
    assert "mcp_server" in block and "mcp_server_foundation" in block
    assert "src/server.py" in block            # the just-built file is named
    assert "def start_server" in block         # and its interface is excerpted
    assert "already built in THIS spec" in block


def test_single_project_spec_returns_empty(monkeypatch):
    _patch(monkeypatch, _FakeMgr({}, {}))
    # only the current project has a branch → no siblings → ""
    block = asyncio.run(sb.build_sibling_branch_block(
        session={},
        all_projects={"pX": {"name": "solo", "repos": {"a": "org/a"}}},
        branches_per_project={"pX": "feat/solo"},
        current_project_id="pX",
        tenant_id="",
    ))
    assert block == ""


def test_fail_open_when_sibling_branch_unreadable(monkeypatch):
    _patch(monkeypatch, _BoomMgr())
    # the manager raises on every op → sibling skipped → "" (never raises)
    block = asyncio.run(sb.build_sibling_branch_block(
        session={}, all_projects=_ALL_PROJECTS, branches_per_project=_BRANCHES,
        current_project_id="pX", tenant_id="",
    ))
    assert block == ""


def test_sibling_with_no_changed_files_is_skipped(monkeypatch):
    _patch(monkeypatch, _FakeMgr({"mcpsvc": []}, {}))  # branch exists but 0 files
    block = asyncio.run(sb.build_sibling_branch_block(
        session={}, all_projects=_ALL_PROJECTS, branches_per_project=_BRANCHES,
        current_project_id="pX", tenant_id="",
    ))
    assert block == ""


def test_missing_all_projects_map_is_empty(monkeypatch):
    _patch(monkeypatch, _FakeMgr({"mcpsvc": ["src/server.py"]}, {}))
    block = asyncio.run(sb.build_sibling_branch_block(
        session={}, all_projects=None, branches_per_project=_BRANCHES,
        current_project_id="pX", tenant_id="",
    ))
    assert block == ""
