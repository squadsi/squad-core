"""W1 final (A2) — the builder-local fallback is OFF by default.

Every former local-fallback path must FAIL with a clear, customer-readable
message when the builder sandbox is down and SQ_BUILDER_LOCAL_FALLBACK is
unset — and must never run the command inside the agent/worker container.
"""
from __future__ import annotations

import pytest

BUILDER_TOKEN = "w1-final-token"


@pytest.fixture
def dead_builder_default_env(monkeypatch, tmp_path):
    """Builder unreachable, SQ_BUILDER_LOCAL_FALLBACK *unset* (prod default)."""
    import integrations.builder_client as bc

    def _boom(*_a, **_k):
        raise ConnectionError("connection refused")

    ws = tmp_path / "workspaces"
    (ws / "proj").mkdir(parents=True)
    monkeypatch.setenv("WORKSPACES_ROOT", str(ws))
    monkeypatch.setenv("BUILDER_URL", "http://builder:8500")
    monkeypatch.setenv("SQ_BUILDER_TOKEN", BUILDER_TOKEN)
    monkeypatch.setenv("SQ_BUILDER_ALLOW_ROOT_RUN", "true")  # skip healthz probe
    monkeypatch.delenv("SQ_BUILDER_LOCAL_FALLBACK", raising=False)
    monkeypatch.setattr(bc.httpx, "post", _boom)
    return ws / "proj"


def _assert_customer_message(text: str) -> None:
    from integrations.builder_client import CUSTOMER_UNAVAILABLE_TEXT, UNAVAILABLE_MARKER
    assert UNAVAILABLE_MARKER in text
    assert CUSTOMER_UNAVAILABLE_TEXT in text
    assert "not a problem in your code" in text


def test_run_routed_raises_by_default(dead_builder_default_env):
    import integrations.builder_client as bc
    with pytest.raises(bc.BuilderUnavailable):
        bc.run_routed("touch MARK", str(dead_builder_default_env), 30, caller="t")
    assert not (dead_builder_default_env / "MARK").exists()


def test_ratchet_fails_clearly_by_default(dead_builder_default_env):
    from agent.ci.ratchet import run_local_test
    r = run_local_test(str(dead_builder_default_env), "touch MARK", timeout=30)
    assert r.passed is False
    _assert_customer_message(r.error_output)
    assert not (dead_builder_default_env / "MARK").exists()


def test_build_verifier_fails_clearly_by_default(dead_builder_default_env):
    from build_verifier import _run_command
    ok, out = _run_command("touch MARK", str(dead_builder_default_env), 30)
    assert ok is False
    _assert_customer_message(out)
    assert not (dead_builder_default_env / "MARK").exists()


def test_v2_run_command_fails_clearly_by_default(dead_builder_default_env, monkeypatch):
    from v2.tools import local_tools
    with pytest.raises(Exception) as ei:
        local_tools._run_via_builder("dotnet build", str(dead_builder_default_env), 30)
    from integrations.builder_client import BuilderUnavailable, unavailable_message
    assert isinstance(ei.value, BuilderUnavailable)
    _assert_customer_message(unavailable_message(ei.value))


def test_preflight_maps_sandbox_down_to_customer_text():
    from agent.ci.preflight import _detect_missing_tool
    from integrations.builder_client import (
        CUSTOMER_UNAVAILABLE_TEXT,
        SANDBOX_UNAVAILABLE_TOOL,
        BuilderUnavailable,
        setup_failure_text,
        unavailable_message,
    )
    msg = unavailable_message(BuilderUnavailable("builder unreachable", reason="unreachable"))
    tool = _detect_missing_tool(msg)
    assert tool == SANDBOX_UNAVAILABLE_TOOL
    assert setup_failure_text(tool) == CUSTOMER_UNAVAILABLE_TEXT
    other = setup_failure_text("ng")
    assert "`ng`" in other and "not a problem in your code" in other


def test_spec_pipeline_and_claude_runner_use_customer_text():
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1]
    sp = (root / "v2" / "orchestration" / "spec_pipeline_v2.py").read_text()
    cr = (root / "claude_runner.py").read_text()
    assert "_sft(getattr(_pf, 'missing_tool'" in sp
    assert "builder sandbox missing `{miss}`" not in sp
    assert "_sft(_pf.missing_tool)" in cr
    assert '"❌ Builder sandbox is missing "' not in cr
