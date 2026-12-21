"""Routing/classification max_tokens cap (2026-06-14).

intent_router (and the inbound message classifier) requested
`max_tokens=model_out_limit(model)` for what is a TINY JSON
classification output. For Bedrock-hosted routing models that overshoots
the provider's per-request ceiling: claude-haiku-4-5 / nova-pro reject a
requested max_tokens > 10000 with
  BedrockException "The maximum tokens you requested exceeds the model
  limit of 10000"
— a 400 that fails the ENTIRE routing chain, so the inbound message
never gets classified and the user's action (e.g. a spec revision) is
silently dropped ("revision failed"). Observed since 2026-06-08.

Fix: cap routing/classification requests at a small, classification-
appropriate size (≤2000), never above the model's own limit. Source-
pinned so a refactor can't reintroduce the unbounded request.
"""
from __future__ import annotations

import inspect


def test_intent_router_caps_max_tokens():
    from v2 import intent_router
    src = inspect.getsource(intent_router)
    # the routing call must NOT pass an unbounded model_out_limit
    assert "min(model_out_limit(_ir_model), 2000)" in src, (
        "intent_router must cap routing max_tokens (<=2000) to stay under "
        "Bedrock's per-model request ceiling"
    )
    # and the raw unbounded form must be gone from the brain call
    assert "max_tokens=model_out_limit(_ir_model)" not in src


def test_message_classifier_project_pick_caps_max_tokens():
    from v2.orchestration import message_classifier
    src = inspect.getsource(message_classifier)
    # the live project-pick classification call is capped
    assert "min(model_out_limit(_mc1_model), 2000)" in src


def test_cap_is_under_bedrock_ceiling_for_haiku():
    """The capped value must be <= 10000 (Bedrock's ceiling) even for a
    model whose model_out_limit is far higher (haiku-4.5 → 64000)."""
    from claude_runner import model_out_limit
    haiku = "bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0"
    capped = min(model_out_limit(haiku), 2000)
    assert capped <= 10000
    assert capped == 2000  # the cap, not the 64000 model limit
