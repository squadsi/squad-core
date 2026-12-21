"""test_run_command_builder_routing — 2026-05-27.

Pins the SDK-CLI routing in `v2/tools/local_tools.py:run_command`.

Background:
    The agent container is Python-only by founder rule
    `feedback_preflight_routes_via_builder.md`. SDK CLIs (`dotnet`,
    `ng`, `pnpm`, `mvn`, …) live in the builder container. When the
    executor previously called `dotnet ef migrations add` via
    `run_command`, the local `safe_run` raised `dotnet: command not
    found`. The executor LLM then hand-wrote the migration `.cs` file
    via `write_file`, missing the `.Designer.cs` companion. The
    post-execution validator caught the unpaired migration and
    blocked the push — but the customer still saw a half-written
    migration in the workspace.

Fix (this file pins it):
    `run_command` now POSTs SDK-CLI commands to `{BUILDER_URL}/run`
    when:
      - first token is in `_BUILDER_ROUTED_CLIS`, AND
      - `BUILDER_URL` env var is set, AND
      - cwd lives under the shared `/workspaces` volume.

    Falls back to local `safe_run` on builder unreachable / HTTP
    error / cwd outside the workspaces root. Mirrors the existing
    `agent/ci/ratchet.run_local_test` pattern.

These tests verify the routing decision is correct without spinning
up an actual builder.
"""
from __future__ import annotations

from v2.tools.local_tools import (
    _BUILDER_ROUTED_CLIS,
    _first_token,
    _should_route_to_builder,
)

# ── _first_token ──────────────────────────────────────────────────────


def test_first_token_extracts_command_name():
    assert _first_token("dotnet ef migrations add Foo") == "dotnet"
    assert _first_token("  ng build --prod") == "ng"
    assert _first_token("pnpm install") == "pnpm"


def test_first_token_preserves_dotslash_for_wrappers():
    """`./gradlew` and `./mvnw` are common project-local wrappers —
    the leading `./` must not get stripped or detection misses them."""
    assert _first_token("./gradlew build") == "./gradlew"


def test_first_token_handles_blank():
    assert _first_token("") == ""
    assert _first_token("   ") == ""


# ── Builder-routed CLI set ────────────────────────────────────────────


def test_dotnet_in_routed_set():
    """`dotnet ef migrations add` is the canonical case — without
    `dotnet` in the routed set, the EF migration bug returns."""
    assert "dotnet" in _BUILDER_ROUTED_CLIS


def test_frontend_clis_in_routed_set():
    """Frontend SDK CLIs that the agent container deliberately lacks."""
    for cli in ("ng", "pnpm", "npm", "npx", "yarn"):
        assert cli in _BUILDER_ROUTED_CLIS, (
            f"{cli!r} missing from _BUILDER_ROUTED_CLIS — "
            f"executor will get 'command not found' when invoking it"
        )


def test_jvm_clis_in_routed_set():
    """JVM toolchain — Maven + Gradle (incl. wrapper)."""
    for cli in ("mvn", "gradle", "./gradlew"):
        assert cli in _BUILDER_ROUTED_CLIS


# ── Routing decision ──────────────────────────────────────────────────


def test_routes_dotnet_when_builder_set_and_workspace_cwd(monkeypatch):
    """All three conditions met → must route."""
    monkeypatch.setenv("BUILDER_URL", "http://builder:8500")
    monkeypatch.setenv("WORKSPACES_ROOT", "/workspaces")
    assert _should_route_to_builder(
        "dotnet ef migrations add Foo --project ACA.Data",
        "/workspaces/proj/ACA.Data",
    ) is True


def test_does_not_route_when_builder_url_missing(monkeypatch):
    """No BUILDER_URL → can't route → fall back to local. This is
    the dev-mode single-container path; tests + local dev rely on it."""
    monkeypatch.delenv("BUILDER_URL", raising=False)
    assert _should_route_to_builder(
        "dotnet build",
        "/workspaces/proj",
    ) is False


def test_does_not_route_when_cwd_outside_workspaces(monkeypatch):
    """If cwd isn't on the shared `/workspaces` volume, the builder
    can't see the files. Don't route — would fail with 'no such file
    or directory' inside the builder container."""
    monkeypatch.setenv("BUILDER_URL", "http://builder:8500")
    monkeypatch.setenv("WORKSPACES_ROOT", "/workspaces")
    assert _should_route_to_builder(
        "dotnet build",
        "/tmp/some-other-path",
    ) is False


def test_does_not_route_plain_shell_commands(monkeypatch):
    """`ls`, `git status`, `cat`, etc. work fine in the agent
    container. Routing them through the builder adds an HTTP roundtrip
    per call for no benefit."""
    monkeypatch.setenv("BUILDER_URL", "http://builder:8500")
    monkeypatch.setenv("WORKSPACES_ROOT", "/workspaces")
    for cmd in ("ls -la", "git status", "cat README.md", "grep -r foo ."):
        assert _should_route_to_builder(cmd, "/workspaces/proj") is False, (
            f"{cmd!r} routed unnecessarily — only SDK CLIs should be routed"
        )


def test_routes_each_sdk_cli_when_conditions_met(monkeypatch):
    """Every CLI in `_BUILDER_ROUTED_CLIS` must trigger routing — pin
    so a future refactor that splits the set into a tuple/list of
    different shape doesn't silently drop entries."""
    monkeypatch.setenv("BUILDER_URL", "http://builder:8500")
    monkeypatch.setenv("WORKSPACES_ROOT", "/workspaces")
    for cli in _BUILDER_ROUTED_CLIS:
        # Use `--help` (or no args for ./gradlew) just to construct a
        # plausible command; routing is decided on first token only.
        cmd = f"{cli} --help" if cli != "./gradlew" else "./gradlew tasks"
        assert _should_route_to_builder(cmd, "/workspaces/proj") is True, (
            f"{cli!r} in _BUILDER_ROUTED_CLIS but not routed by "
            f"_should_route_to_builder — routing decision is "
            f"out of sync with the routed set"
        )
