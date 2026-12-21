"""Guard against whitespace-corrupt model_id (2026-06-13).

Prod incident: a stage_model_config row had model_id=' deepseek-v4-pro'
(leading space — an operator paste artifact). The resolver built
'openai/ deepseek-v4-pro', litellm stripped the prefix, and DeepSeek's
exact-match API 400'd:
  "supported names are deepseek-v4-pro ... but you passed  deepseek-v4-pro"

The corrupt row was healed in-place (btrim). These pin the two code
guards that stop recurrence:
  1. The resolver strips model_id when building the litellm string.
  2. The admin upsert strips model_id at the write boundary.
"""
from __future__ import annotations

import inspect


def test_resolver_strips_model_id_whitespace():
    """v2.stage_models must strip model_id before building the litellm
    string, so a corrupt row never produces 'openai/ deepseek-v4-pro'.
    Source-pin: the resolver reads from the DB, so a runtime test would
    need a seeded stage_model_config row."""
    from v2 import stage_models
    src = inspect.getsource(stage_models)
    # The model_id read must be stripped.
    assert 'model_id = (r["model_id"] or "").strip()' in src, (
        "the resolver must strip whitespace from model_id"
    )


def test_upsert_strips_model_id_whitespace():
    """The admin upsert must strip model_id at the write boundary so a
    paste artifact can never enter the table."""
    from api import admin_stage_models
    src = inspect.getsource(admin_stage_models.upsert)
    assert 'body.model_id = (body.model_id or "").strip()' in src, (
        "upsert must strip model_id before validation + write"
    )
    # And it must happen BEFORE the validators read it.
    strip_pos = src.index("body.model_id = (body.model_id")
    validate_pos = src.index("_validate_model_stage_compat")
    assert strip_pos < validate_pos, (
        "strip must precede the validators so they see the clean value"
    )


def test_litellm_string_build_has_no_space_after_slash():
    """Belt-and-braces: the f-string that builds the litellm model must
    not introduce a space (it's f'{prefix}/{model_id}', no space). If a
    refactor ever changed it to f'{prefix}/ {model_id}' this catches it."""
    from v2 import stage_models
    src = inspect.getsource(stage_models)
    assert 'f"{prefix}/{model_id}"' in src
    assert 'f"{prefix}/ {model_id}"' not in src  # the bug shape
    assert 'f"{kind}/{model_id}"' in src
