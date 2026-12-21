"""Tests for v2.tools.screenshot_tool — the agent's eyes.

Most of the behaviour requires a real BROWSER_URL pointing at a
running Playwright service, so these tests cover the deterministic
parts: schema correctness, error paths, and dispatch wiring.
"""
from __future__ import annotations

import asyncio
import os

import pytest

from v2.tools.screenshot_tool import (
    SCREENSHOT_TOOL_DESCRIPTION,
    SCREENSHOT_TOOL_INPUT_SCHEMA,
    SCREENSHOT_TOOL_NAME,
    build_screenshot_langchain_tool,
    screenshot_url,
)


class TestSchema:
    def test_tool_name_is_canonical(self):
        assert SCREENSHOT_TOOL_NAME == "screenshot"

    def test_description_mentions_vision(self):
        # The LLM has to know this tool gives it vision feedback,
        # not just a screenshot blob.
        assert "vision" in SCREENSHOT_TOOL_DESCRIPTION.lower()

    def test_url_is_required(self):
        assert "url" in SCREENSHOT_TOOL_INPUT_SCHEMA["required"]

    def test_optional_fields(self):
        props = SCREENSHOT_TOOL_INPUT_SCHEMA["properties"]
        for opt in ("route", "wait_for", "brand_reference"):
            assert opt in props

    def test_brand_reference_documented(self):
        # Brand reference is the highest-leverage parameter — it makes
        # the visual analysis explicitly compare. Description must
        # surface this.
        props = SCREENSHOT_TOOL_INPUT_SCHEMA["properties"]
        assert "primary" in props["brand_reference"]["description"].lower() or \
               "color" in props["brand_reference"]["description"].lower() or \
               "brand" in props["brand_reference"]["description"].lower()


class TestErrorPaths:
    def setup_method(self):
        # Ensure BROWSER_URL is unset for these tests so we exercise
        # the graceful-degradation path.
        os.environ.pop("BROWSER_URL", None)

    def test_empty_url_rejected(self):
        result = asyncio.run(screenshot_url(""))
        assert "url is required" in result

    def test_browser_url_unset_graceful(self):
        result = asyncio.run(screenshot_url("http://example.com"))
        # Must surface the actual reason, not crash
        assert "BROWSER_URL" in result or "unavailable" in result.lower()
        # Must contain enough info for the agent to know it's a config
        # issue, not a transient network blip
        assert "[screenshot tool" in result

    def test_route_normalization(self):
        # If route lacks leading slash, it should be added
        # (We can't fully test without a browser, but we can verify
        # the tool doesn't crash with various route shapes.)
        for r in ("", "/", "courses", "/courses", "/lessons/123"):
            result = asyncio.run(screenshot_url("http://example.com", route=r))
            assert isinstance(result, str)
            assert len(result) > 0


class TestLangchainBridge:
    def test_returns_list(self):
        result = build_screenshot_langchain_tool()
        # langchain may not be installed in some test environments —
        # in that case we get []. In dev/prod it returns 1 tool.
        assert isinstance(result, list)

    def test_tool_name_when_available(self):
        result = build_screenshot_langchain_tool()
        if not result:
            pytest.skip("langchain not available in this environment")
        assert result[0].name == "screenshot"

    def test_tool_description_when_available(self):
        result = build_screenshot_langchain_tool()
        if not result:
            pytest.skip("langchain not available")
        assert result[0].description == SCREENSHOT_TOOL_DESCRIPTION


class TestClaudeRunnerIntegration:
    """Verifies the tool is wired into claude_runner's TOOLS surface."""

    def test_tool_def_builds(self):
        from claude_runner import _screenshot_tool_def
        td = _screenshot_tool_def()
        assert td.get("name") == "screenshot"
        assert "url" in td["input_schema"]["properties"]
        assert "url" in td["input_schema"]["required"]

    def test_exec_tool_dispatches_screenshot(self):
        # Should hit the screenshot dispatch branch and return text
        # (not raise, not return None)
        from claude_runner import _exec_tool
        os.environ.pop("BROWSER_URL", None)
        result = _exec_tool("screenshot", {"url": "http://example.com"}, "/tmp", {})
        assert isinstance(result, str)
        # Without BROWSER_URL we should see the unavailable message
        assert ("BROWSER_URL" in result or "unavailable" in result.lower())

    def test_exec_tool_rejects_no_url(self):
        from claude_runner import _exec_tool
        result = _exec_tool("screenshot", {}, "/tmp", {})
        assert "url is required" in result

    def test_exec_tool_rejects_blank_url(self):
        from claude_runner import _exec_tool
        result = _exec_tool("screenshot", {"url": "   "}, "/tmp", {})
        assert "url is required" in result
