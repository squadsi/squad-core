"""exec_build_budget — a hung executor build is not re-run per todo (2026-11-01)."""

import pytest

import exec_build_budget as ebb


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    ebb._reset_for_tests()
    for k in ("SQ_EXEC_BUILD_MEMO_TTL_S", "SQ_EXEC_BUILD_CAP_NO_PREFLIGHT_S",
              "SQ_EXEC_BUILD_CAP_NOCHECK_S"):
        monkeypatch.delenv(k, raising=False)
    yield
    ebb._reset_for_tests()


@pytest.mark.parametrize("cmd", [
    "cd ACA.API && ls *.csproj && (timeout 1500 dotnet build -v q --no-restore 2>&1 | grep -E 'error' | head)",
    "dotnet test acme.sln -v q",
    "npx ng build --configuration production",
    "npm run build",
    "pnpm test",
    "./gradlew test",
    "mvn -q package",
    "cargo build",
    "go test ./...",
    "npx tsc --noEmit",
])
def test_build_commands_detected(cmd):
    assert ebb.is_build_command(cmd)


@pytest.mark.parametrize("cmd", [
    "grep -rn dotnet .", "ls -la", "cat build.gradle", "git diff --stat",
    "find . -name '*.csproj'", "echo testing", "dotnet --info",
])
def test_non_build_commands_untouched(cmd):
    assert not ebb.is_build_command(cmd)


def _ws(tmp_path):
    root = tmp_path / "ws"
    (root / ".git").mkdir(parents=True)
    (root / "ACA.API").mkdir()
    return root


def test_timeout_memo_shared_across_subdirs_and_persisted(tmp_path):
    root = _ws(tmp_path)
    assert ebb.recent_timeout(str(root)) is None
    ebb.record_timeout(str(root / "ACA.API"), "dotnet build", 1200, now=1000.0)
    rec = ebb.recent_timeout(str(root), now=1060.0)
    assert rec and rec["seconds"] == 1200
    assert (root / ".git" / "_squadcode_build_timeouts.json").is_file()
    # worker restart: in-memory memo gone, file still answers
    ebb._reset_for_tests()
    assert ebb.recent_timeout(str(root / "ACA.API"), now=1060.0)["cmd"] == "dotnet build"
    msg = ebb.skip_message(rec, now=1060.0 + 60)
    assert "already timed out after 1200s" in msg and "Do NOT retry" in msg


def test_memo_expires(tmp_path, monkeypatch):
    root = _ws(tmp_path)
    monkeypatch.setenv("SQ_EXEC_BUILD_MEMO_TTL_S", "100")
    ebb.record_timeout(str(root), "dotnet build", 1200, now=1000.0)
    assert ebb.recent_timeout(str(root), now=1099.0)
    assert ebb.recent_timeout(str(root), now=1101.0) is None


def test_other_workspace_unaffected(tmp_path):
    a = _ws(tmp_path / "a")
    b = _ws(tmp_path / "b")
    ebb.record_timeout(str(a), "dotnet build", 1200)
    assert ebb.recent_timeout(str(b)) is None


def test_cap_only_when_build_check_off():
    # 2026-11-02: a NON-test build is capped at SQ_EXEC_BUILD_CAP_NOCHECK_S (300);
    # a test command keeps SQ_EXEC_BUILD_CAP_NO_PREFLIGHT_S (600).
    assert ebb.effective_timeout("dotnet build", 1200, preflight_enabled=False) == 300
    assert ebb.effective_timeout("dotnet test", 1200, preflight_enabled=False) == 600
    assert ebb.effective_timeout("dotnet build", 1200, preflight_enabled=True) == 1200
    assert ebb.effective_timeout("dotnet build", 1200, preflight_enabled=None) == 1200
    assert ebb.effective_timeout("ls", 1200, preflight_enabled=False) == 1200
    assert ebb.effective_timeout("dotnet build", 300, preflight_enabled=False) == 300


def test_exec_tool_skips_rerun_after_builder_timeout(tmp_path, monkeypatch):
    """End-to-end through claude_runner._exec_tool with a fake builder."""
    import claude_runner as cr
    from integrations import builder_client as bc

    root = _ws(tmp_path)
    calls = []

    class _Res:
        def __init__(self, timed_out):
            self.timed_out, self.duration_s = timed_out, 1200.0
            self.stdout, self.stderr, self.returncode = "", "", -1

    def fake_run_routed(cmd, cwd, timeout, *, caller):
        calls.append((cmd, timeout))
        return _Res(True)

    monkeypatch.setattr(bc, "should_use_builder", lambda cwd: True)
    monkeypatch.setattr(bc, "run_routed", fake_run_routed)
    bctx = cr._new_build_context()
    bctx["preflight_enabled"] = False
    out1 = cr._exec_tool("bash", {"command": "cd ACA.API && dotnet build -v q", "timeout": 1200}, str(root), bctx)
    assert "timed out" in out1
    assert calls == [("cd ACA.API && dotnet build -v q", 300)]  # capped (build check off, non-test)
    out2 = cr._exec_tool("bash", {"command": "dotnet build ACA.API", "timeout": 1200}, str(root), cr._new_build_context())
    assert out2.startswith("[skipped]") and len(calls) == 1
    # non-build commands still run
    out3 = cr._exec_tool("bash", {"command": "ls ACA.API", "timeout": 30}, str(root), bctx)
    assert len(calls) == 2 and not out3.startswith("[skipped]")
