"""P1.4 radical fix — deterministic source pre-read for the planner.

Guarantees:
- Candidate files are pulled from discovery grounding in priority order
  (root-cause file, then component-inventory evidence, then design tokens),
  de-duplicated, and path-normalized.
- Default ON (2026-09-12) — the bridge shipped dark in 2026-07-15 and was never
  turned on, which left planners blind (the #1 "revising" cause). An explicit
  flag override still turns it off per-tenant.
- Never raises (bad session shapes / missing repos fail closed to "").
"""
import asyncio
import os

import flags
from v2.orchestration import planner_preread as pp


def test_default_is_on():
    # regression guard: the enablement is the fix — a silent flip back to
    # default=False would re-blind the planner. Pin it at the source.
    src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "v2", "orchestration", "planner_preread.py"),
               encoding="utf-8").read()
    assert 'is_on("planner_preread", tenant_id=tenant_id or None, default=True)' in src


def test_candidate_relpaths_strips_proj_and_label():
    # THE root-cause fix: discovery evidence is 'proj_<id>/<label>/<relpath>' but
    # read_file wants repo-relative — silent 404s left the planner blind for months.
    # The repo-relative path must be the FIRST candidate tried.
    assert pp._candidate_relpaths(
        "proj_27940e9afbc2/v1API/MAS.APII/Controllers/X.cs", "v1API"
    )[0] == "MAS.APII/Controllers/X.cs"
    assert pp._candidate_relpaths(
        "proj_7a66add3f9f1/Studyportal/src/app/x.ts", "Studyportal"
    )[0] == "src/app/x.ts"


def test_candidate_relpaths_passthrough_repo_relative():
    # a root_cause.file is already repo-relative (no proj_ prefix) → unchanged,
    # and its first segment is NOT stripped (no evidence-shape assumption).
    assert pp._candidate_relpaths("MAS.Services/Services/X.cs", "v1API") == [
        "MAS.Services/Services/X.cs"
    ]


def test_candidate_relpaths_label_mismatch_still_resolves():
    # 2026-09-14 root fix: when discovery's <label> differs from the project's
    # repos alias key, the OLD single-return kept the label segment → read 404'd →
    # planner blind. Now the 2nd segment is stripped UNCONDITIONALLY (it is always
    # the repo label), so the correct repo-relative path is offered FIRST even
    # when the alias does not match the label.
    cands = pp._candidate_relpaths("proj_ab12cd/Studyportal/src/app/a.ts", "frontend")
    assert cands[0] == "src/app/a.ts", cands
    # a wrong candidate can only 404 and fall through — it can never read the
    # wrong file — so the proj-stripped remainder is retained as a last resort.
    assert "Studyportal/src/app/a.ts" in cands


def test_candidate_files_priority_and_dedup():
    session = {"data": {
        "discovery_root_cause": {"file": "src/a.cs"},
        "discovery_component_inventory": [
            {"evidence": [{"file": "src/b.ts"}, "src/c.html"]},
            {"evidence": [{"file": "src/a.cs"}]},  # dup of root-cause
        ],
        "discovery_design_grounding": {"tokens_file_paths": ["/src/_tokens.scss"]},
    }}
    assert pp._candidate_files(session) == [
        "src/a.cs", "src/b.ts", "src/c.html", "src/_tokens.scss",
    ]


def test_candidate_files_empty_shapes():
    assert pp._candidate_files({}) == []
    assert pp._candidate_files({"data": {}}) == []
    assert pp._candidate_files({"data": {"discovery_component_inventory": "nope"}}) == []


def test_default_off_is_noop(monkeypatch):
    monkeypatch.setattr(flags, "is_on", lambda key, **kw: False)
    out = asyncio.run(
        pp.build_source_preread_block(
            session={"data": {"discovery_root_cause": {"file": "src/a.cs"}}},
            project={"repos": {"api": "org/api"}}, project_id="p1", tenant_id="t1",
        )
    )
    assert out == ""


def test_never_raises_on_flag_error(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("flag store down")
    monkeypatch.setattr(flags, "is_on", boom)
    out = asyncio.run(
        pp.build_source_preread_block(
            session={}, project={}, project_id="", tenant_id="",
        )
    )
    assert out == ""


def test_on_but_no_candidates_is_empty(monkeypatch):
    monkeypatch.setattr(flags, "is_on", lambda key, **kw: True)
    out = asyncio.run(
        pp.build_source_preread_block(
            session={"data": {}}, project={"repos": {"api": "org/api"}},
            project_id="p1", tenant_id="t1",
        )
    )
    assert out == ""


def test_aliases_label_first_prefers_evidence_repo():
    # label-first ordering (fable fix): the repo whose alias key OR repo full-name
    # tail matches the evidence LABEL is tried before others, so a same-named file
    # in another repo cannot be injected as authoritative.
    assert pp._aliases_label_first(
        "proj_ab12cd/Studyportal/src/app/x.ts",
        ["admin", "Studyportal"], {"admin": "org/admin", "Studyportal": "org/Studyportal"},
    )[0] == "Studyportal"
    # matches via the repo full-name tail even when the alias KEY differs
    assert pp._aliases_label_first(
        "proj_ab12cd/Studyportal/src/app/x.ts",
        ["admin", "front"], {"admin": "org/admin", "front": "org/Studyportal"},
    )[0] == "front"
    # no proj_ prefix (root-cause / relative) → order unchanged
    assert pp._aliases_label_first("src/a.ts", ["a", "b"], {}) == ["a", "b"]


def test_wrong_repo_not_injected_end_to_end(monkeypatch):
    # RED→GREEN: two repos both hold 'src/app/x.ts'; evidence label is 'portal'.
    # Dict order would read admin's copy first; label-first must inject PORTAL's.
    monkeypatch.setattr(flags, "is_on", lambda key, **kw: True)
    import identity.github_token as ght
    import workspace.local_repo as lr
    monkeypatch.setattr(ght, "get_github_token", lambda **kw: "", raising=False)

    class _FakeMgr:
        async def aensure_repo(self, alias):
            return True

        def read_file(self, alias, rel):
            if rel == "src/app/x.ts":
                return f"// from {alias}\nexport class X {{}}\n"
            raise FileNotFoundError(rel)

    monkeypatch.setattr(lr, "get_manager", lambda *a, **k: _FakeMgr(), raising=False)

    out = asyncio.run(pp.build_source_preread_block(
        session={"data": {"discovery_component_inventory": [
            {"evidence": ["proj_ab12cd/portal/src/app/x.ts"]}]}},
        project={"repos": {"admin": "org/admin", "portal": "org/portal"}},
        project_id="p1", tenant_id="t1",
    ))
    assert "from portal" in out and "from admin" not in out


def test_label_mismatch_file_is_read_end_to_end(monkeypatch):
    # RED→GREEN root proof (spec_75851215 shape): discovery labelled the repo
    # 'Studyportal' but the project's repos alias KEY is 'frontend'. The OLD
    # single-return kept the 'Studyportal/' segment → read_file 404 → "" → the
    # planner reached planning BLIND and confabulated "I have not read x.ts".
    # Now the file resolves and its contents are injected.
    monkeypatch.setattr(flags, "is_on", lambda key, **kw: True)
    import identity.github_token as ght
    import workspace.local_repo as lr
    monkeypatch.setattr(ght, "get_github_token", lambda **kw: "", raising=False)

    class _FakeMgr:
        async def aensure_repo(self, alias):
            return True

        def read_file(self, alias, rel):
            if alias == "frontend" and rel == "src/app/x.ts":
                return "import { Component } from '@angular/core';\nexport class Foo {}\n"
            raise FileNotFoundError(rel)

    monkeypatch.setattr(lr, "get_manager", lambda *a, **k: _FakeMgr(), raising=False)

    out = asyncio.run(pp.build_source_preread_block(
        session={"data": {"discovery_component_inventory": [
            {"evidence": ["proj_ab12cd/Studyportal/src/app/x.ts"]}]}},
        project={"repos": {"frontend": "org/frontend"}},
        project_id="p1", tenant_id="t1",
    ))
    assert "src/app/x.ts" in out and "export class Foo" in out
