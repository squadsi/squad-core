"""sq-sibbuild 2026-11-24 — Squad's SANDBOX build of a repo whose build files reference a sibling workspace repo.

Acme sso: SSO.csproj → ../AcmeAPI/ACA.Data/ACA.Data.csproj; the CodeBuild preflight zipped sso alone →
CS0246 on every build since 11-22 (sso#57…#64 held draft). integrations/sibling_source.py stages the matched sibling
(shallow, read-only) next to a COPY of the repo; the buildspec runs in the repo's folder; the self-heal edits only
the PR repo. (default on).
"""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import types

import pytest
import yaml

from integrations import sibling_source as sib

CSPROJ = """<Project Sdk="Microsoft.NET.Sdk.Web">
  <PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup>
  <ItemGroup>
    <ProjectReference Include="..\\AcmeAPI\\ACA.Data\\ACA.Data.csproj" />
  </ItemGroup>
</Project>
"""


def _git(d, *a):
    subprocess.run(["git", "-C", str(d), *a], check=True, capture_output=True)


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    (tmp_path / "stage").mkdir()
    monkeypatch.setattr(sib, "_stage_root", lambda: str(tmp_path / "stage"))
    sib._CACHE.clear()
    yield
    sib._CACHE.clear()


@pytest.fixture
def ws(tmp_path):
    """A customer workspace checkout of sso (folder named by project id) + fake remotes of its workspace repos."""
    repo = tmp_path / "spec_pool" / "spec_1" / "proj_sso"
    repo.mkdir(parents=True)
    (repo / "SSO.csproj").write_text(CSPROJ)
    (repo / "Program.cs").write_text("using ACA.Data;\nclass P { DataContext c; }\n")
    _git(repo, "init", "-q")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
    remotes = tmp_path / "remotes"
    api = remotes / "AcmeAPI"
    (api / "ACA.Data").mkdir(parents=True)
    (api / "ACA.Data" / "ACA.Data.csproj").write_text('<Project Sdk="Microsoft.NET.Sdk"></Project>\n')
    (api / "ACA.Data" / "DataContext.cs").write_text("namespace ACA.Data { public class DataContext {} }\n")
    (api / ".git").mkdir()
    (api / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    front = remotes / "Frontend"
    front.mkdir()
    (front / "package.json").write_text('{"name": "front"}')
    calls = []

    def repos_fn(project_id, tenant_id=""):
        return "Acad/sso", [("Acad/Frontend", "main", "p_front"), ("Acad/AcmeAPI", "newversion", "p_api")]

    def clone_fn(gh, branch, dest, pid):
        calls.append((gh, branch, pid))
        shutil.copytree(remotes / gh.split("/")[-1], dest)

    return types.SimpleNamespace(repo=repo, repos_fn=repos_fn, clone_fn=clone_fn, calls=calls)


def _stage(ws, **kw):
    return sib.stage(str(ws.repo), spec_id="spec_1", project_id="proj_sso", tenant_id="t1",
                     repos_fn=ws.repos_fn, clone_fn=ws.clone_fn, **kw)


def test_outside_refs_found_from_the_csproj(ws):
    refs = sib.outside_refs(str(ws.repo))
    assert [r["target"] for r in refs] == ["../AcmeAPI/ACA.Data/ACA.Data.csproj"]


def test_stage_lays_the_sibling_out_next_to_a_copy_of_the_repo(ws):
    st = _stage(ws)
    assert st is not None and st.rel == "sso" and st.siblings == {"AcmeAPI": "AcmeAPI"}
    assert os.path.isfile(os.path.join(st.root, "sso", "SSO.csproj"))
    assert os.path.isfile(os.path.join(st.root, "AcmeAPI", "ACA.Data", "DataContext.cs"))
    assert not os.path.exists(os.path.join(st.root, "AcmeAPI", ".git"))      # never pushable
    assert not os.path.exists(os.path.join(st.root, "sso", ".git"))
    assert not os.path.exists(os.path.join(st.root, "Frontend"))                    # only the referenced group ships
    # the referenced repo is fetched first, at its base branch; the unrelated one is never cloned
    assert ws.calls == [("Acad/AcmeAPI", "newversion", "p_api")]
    # the customer workspace and its branch are untouched
    out = subprocess.run(["git", "-C", str(ws.repo), "status", "--porcelain"], capture_output=True, text=True).stdout
    assert out == "" and sorted(os.listdir(ws.repo)) == [".git", "Program.cs", "SSO.csproj"]


def test_no_outside_reference_no_change(ws):
    (ws.repo / "SSO.csproj").write_text('<Project Sdk="Microsoft.NET.Sdk"></Project>\n')

    def boom(*a, **k):
        raise AssertionError("must not look up workspace repos")
    assert sib.stage(str(ws.repo), project_id="proj_sso", repos_fn=boom, clone_fn=boom) is None


def test_unmatched_reference_builds_alone(ws, tmp_path):
    def repos_fn(project_id, tenant_id=""):
        return "Acad/sso", [("Acad/Frontend", "main", "p_front")]
    st = sib.stage(str(ws.repo), spec_id="s", project_id="proj_sso", repos_fn=repos_fn, clone_fn=ws.clone_fn)
    assert st is None
    assert [n for n in os.listdir(tmp_path / "stage") if n.startswith("sqsib-")] == []     # nothing left behind


def test_cached_staging_refreshes_only_the_repo_copy(ws):
    st = _stage(ws)
    (ws.repo / "Program.cs").write_text("// self-heal edit\n")
    st2 = _stage(ws)
    assert st2 is st and len(ws.calls) == 1
    with open(os.path.join(st.root, "sso", "Program.cs")) as f:
        assert f.read() == "// self-heal edit\n"




def test_relabel_keeps_repo_paths_and_marks_sibling_read_only(ws):
    st = _stage(ws)
    log = ("/codebuild/output/src123/src/sso/Program.cs(2,11): error CS0246: DataContext "
           "[/codebuild/output/src123/src/sso/SSO.csproj]\n"
           "/codebuild/output/src123/src/AcmeAPI/ACA.Data/DataContext.cs(1,1): error CS1001")
    out = sib.relabel(log, st)
    assert "/codebuild/output/src123/src/Program.cs(2,11)" in out and "src/sso/" not in out
    assert "../AcmeAPI/ACA.Data/DataContext.cs(1,1)" in out
    assert "READ-ONLY" in out and "../AcmeAPI" in out.splitlines()[-1]


def test_guard_rejects_sibling_edits_and_keeps_repo_edits(ws):
    _stage(ws)
    mirror = ws.repo / "AcmeAPI" / "ACA.Data"
    mirror.mkdir(parents=True)
    (mirror / "DataContext.cs").write_text("// wrongly created inside sso\n")
    (ws.repo / "Program.cs").write_text("// real fix\n")
    kept = sib.guard_edits(str(ws.repo), ["Program.cs", "AcmeAPI/ACA.Data/DataContext.cs",
                                          "../AcmeAPI/ACA.Data/DataContext.cs"])
    assert kept == ["Program.cs"]
    assert not (mirror / "DataContext.cs").exists()
    assert (ws.repo / "Program.cs").read_text() == "// real fix\n"


def test_guard_without_staging_is_a_no_op(tmp_path):
    assert sib.guard_edits(str(tmp_path), ["../x.cs", "a.cs"]) == ["../x.cs", "a.cs"]


def test_preflight_guard_hook():
    from agent.ci import preflight
    assert preflight._sib_guard("/nonexistent", ["a.cs"]) == ["a.cs"]




