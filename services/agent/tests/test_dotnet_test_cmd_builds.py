"""test_dotnet_test_cmd_builds — the dotnet test_cmd must NOT carry `--no-build`.

The red→green verifier + ratchet run test_cmd STANDALONE (write a fresh test →
run it) with no preceding build. `--no-build` used stale output that never
contained the generated test → red→green could never go red/green → every dotnet
spec shipped `completed_unverified` (2026-08-16, Example/v1API). The test_cmd
must build the current code first.
"""
import os
import tempfile

from agent.ci.ratchet import detect_test_command


def _detect_for(*files):
    d = tempfile.mkdtemp()
    for f in files:
        open(os.path.join(d, f), "w").write("<Project/>")
    return detect_test_command(d, {})


def test_dotnet_csproj_test_cmd_has_no_no_build():
    c = _detect_for("App.csproj")
    assert c["framework"] == "dotnet"
    assert "dotnet test" in c["test_cmd"]
    assert "--no-build" not in c["test_cmd"]      # the bug: a fresh test never built
    assert "dotnet build" in c["build_cmd"]       # build_cmd unchanged


def test_dotnet_sln_test_cmd_has_no_no_build():
    c = _detect_for("Solution.sln")
    assert "--no-build" not in c["test_cmd"]


def test_stale_claude_md_no_build_is_stripped():
    # the exec_vibe_store can materialize a CLAUDE.md with the OLD --no-build cmd;
    # detect_test_command reads it FIRST, so it must strip --no-build too (fable)
    import tempfile
    d = tempfile.mkdtemp()
    open(os.path.join(d, "CLAUDE.md"), "w").write(
        "| **Build** | `dotnet build App.csproj -v q` |\n"
        "| **Run tests** | `dotnet test App.csproj --no-build -v q` |\n")
    c = detect_test_command(d)
    assert "dotnet test" in c["test_cmd"]
    assert "--no-build" not in c["test_cmd"]      # stripped even from the vibe file


def test_vibe_generator_dotnet_no_no_build():
    from indexer.vibe_generator import _detect_dev_environment
    files = [{"path": "src/App.csproj",
              "content": "<Project Sdk='Microsoft.NET.Sdk'/>"}]
    env = _detect_dev_environment(files)
    assert env.get("language") == "C#"
    assert "--no-build" not in env.get("test_cmd", "")
