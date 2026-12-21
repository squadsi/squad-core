"""exec_build_budget: server commands bounded, slow calls named (2026-11-01)."""
from types import SimpleNamespace

import exec_build_budget as ebb


def test_server_commands_detected_but_explicit_timeout_left_alone():
    assert ebb.is_server_command("cd ACA.API && dotnet run --urls http://0.0.0.0:5000")
    assert ebb.is_server_command("dotnet build x.sln && dotnet run --project ACA.API")
    assert ebb.is_server_command("npx ng serve --port 4200")
    assert ebb.is_server_command("npm run dev")
    assert ebb.is_server_command("yarn start")
    assert not ebb.is_server_command("timeout 60 dotnet run --project ACA.API")
    assert not ebb.is_server_command("dotnet build acme.sln -v q")
    assert not ebb.is_server_command("npm run build")
    assert not ebb.is_server_command("npm test")


def test_server_command_capped_and_never_memoized(monkeypatch, tmp_path):
    ebb._reset_for_tests()
    monkeypatch.setenv("SQ_EXEC_SERVER_CMD_CAP_S", "300")
    skip, t, tracked = ebb.guard("dotnet run --project ACA.API", str(tmp_path), 1500, {})
    assert skip is None and t == 300 and tracked is False
    res = SimpleNamespace(timed_out=True, duration_s=300.2, returncode=-1)
    assert ebb.after_builder_run(tracked, str(tmp_path), "dotnet run", res, 300) is True
    assert ebb.recent_timeout(str(tmp_path)) is None          # a real build still runs later
    skip, t, tracked = ebb.guard("dotnet build x.sln", str(tmp_path), 900, {})
    assert skip is None and tracked is True


def test_after_builder_run_memoizes_build_timeouts_and_logs_slow(monkeypatch, tmp_path):
    ebb._reset_for_tests()
    seen = []
    monkeypatch.setattr(ebb.log, "info", lambda ev, **k: seen.append((ev, k)))
    res = SimpleNamespace(timed_out=True, duration_s=601, returncode=-1)
    assert ebb.after_builder_run(True, str(tmp_path), "dotnet build a.sln TOKEN=abc123", res, 600)
    assert ebb.recent_timeout(str(tmp_path))["seconds"] == 601
    ev, k = seen[-1]
    assert ev == "exec_build_budget.slow_call" and k["timed_out"] and "abc123" not in k["cmd"]
    seen.clear()
    fast = SimpleNamespace(timed_out=False, duration_s=3.0, returncode=0)
    assert ebb.after_builder_run(True, str(tmp_path), "ls", fast, 600) is False
    assert seen == []
