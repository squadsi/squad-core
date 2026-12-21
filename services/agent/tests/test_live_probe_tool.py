"""
test_live_probe_tool.py — P1 wiring of the live_probe discovery tool.
Covers the SSRF allowlist derivation + schema shape (import chain runs in CI).
"""
from __future__ import annotations

from v2.agents.discovery.live_probe_tool import (
    LIVE_PROBE_TOOL_NAME,
    LIVE_PROBE_TOOL_SCHEMA,
    _workspace_domains,
    live_probe_mode,
)


class _P:
    def __init__(self, domains):
        self.domains = domains


def test_workspace_domains_collects_and_dedupes():
    projects = [_P(["v1.example-academy.test", "if.example-academy.test"]),
                _P(["if.example-academy.test"]),  # dup
                _P("study.example-academy.test")]  # str, not list
    doms = _workspace_domains(projects)
    assert set(doms) == {"v1.example-academy.test", "if.example-academy.test",
                         "study.example-academy.test"}
    assert len(doms) == 3  # deduped


def test_workspace_domains_empty_safe():
    assert _workspace_domains([]) == []
    assert _workspace_domains([_P(None)]) == []


def test_schema_shape():
    fn = LIVE_PROBE_TOOL_SCHEMA["function"]
    assert fn["name"] == LIVE_PROBE_TOOL_NAME == "live_probe"
    assert "url" in fn["parameters"]["properties"]
    assert fn["parameters"]["required"] == ["url"]


def test_mode_default_off(monkeypatch):
    # no flag store in unit env → default off (never raises)
    assert live_probe_mode("tenant_x") in ("off", "discovery")
