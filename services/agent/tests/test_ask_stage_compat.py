"""'ask' stage is a reasoning workload in stage-model compatibility (2026-06-16).

/ask investigates code to answer grounded questions — same class as analysis.
It must be in _REASONING_STAGES so the Nova-rejection guard protects it, and
it must accept reasoning-class models (deepseek-v4-pro, the chosen primary).
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from api.admin_stage_models import (
    _REASONING_STAGES,
    _validate_model_stage_compat,
)


def test_ask_is_a_reasoning_stage():
    assert "ask" in _REASONING_STAGES


def test_nova_rejected_on_ask():
    """Nova reasons poorly — forbidden on /ask just like on analysis."""
    with pytest.raises(HTTPException) as ei:
        _validate_model_stage_compat("ask", "us.amazon.nova-pro-v1:0")
    assert ei.value.status_code == 400


def test_deepseek_pro_allowed_on_ask():
    """The chosen /ask primary must pass compat (no raise)."""
    _validate_model_stage_compat("ask", "openai/deepseek-v4-pro")  # no exception
    # case-insensitive stage handling
    _validate_model_stage_compat("ASK", "openai/deepseek-v4-pro")
