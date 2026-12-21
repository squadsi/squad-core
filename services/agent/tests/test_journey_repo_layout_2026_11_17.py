"""sq-journey-repo-layout (owner approved 2026-11-17 17:56): the journey verifier lays
the workspace clones out the way each repo's OWN build files expect them — every ecosystem,
synthetic repo shapes (no customer names), plus the run.py wiring and the CodeBuild zip."""
import asyncio
import json
import os
import zipfile

import pytest

from v2.journey import layout as L


@pytest.fixture(autouse=True)
def _flag_on(monkeypatch):
    pass


def mk(base, files):
    for p, t in files.items():
        full = os.path.join(base, p)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write(t)
    return base


def lay(tmp_path, files, names=None):
    mk(str(tmp_path), files)
    names = names or sorted({p.split("/")[0] for p in files})
    repos = {n: n for n in names}
    new, p = L.lay_out(str(tmp_path), repos)
    return new, p


CS = '<Project Sdk="Microsoft.NET.Sdk"><ItemGroup>%s</ItemGroup></Project>'


def pref(path):
    return '<ProjectReference Include="%s" />' % path


# ── .NET ────────────────────────────────────────────────────────────────────
def test_dotnet_sibling_folder_name_comes_from_the_reference_not_the_repo_name(tmp_path):
    """The service's csproj expects the platform repo in a folder 'Platform' next to it;
    the workspace repo is called 'platform-core' → it is moved to 'Platform'."""
    new, p = lay(tmp_path, {
        "auth-svc/Auth.csproj": CS % (pref(r"..\Platform\Core.Data\Core.Data.csproj") +
                                      pref(r"..\Platform\Core.Services\Core.Services.csproj")),
        "platform-core/Core.Data/Core.Data.csproj": CS % "",
        "platform-core/Core.Services/Core.Services.csproj": CS % pref(r"..\Core.Data\Core.Data.csproj"),
        "web/package.json": "{}"})
    assert new == {"auth-svc": "auth-svc", "platform-core": "Platform", "web": "web"}
    assert os.path.isfile(tmp_path / "Platform" / "Core.Data" / "Core.Data.csproj")
    assert not (tmp_path / "platform-core").exists()
    assert {m["to"] for m in p["matched"]} == {"platform-core"} and not p["missing"]


def test_dotnet_reference_from_a_subfolder_with_repo_internal_prefix(tmp_path):
    new, _p = lay(tmp_path, {
        "api/src/Api/Api.csproj": CS % pref(r"..\..\..\Shared\src\Lib\Lib.csproj"),
        "lib-repo/src/Lib/Lib.csproj": CS % ""})
    assert new["lib-repo"] == "Shared" and new["api"] == "api"


def test_dotnet_reference_climbing_above_the_run_dir_gets_synthetic_parents(tmp_path):
    new, _p = lay(tmp_path, {"api/Api.csproj": CS % pref(r"..\..\common\Lib\Lib.csproj"),
                             "commonlib/Lib/Lib.csproj": CS % ""})
    assert new["commonlib"] == "common"
    assert new["api"].endswith("/api") and new["api"].count("/") == 1
    root = tmp_path
    api_dir = root / new["api"]
    assert os.path.isfile(os.path.normpath(os.path.join(api_dir, "../../common/Lib/Lib.csproj")))


def test_dotnet_import_hintpath_and_linked_items(tmp_path):
    new, p = lay(tmp_path, {
        "app/App.csproj": ('<Project><Import Project="..\\build-tools\\common.props" />'
                           '<ItemGroup><Reference Include="X"><HintPath>..\\build-tools\\lib\\X.dll</HintPath></Reference>'
                           '<Compile Include="..\\build-tools\\shared\\**\\*.cs" /></ItemGroup></Project>'),
        "tools/common.props": "<Project/>", "tools/lib/X.dll": "bin", "tools/shared/A.cs": "class A {}"})
    assert new["tools"] == "build-tools"
    assert {m["kind"] for m in p["matched"]} == {"dotnet_import", "dotnet_hint", "dotnet_item"}


def test_dotnet_repo_nested_inside_the_repo_it_references(tmp_path):
    """'../Shared/X.csproj' satisfied by a repo that HAS Shared/X.csproj → that repo is the parent."""
    new, _p = lay(tmp_path, {"svc/Svc.csproj": CS % pref(r"..\Shared\X\X.csproj"),
                             "mono/Shared/X/X.csproj": CS % "", "mono/README.md": "x"})
    assert new["svc"] == new["mono"] + "/svc"
    assert os.path.isfile(tmp_path / new["svc"] / ".." / "Shared" / "X" / "X.csproj")


def test_sln_projects_are_placed_and_their_misses_never_block(tmp_path):
    sln = ('Project("{FAE04EC0-301F-11D3-BF4B-00C04F79EFBC}") = "Api", "Api\\Api.csproj", "{1}"\nEndProject\n'
           'Project("{FAE04EC0-301F-11D3-BF4B-00C04F79EFBC}") = "Ext", "..\\Gone\\Ext\\Ext.csproj", "{2}"\nEndProject\n')
    new, p = lay(tmp_path, {"api/Api.sln": sln, "api/Api/Api.csproj": CS % ""})
    assert [m["kind"] for m in p["missing"]] == ["sln_project"]
    recipe = {"back": {"repo": "api", "framework": "dotnet", "project": "Api/Api.csproj"}, "repos": {}}
    assert L.blocking(p["missing"], p["refs"], recipe) == []


def test_missing_dotnet_reference_in_the_built_closure_blocks_with_an_honest_reason(tmp_path):
    new, p = lay(tmp_path, {
        "svc/Svc.csproj": CS % pref(r"Inner\Inner.csproj"),
        "svc/Inner/Inner.csproj": CS % pref(r"..\..\Missing\Core\Core.csproj"),
        "svc/tools/Tool.csproj": CS % pref(r"..\..\Other\Other.csproj")})
    recipe = {"back": {"repo": "svc", "framework": "dotnet", "project": "Svc.csproj"}, "repos": {}}
    block = L.blocking(p["missing"], p["refs"], recipe)
    assert [m["file"] for m in block] == ["Inner/Inner.csproj"]          # the tool project is not built
    r = L.reason(block)
    assert r.startswith("svc needs ..\\..\\Missing\\Core\\Core.csproj (from Inner/Inner.csproj)")
    assert r.endswith("which is not in the workspace")


def test_helper_service_closure_counts_too(tmp_path):
    new, p = lay(tmp_path, {"back/Back.csproj": CS % "", "helper/Helper.csproj": CS % pref(r"..\Lib\Lib.csproj")})
    recipe = {"back": {"repo": "back", "framework": "dotnet", "project": "Back.csproj"},
              "repos": {"back": {"kind": "back", "framework": "dotnet", "project": "Back.csproj"},
                        "helper": {"kind": "back", "framework": "dotnet", "project": "Helper.csproj"}}}
    assert [m["repo"] for m in L.blocking(p["missing"], p["refs"], recipe)] == ["helper"]


# ── Node ────────────────────────────────────────────────────────────────────
def test_npm_file_dependency_matched_by_package_name_not_folder(tmp_path):
    new, p = lay(tmp_path, {
        "web/package.json": json.dumps({"dependencies": {"@acme/ui": "file:../ui-kit", "left-pad": "^1"}}),
        "design/package.json": json.dumps({"name": "@acme/ui"}),
        "other/package.json": json.dumps({"name": "@acme/other"})})
    assert new["design"] == "ui-kit" and new["other"] == "other"


def test_npm_link_and_workspaces(tmp_path):
    new, _p = lay(tmp_path, {
        "app/package.json": json.dumps({"devDependencies": {"cfg": "link:../../shared/cfg"},
                                        "workspaces": ["../tools"]}),
        "cfgrepo/package.json": json.dumps({"name": "cfg"}),
        "toolsrepo/package.json": json.dumps({"name": "tools"})})
    app = new["app"]
    assert new["cfgrepo"] == os.path.normpath(os.path.join(app, "../../shared/cfg"))
    assert new["toolsrepo"] == os.path.normpath(os.path.join(app, "../tools"))
    assert os.path.isfile(tmp_path / app / ".." / ".." / "shared" / "cfg" / "package.json")


def test_tsconfig_paths_references_extends(tmp_path):
    new, p = lay(tmp_path, {
        "front/tsconfig.json": ('{ // comment\n "extends": "../config/tsconfig.base.json",\n'
                                ' "compilerOptions": {"baseUrl": ".", "paths": {"@lib/*": ["../libs/core/src/*"]},},\n'
                                ' "references": [{"path": "../proto"}]}'),
        "cfg/tsconfig.base.json": "{}",
        "libsrepo/core/src/index.ts": "export {}",
        "protorepo/tsconfig.json": "{}"})
    assert new["cfg"] == "config" and new["libsrepo"] == "libs" and new["protorepo"] == "proto"
    assert {m["kind"] for m in p["matched"]} == {"tsconfig_extends", "tsconfig_path", "tsconfig_ref"}


def test_angular_json_paths_outside_the_root(tmp_path):
    ng = {"projects": {"app": {"root": "", "architect": {"build": {"options": {
        "styles": ["src/styles.scss", "../brand/theme/theme.scss"],
        "assets": [{"glob": "**/*", "input": "../brand/assets", "output": "assets"}],
        "stylePreprocessorOptions": {"includePaths": ["../node_modules/x"]}}}}}}}
    new, p = lay(tmp_path, {"shop/angular.json": json.dumps(ng), "shop/package.json": "{}",
                            "brand-kit/theme/theme.scss": "$a: 1;", "brand-kit/assets/logo.svg": "<svg/>"})
    assert new["brand-kit"] == "brand" and not p["missing"]


# ── Python ──────────────────────────────────────────────────────────────────
def test_python_requirements_and_pyproject(tmp_path):
    new, p = lay(tmp_path, {
        "svc/requirements.txt": "flask==3\n-e ../pycommon#egg=c\n-r ../reqs/base.txt\nfoo @ file:../foo-pkg\n",
        "svc/pyproject.toml": '[tool.poetry.dependencies]\nbar = { path = "../bar", develop = true }\n',
        "common/pyproject.toml": "[project]\nname='c'", "reqrepo/base.txt": "x",
        "foorepo/setup.py": "setup(name='foo')", "barrepo/setup.cfg": "[metadata]\nname = bar\n",
        "zz-decoy/setup.py": "setup(name='foo-two')"})
    assert new["common"] == "pycommon" and new["reqrepo"] == "reqs" and new["foorepo"] == "foo-pkg"
    assert new["barrepo"] == "bar"


# ── Java ────────────────────────────────────────────────────────────────────
def test_gradle_include_build(tmp_path):
    new, _p = lay(tmp_path, {"app/settings.gradle.kts": 'includeBuild("../build-logic")\n',
                             "conventions/settings.gradle.kts": "", "conventions/build.gradle.kts": ""})
    assert new["conventions"] == "build-logic"


def test_maven_parent_relative_path_checks_the_artifact_id(tmp_path):
    pom = ("<project><parent><groupId>g</groupId><artifactId>acme-parent</artifactId>"
           "<relativePath>../parent-pom/pom.xml</relativePath></parent><artifactId>svc</artifactId></project>")
    new, _p = lay(tmp_path, {"svc/pom.xml": pom,
                             "aaa/pom.xml": "<project><artifactId>someone-else</artifactId></project>",
                             "zz-parent/pom.xml": "<project><artifactId>acme-parent</artifactId></project>"})
    assert new["zz-parent"] == "parent-pom" and new["aaa"] == "aaa"


# ── Go ──────────────────────────────────────────────────────────────────────
def test_go_replace_matched_by_module_path_and_go_work(tmp_path):
    new, _p = lay(tmp_path, {
        "api/go.mod": "module ex.com/api\n\nreplace (\n\tex.com/kit => ../kit\n\tex.com/other => ../other-lib\n)\n"
                      "replace ex.com/x v1.0.0 => ../xlib\n",
        "api/go.work": "go 1.22\nuse (\n\t.\n\t../tools\n)\n",
        "a-kit/go.mod": "module ex.com/kit\n", "b-other/go.mod": "module ex.com/other\n",
        "xrepo/go.mod": "module ex.com/x\n", "toolsrepo/go.mod": "module ex.com/tools\n"})
    assert new["a-kit"] == "kit" and new["xrepo"] == "xlib" and new["toolsrepo"] == "tools"
    assert new["b-other"] == "other-lib"


# ── docker-compose / git submodules ─────────────────────────────────────────
def test_docker_compose_build_context(tmp_path):
    new, _p = lay(tmp_path, {"infra/docker-compose.yml": "services:\n  api:\n    build:\n      context: ../api-server\n",
                             "backend/Dockerfile": "FROM x"})
    assert new["backend"] == "api-server"


def test_git_submodule_folder_receives_the_workspace_repo(tmp_path):
    new, p = lay(tmp_path, {
        "app/.gitmodules": '[submodule "core"]\n\tpath = libs/core\n\turl = git@github.com:acme/core-lib.git\n',
        "app/libs/core/.keep": "", "app/App.csproj": CS % pref(r"libs\core\Core.csproj"),
        "core-lib/Core.csproj": CS % ""})
    os.remove(tmp_path / "app" / "libs" / "core" / ".keep")          # an un-initialised submodule = empty folder
    new, p = L.lay_out(str(tmp_path), {"app": "app", "core-lib": "core-lib"})
    assert new["core-lib"] == "app/libs/core"
    assert os.path.isfile(tmp_path / "app" / "libs" / "core" / "Core.csproj")


# ── layout safety ───────────────────────────────────────────────────────────
def test_name_collision_wraps_the_group_instead_of_overwriting(tmp_path):
    new, _p = lay(tmp_path, {"svc/Svc.csproj": CS % pref(r"..\V1\Data\Data.csproj"),
                             "platform/Data/Data.csproj": CS % "",
                             "V1/package.json": json.dumps({"name": "unrelated"})})
    assert new["platform"] == "V1" and new["svc"] == "svc"          # the layout the build needs gets the names
    assert new["V1"].endswith("/V1") and new["V1"] != "V1"          # the unrelated repo moves aside, untouched
    assert json.load(open(tmp_path / new["V1"] / "package.json"))["name"] == "unrelated"


def test_weak_ambiguous_match_is_never_guessed(tmp_path):
    new, p = lay(tmp_path, {"front/tsconfig.json": '{"compilerOptions": {"paths": {"@x/*": ["../shared/*"]}}}',
                            "a/x.ts": "", "b/y.ts": ""})
    assert new == {"a": "a", "b": "b", "front": "front"}
    assert p["ambiguous"] and "not placed" in p["notes"][0]["why"]


def test_unchanged_when_nothing_leaves_a_repo(tmp_path):
    new, p = lay(tmp_path, {"api/Api.csproj": CS % pref(r"..\api\Inner\Inner.csproj"),
                            "api/Inner/Inner.csproj": CS % "", "web/package.json": "{}"})
    assert new == {"api": "api", "web": "web"} and not p["missing"]


def test_self_reference_through_own_folder_name_renames_the_folder(tmp_path):
    new, _p = lay(tmp_path, {"acme-sso/Sso.csproj": CS % pref(r"..\SSO\Lib\Lib.csproj"),
                             "acme-sso/Lib/Lib.csproj": CS % ""})
    assert new["acme-sso"] == "SSO"


def test_apply_refuses_targets_outside_the_run_dir(tmp_path):
    mk(str(tmp_path), {"a/x": ""})
    with pytest.raises(ValueError):
        L.apply(str(tmp_path), {"a": "a"}, {"a": "../escape"})


# ── the real SSO shape, replayed with synthetic content ─────────────────────
def test_sso_shape_service_builds_against_v1_siblings(tmp_path):
    """Replay of spec_b49240ac98a's shape: a .NET SSO service at its repo root references the
    platform projects through ..\\V1\\…; the workspace repo holding them has another name."""
    refs = "".join(pref("..\\V1\\%s\\%s.csproj" % (p, p)) for p in ("ACA.Data", "ACA.DTO", "ACA.Services", "ACA.Models"))
    files = {"sso/SSO.csproj": CS % refs}
    for p in ("ACA.Data", "ACA.DTO", "ACA.Services", "ACA.Models"):
        files[f"platformv1/{p}/{p}.csproj"] = CS % ""
    files["platformv1/ACA.API/ACA.API.csproj"] = CS % pref("..\\ACA.Services\\ACA.Services.csproj")
    files["webapp/angular.json"] = json.dumps({"projects": {}})
    new, p = lay(tmp_path, files)
    assert new["platformv1"] == "V1"
    for pr in ("ACA.Data", "ACA.DTO", "ACA.Services", "ACA.Models"):
        assert os.path.isfile(os.path.normpath(os.path.join(tmp_path, new["sso"], "..", "V1", pr, pr + ".csproj")))
    recipe = {"back": {"repo": "platformv1", "framework": "dotnet", "project": "ACA.API/ACA.API.csproj"},
              "repos": {"sso": {"kind": "back", "framework": "dotnet", "project": "SSO.csproj"}}}
    assert L.blocking(p["missing"], p["refs"], recipe) == []
