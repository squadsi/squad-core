"""Tests for the language → adapter registry."""

from __future__ import annotations

from v2.contracts import csharp, typescript
from v2.contracts.registry import (
    adapter_for_language,
    adapter_for_project,
    supported_languages,
)


def test_typescript_lookup():
    assert adapter_for_language("typescript") is typescript
    assert adapter_for_language("ts") is typescript
    assert adapter_for_language("tsx") is typescript
    assert adapter_for_language("TypeScript") is typescript
    assert adapter_for_language("angular") is typescript


def test_csharp_lookup():
    assert adapter_for_language("csharp") is csharp
    assert adapter_for_language("c#") is csharp
    assert adapter_for_language("cs") is csharp
    assert adapter_for_language(".NET") is csharp


def test_unknown_language_returns_none():
    assert adapter_for_language("erlang") is None
    assert adapter_for_language("") is None
    assert adapter_for_language(None) is None


def test_adapter_for_project_via_settings_languages():
    project = {"settings": {"languages": ["typescript"]}}
    assert adapter_for_project(project) is typescript


def test_adapter_for_project_via_top_level_languages():
    project = {"languages": ["csharp"]}
    assert adapter_for_project(project) is csharp


def test_adapter_for_project_via_atlas_extension_dicts():
    """Atlas stores languages as list of dicts: [{extension: '.ts', count: 42}]"""
    project = {"settings": {"languages": [
        {"extension": ".ts", "count": 100},
        {"extension": ".html", "count": 50},
    ]}}
    assert adapter_for_project(project) is typescript


def test_adapter_for_project_picks_first_known():
    """Multi-language project — the FIRST language with an adapter wins."""
    project = {"settings": {"languages": ["erlang", "csharp", "typescript"]}}
    # First adapter found in iteration is csharp.
    assert adapter_for_project(project) is csharp


def test_adapter_for_project_no_settings():
    assert adapter_for_project({}) is None
    assert adapter_for_project(None) is None


def test_supported_languages_lists_known():
    langs = supported_languages()
    for required in ("typescript", "csharp", "ts", "cs"):
        assert required in langs
