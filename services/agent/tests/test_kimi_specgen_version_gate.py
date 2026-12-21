"""Version-scoped Kimi spec_generation ban (2026-06-13).

The blanket Kimi spec_generation ban was narrowed to a version gate after
a faithful re-test (real _SYSTEM_PROMPT + submit_spec tool, 6 ambiguous
prompts, blind Sonnet judge) scored kimi-k2.7-code at 9.5/10 with 0
hallucinations — beating the allowed deepseek-v4-pro (8.83). The ban now
blocks only the versions that earned it (k2.x, x<2.7) + unversioned Kimi;
k2.7+ is allowed on spec_generation.
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from api.admin_stage_models import (
    _kimi_specgen_banned,
    _validate_model_stage_compat,
)


def test_old_kimi_blocked_from_specgen():
    assert _kimi_specgen_banned("kimi-k2.6") is True
    assert _kimi_specgen_banned("kimi-k2.5") is True
    # unversioned / unknown Kimi → blocked (conservative default)
    assert _kimi_specgen_banned("kimi") is True
    assert _kimi_specgen_banned("moonshot-v1-32k") is True


def test_new_kimi_allowed_on_specgen():
    assert _kimi_specgen_banned("kimi-k2.7-code") is False
    assert _kimi_specgen_banned("moonshot/kimi-k2.7-code") is False


def test_non_kimi_never_specgen_banned():
    for m in ("deepseek-v4-pro", "glm-5", "us.anthropic.claude-sonnet-4-6"):
        assert _kimi_specgen_banned(m) is False


def test_validate_rejects_old_kimi_on_specgen():
    with pytest.raises(HTTPException) as ei:
        _validate_model_stage_compat("spec_generation", "kimi-k2.6")
    assert ei.value.status_code == 400
    assert "spec_generation" in ei.value.detail


def test_validate_allows_new_kimi_on_specgen():
    # Should NOT raise for k2.7-code on spec_generation.
    _validate_model_stage_compat("spec_generation", "kimi-k2.7-code")


def test_old_kimi_still_fine_on_other_stages():
    # The ban is spec_generation-scoped only — Kimi is allowed elsewhere.
    _validate_model_stage_compat("execution", "kimi-k2.6")
    _validate_model_stage_compat("planning", "kimi-k2.6")
