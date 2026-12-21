"""Unit tests for v2.agents.design_grounding pure-logic helpers.

The async helpers (`_fetch_repo_tree`, `_fetch_file`,
`extract_design_grounding`) require GitHub I/O and are tested via
integration. This file covers the pure parsing + selection logic.
"""
from __future__ import annotations

import pytest

from v2.agents.design_grounding import (
    _is_ui_rebuild_spec,
    _looks_like_frontend,
    _parse_color_tokens_from_scss,
    _parse_fonts_from_scss,
    _parse_tailwind_prefix,
    _pick_brand_source,
)


class TestIsUiRebuildSpec:
    def test_sprint_with_rebuild_intent_passes(self):
        assert _is_ui_rebuild_spec({
            "scope_hint": "sprint",
            "intent": "rebuild lesson and course components",
        }) is True

    def test_sprint_with_arabic_rebuild_intent_passes(self):
        assert _is_ui_rebuild_spec({
            "scope_hint": "sprint",
            "intent": "إعادة بناء مكونات الدروس",
        }) is True

    def test_targeted_with_redesign_in_todo_passes(self):
        assert _is_ui_rebuild_spec({
            "scope_hint": "targeted",
            "intent": "fix course list",
            "todos": [{"description": "redesign the course card layout"}],
        }) is True

    def test_chat_scope_skips(self):
        assert _is_ui_rebuild_spec({
            "scope_hint": "chat",
            "intent": "rebuild thing",
        }) is False

    def test_question_scope_skips(self):
        assert _is_ui_rebuild_spec({
            "scope_hint": "question",
            "intent": "what is rebuild",
        }) is False

    def test_minimal_scope_skips(self):
        assert _is_ui_rebuild_spec({
            "scope_hint": "minimal",
            "intent": "rebuild a thing",
        }) is False

    def test_no_rebuild_keyword_in_targeted_skips(self):
        assert _is_ui_rebuild_spec({
            "scope_hint": "targeted",
            "intent": "fix login bug",
            "todos": [{"description": "validate JWT signature"}],
        }) is False


class TestLooksLikeFrontend:
    def test_tsx_in_languages_passes(self):
        assert _looks_like_frontend({
            "name": "x", "languages": [{"ext": ".tsx", "count": 100}]
        }) is True

    def test_scss_in_languages_passes(self):
        assert _looks_like_frontend({
            "name": "x", "languages": [{"ext": ".scss", "count": 50}]
        }) is True

    def test_only_python_skips(self):
        # No frontend ext + name doesn't have UI keyword
        assert _looks_like_frontend({
            "name": "backend-api", "languages": [{"ext": ".py", "count": 200}]
        }) is False

    def test_name_fallback_portal(self):
        assert _looks_like_frontend({
            "name": "Student Portal", "languages": []
        }) is True

    def test_name_fallback_website(self):
        assert _looks_like_frontend({
            "name": "Example Website", "languages": []
        }) is True


class TestPickBrandSource:
    def _project(self, pid, name, **kw):
        return {
            "id": pid, "name": name,
            "languages": [{"ext": ".tsx", "count": 100}],
            **kw,
        }

    def test_picks_design_system_over_website(self):
        spec = {"projects": {
            "P1": {"role": "reference"},
            "P2": {"role": "reference"},
        }}
        projects = [
            self._project("P1", "Example Website"),
            self._project("P2", "Example Design System"),
        ]
        picked = _pick_brand_source(spec, projects)
        assert picked is not None
        assert picked["id"] == "P2"

    def test_picks_website_when_no_design_system(self):
        spec = {"projects": {
            "P1": {"role": "reference"},
            "P2": {"role": "reference"},
        }}
        projects = [
            self._project("P1", "Some App"),
            self._project("P2", "Example Website"),
        ]
        picked = _pick_brand_source(spec, projects)
        assert picked is not None
        assert picked["id"] == "P2"

    def test_skips_admin_panel(self):
        spec = {"projects": {
            "P1": {"role": "reference"},
        }}
        projects = [self._project("P1", "Example Admin Panel")]
        assert _pick_brand_source(spec, projects) is None

    def test_skips_dashboard(self):
        spec = {"projects": {
            "P1": {"role": "reference"},
        }}
        projects = [self._project("P1", "Admin Dashboard")]
        assert _pick_brand_source(spec, projects) is None

    def test_skips_non_reference_role(self):
        spec = {"projects": {
            "P1": {"role": "edit"},
        }}
        projects = [self._project("P1", "Example Website")]
        assert _pick_brand_source(spec, projects) is None

    def test_falls_back_to_first_frontend_reference(self):
        # No name match, but frontend ref project exists → pick it
        spec = {"projects": {
            "P1": {"role": "reference"},
        }}
        projects = [self._project("P1", "Some Random Frontend App")]
        picked = _pick_brand_source(spec, projects)
        assert picked is not None
        assert picked["id"] == "P1"


class TestParseColorTokensFromScss:
    def test_extracts_hex_tokens(self):
        scss = """
        :root {
          --primary-color: #FF5655;
          --ui-1: #17161B;
          --ui-2: #4F4D5B;
        }
        """
        result = _parse_color_tokens_from_scss(scss)
        assert result["primary-color"] == "#ff5655"
        assert result["ui-1"] == "#17161b"
        assert result["ui-2"] == "#4f4d5b"

    def test_handles_short_hex(self):
        result = _parse_color_tokens_from_scss("--accent: #f55;")
        assert result["accent"] == "#f55"

    def test_skips_non_hex_values(self):
        scss = """
        :root {
          --primary-color: #FF5655;
          --bg: white;
          --shadow: rgba(0,0,0,0.1);
        }
        """
        result = _parse_color_tokens_from_scss(scss)
        assert "primary-color" in result
        assert "bg" not in result
        assert "shadow" not in result

    def test_empty_input(self):
        assert _parse_color_tokens_from_scss("") == {}
        assert _parse_color_tokens_from_scss(None) == {}


class TestParseFontsFromScss:
    def test_extracts_font_family(self):
        scss = """
        body { font-family: 'Inter', sans-serif; }
        h1 { font-family: 'Almarai'; }
        """
        result = _parse_fonts_from_scss(scss)
        assert "Inter" in result
        assert "Almarai" in result

    def test_dedupes_fonts(self):
        scss = """
        body { font-family: 'Inter'; }
        h1 { font-family: 'Inter', sans-serif; }
        """
        result = _parse_fonts_from_scss(scss)
        assert result.count("Inter") == 1

    def test_caps_at_eight(self):
        scss = "\n".join(
            f"a{i} {{ font-family: 'Font{i}'; }}" for i in range(20)
        )
        result = _parse_fonts_from_scss(scss)
        assert len(result) == 8

    def test_empty_input(self):
        assert _parse_fonts_from_scss("") == []


class TestParseTailwindPrefix:
    def test_extracts_prefix(self):
        config = """
        module.exports = {
          prefix: 'tw-',
          theme: { extend: {} },
        };
        """
        assert _parse_tailwind_prefix(config) == "tw-"

    def test_extracts_double_quoted(self):
        config = "module.exports = { prefix: \"tailwind-\", };"
        assert _parse_tailwind_prefix(config) == "tailwind-"

    def test_returns_empty_when_no_prefix(self):
        config = "module.exports = { theme: {} };"
        assert _parse_tailwind_prefix(config) == ""

    def test_empty_input(self):
        assert _parse_tailwind_prefix("") == ""
