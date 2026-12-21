"""tests for utils/tool_output.py — tool-output-tail (gatehold 2026-11-16, fix #6a).

Case v1#96 (S-EHFWMT, 2026-11-04 05:51 / 06:07): `dotnet restore … && dotnet ef migrations add …` printed
pages of NU1701 warnings first; the head-only [:3000] clip dropped the ef result line."""
from __future__ import annotations

import pytest

from utils import tool_output as to

NU = ("/workspaces/spec_pool/spec_ede726955cc84dfb/proj_60bcd6ca3d9f/ACA.API/acme.csproj : warning NU1701: "
      "Package 'Microsoft.Owin 2.1.0' was restored using '.NETFramework,Version=v4.6.1, .NETFramework,Version=v4.8' "
      "instead of the project target framework 'net8.0'. This package may not be fully compatible with your project.")


def _ef_output(outcome: str) -> str:
    return "\n".join([NU] * 22 + ["Build started...", outcome])


@pytest.mark.parametrize("outcome", ["Done. To undo this action, use 'ef migrations remove'",
                                     "Build failed. Use dotnet build to see the errors."])
def test_ef_outcome_line_survives_the_3000_clip(outcome):
    out = _ef_output(outcome)
    assert len(out) > 3000
    legacy = out[:3000]
    assert outcome not in legacy                     # the bug: head-only clip lost it
    new = to.clip(out, 3000, force=True)
    assert outcome in new                            # the fix
    assert "chars omitted" in new
    assert len(new) <= 3000 + 400                    # same budget order of magnitude


def test_outcome_lines_from_the_middle_are_kept_deduped():
    mid = ["error CS0103: The name 'x' does not exist"] * 5 + ["Tests Passed: 12", "exit code 1"]
    out = "\n".join(["noise line %d .........................................." % i for i in range(200)]
                    + mid + ["filler %d ............................................" % i for i in range(200)])
    new = to.clip(out, 3000, force=True)
    assert new.count("error CS0103") == 1
    assert "Tests Passed: 12" in new and "exit code 1" in new
    assert "outcome line(s) from the omitted part" in new


def test_nuget_warning_noise_is_not_an_outcome_line():
    assert to.key_lines(NU) == []
    assert to.key_lines(NU.replace("warning", "error")) != []


def test_never_raises_on_odd_input():
    assert to.clip(None, 10) == ""
    assert isinstance(to.clip(12345, 3, force=True), str)
    assert to.clip("x" * 50, 0) == "x" * 50


def test_claude_runner_and_local_tools_use_the_tail_clip():
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent
    cr = (root / "claude_runner.py").read_text()
    assert "stdout[:3000]" not in cr and "stderr[:1000]" not in cr
    assert "_toc.clip(result.stdout, 3000)" in cr and "_toc.clip(_res.stdout, 3000)" in cr
    assert 'clip(result or "", 2000)' in cr                 # the tool_call log keeps the tail too
    lt = (root / "v2" / "tools" / "local_tools.py").read_text()
    assert lt.count("_clip_out(output)") == 2
    for f in ("v2/pipeline/surgeon.py", "v2/pipeline/scout.py"):
        assert "(result.stdout + result.stderr)[:3000]" not in (root / f).read_text()
