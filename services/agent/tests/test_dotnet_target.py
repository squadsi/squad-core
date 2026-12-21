"""dotnet_target — verification must test the project that actually changed.

2026-09-11 (spec_d489ce): the probe ran `dotnet test MAS.Data/MAS.Data.sln` while
the changed controller was in MAS.APII (not in that solution) → generation_failed
→ completed_unverified. These build a synthetic multi-solution repo on disk and
assert the retargeter points at the .sln that CONTAINS the changed project — and
that it stays a pure no-op for non-dotnet / no-changed-files / no-match cases.

Loaded by file path so the pure module isn't shadowed by the v2 package __init__
chain (runtime `X | None` won't import under 3.9).
"""
import importlib.util
import os
import tempfile
import unittest

_MOD_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "v2", "agents", "dotnet_target.py",
)
_spec = importlib.util.spec_from_file_location("dotnet_target", _MOD_PATH)
_dt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_dt)


def _mkrepo(files: dict) -> str:
    root = tempfile.mkdtemp(prefix="dnrepo_")
    for rel, content in files.items():
        p = os.path.join(root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(content)
    return root


# The spec_d489ce shape: a data solution + an API project the .sln references.
_REPO = {
    "MAS.Data/MAS.Data.sln": 'Project("{X}") = "MAS.Data", "MAS.Data\\MAS.Data.csproj", "{Y}"\n',
    "MAS.Data/MAS.Data.csproj": "<Project/>",
    "MAS.sln": (
        'Project("{X}") = "MAS.APII", "MAS.APII\\MAS.APII.csproj", "{Z}"\n'
        'Project("{X}") = "MAS.Data", "MAS.Data\\MAS.Data.csproj", "{Y}"\n'
    ),
    "MAS.APII/MAS.APII.csproj": "<Project/>",
    "MAS.APII/Controllers/CertificatesController.cs": "// new controller",
}


class TestSelectTarget(unittest.TestCase):
    def test_picks_solution_that_contains_changed_project(self):
        repo = _mkrepo(_REPO)
        target = _dt.select_target(
            repo, ["MAS.APII/Controllers/CertificatesController.cs"])
        # MAS.sln references MAS.APII; MAS.Data.sln does not → must pick MAS.sln
        self.assertEqual(target, "MAS.sln")

    def test_falls_back_to_csproj_when_no_sln_references_it(self):
        repo = _mkrepo({
            "MAS.Data/MAS.Data.sln": 'Project = "MAS.Data\\MAS.Data.csproj"\n',
            "MAS.Data/MAS.Data.csproj": "<Project/>",
            "Standalone/Standalone.csproj": "<Project/>",
            "Standalone/Svc.cs": "// changed",
        })
        target = _dt.select_target(repo, ["Standalone/Svc.cs"])
        self.assertEqual(target, "Standalone/Standalone.csproj")

    def test_no_match_returns_none(self):
        repo = _mkrepo(_REPO)
        self.assertIsNone(_dt.select_target(repo, ["Frontend/app.ts"]))

    def test_no_changed_files_returns_none(self):
        repo = _mkrepo(_REPO)
        self.assertIsNone(_dt.select_target(repo, []))


class TestRetargetDotnet(unittest.TestCase):
    def test_retargets_wrong_solution(self):
        repo = _mkrepo(_REPO)
        cmds = {"framework": "dotnet",
                "build_cmd": "dotnet build MAS.Data/MAS.Data.sln -v q",
                "test_cmd": "dotnet test MAS.Data/MAS.Data.sln -v q"}
        out = _dt.retarget_dotnet(
            cmds, repo, ["MAS.APII/Controllers/CertificatesController.cs"])
        self.assertEqual(out["test_cmd"], "dotnet test MAS.sln -v q")
        self.assertEqual(out["build_cmd"], "dotnet build MAS.sln -v q")
        self.assertEqual(out["retargeted"], "MAS.sln")

    def test_non_dotnet_untouched(self):
        cmds = {"framework": "node", "test_cmd": "npm test"}
        self.assertEqual(_dt.retarget_dotnet(cmds, "/tmp", ["a.ts"]), cmds)

    def test_no_changed_files_untouched(self):
        repo = _mkrepo(_REPO)
        cmds = {"framework": "dotnet", "test_cmd": "dotnet test MAS.Data/MAS.Data.sln -v q",
                "build_cmd": "dotnet build MAS.Data/MAS.Data.sln -v q"}
        self.assertEqual(_dt.retarget_dotnet(cmds, repo, []), cmds)

    def test_already_correct_is_noop(self):
        repo = _mkrepo(_REPO)
        cmds = {"framework": "dotnet", "test_cmd": "dotnet test MAS.sln -v q",
                "build_cmd": "dotnet build MAS.sln -v q"}
        out = _dt.retarget_dotnet(
            cmds, repo,
            ["MAS.APII/Controllers/CertificatesController.cs"])
        self.assertNotIn("retargeted", out)  # unchanged — already right


if __name__ == "__main__":
    unittest.main()
