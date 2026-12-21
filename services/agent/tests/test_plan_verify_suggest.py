"""plan-verify suggestions (2026-08-02, spec_dbca437). When the planner cites a
hallucinated file, name the CLOSEST REAL file so the corrective retry converges
instead of re-inventing the same plausible name until the cascade breaker fires."""
from __future__ import annotations

import subprocess

from claude_runner import _suggest_real_paths


def _git_repo(tmp_path, files):
    for f in files:
        p = tmp_path / f
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path)
    return str(tmp_path)


def test_suggests_closest_real_files(tmp_path):
    repo = _git_repo(tmp_path, [
        "MAS.APII/Controllers/CuzFilesUploadingController.cs",
        "MAS.Services/Services/ScormService.cs",
        "MAS.Data/AppDbContext.cs",
    ])
    sugg = _suggest_real_paths(repo, [
        # the exact hallucinations from spec_dbca437
        "MAS.Services/Services/ScormPackageProcessingService.cs",
        "MAS.Data/Context/DataContext.cs",
    ])
    # both hallucinated files get a real-file suggestion
    assert "MAS.Services/Services/ScormPackageProcessingService.cs" in sugg
    assert "MAS.Data/Context/DataContext.cs" in sugg
    # the scorm one points at the real ScormService
    assert any("ScormService" in p for p in
               sugg["MAS.Services/Services/ScormPackageProcessingService.cs"])
    # the context one points at the real *DbContext
    assert any("Context" in p for p in
               sugg["MAS.Data/Context/DataContext.cs"])


def test_no_suggestion_when_nothing_close(tmp_path):
    repo = _git_repo(tmp_path, ["src/totally/Unrelated.py"])
    sugg = _suggest_real_paths(repo, ["a/b/ZzzzQqqqWidget.cs"])
    # no close basename → no bogus suggestion (safe: empty, not wrong)
    assert sugg.get("a/b/ZzzzQqqqWidget.cs", []) == []


def test_empty_and_bad_inputs_are_safe():
    assert _suggest_real_paths("/nonexistent/repo/path", ["x.cs"]) == {}
    assert _suggest_real_paths("", ["x.cs"]) == {}
