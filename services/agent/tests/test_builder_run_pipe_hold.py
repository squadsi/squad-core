"""builder /run returns when the COMMAND exits, even if a descendant keeps
the output pipes open (2026-11-01: MSBuild reuse node held them → 20-min hang)."""
import asyncio
import importlib.util
import pathlib
import time

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]


def _load(monkeypatch, tmp_path):
    monkeypatch.setenv("WORKSPACES_ROOT", str(tmp_path))
    monkeypatch.setenv("SQ_RUN_PIPE_GRACE_S", "1")
    path = REPO_ROOT / "services" / "builder" / "runner.py"
    spec = importlib.util.spec_from_file_location("ebb_builder_runner", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_run_shell_does_not_wait_for_orphan_holding_pipes(monkeypatch, tmp_path):
    runner = _load(monkeypatch, tmp_path)
    # background child (own process group via setsid-less nohup) keeps stdout open 30s
    cmd = "echo built; (sleep 30 &) ; echo done"
    t0 = time.time()
    rc, out, err, timed_out, _, _ = asyncio.run(runner._run_shell(cmd, timeout=60))
    took = time.time() - t0
    assert rc == 0 and not timed_out
    assert "built" in out and "done" in out
    assert took < 15, took


def test_run_shell_timeout_kills_helpers_in_own_pgroup(monkeypatch, tmp_path):
    runner = _load(monkeypatch, tmp_path)
    # `timeout` moves itself into its own process group (like the incident cmd)
    cmd = "timeout 100 sleep 100 | cat"
    t0 = time.time()
    rc, out, err, timed_out, _, _ = asyncio.run(runner._run_shell(cmd, timeout=2))
    assert timed_out and time.time() - t0 < 20


def test_run_shell_normal_output_and_rc(monkeypatch, tmp_path):
    runner = _load(monkeypatch, tmp_path)
    rc, out, err, timed_out, _, _ = asyncio.run(runner._run_shell("echo hi; echo oops >&2; exit 3", timeout=10))
    assert (rc, out.strip(), err.strip(), timed_out) == (3, "hi", "oops", False)


def test_untrusted_env_disables_msbuild_node_reuse(monkeypatch, tmp_path):
    runner = _load(monkeypatch, tmp_path)
    env = runner._merge_env(None, untrusted=True)
    assert env["MSBUILDDISABLENODEREUSE"] == "1"
    assert env["DOTNET_CLI_USE_MSBUILD_SERVER"] == "0"
    assert runner._merge_env({"MSBUILDDISABLENODEREUSE": "0"}, untrusted=True)["MSBUILDDISABLENODEREUSE"] == "0"
