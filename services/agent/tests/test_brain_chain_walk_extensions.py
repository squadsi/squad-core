"""Regression for the 2026-06-03 brain fallback extensions.

Brain's `_llm_structured_call` walks the chain on fatal model errors
and empty/unparseable responses. Pre-fix, two failure modes did NOT
walk:

  1. Transient errors (timeout, rate-limit, quota, network blip) —
     brain bailed because they didn't match `_FATAL_MODEL_FRAGMENTS`.
     But these are EXACTLY the conditions where a sibling provider
     is most likely to succeed.

  2. Low-confidence parsed responses — brain accepted them as success
     even when the parsed dict's `confidence` field was below the
     founder's 0.72 floor. Customer's routing decision got made on a
     38%-confidence call instead of walking to a more confident model.

Both gaps are closed by inline gates inside brain's existing loop
(not a full migration to v2.chain_walker — brain's loop has too much
side-effect machinery for full extraction). These tests lock the new
behavior at the function boundary.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch


def _patch_brain_deps():
    """Common patching: stub claude_runner helpers brain pulls in at
    function-call time, plus the cost/db side-effects we don't care
    about for these tests."""
    return patch.multiple(
        "v2.brain",
        time=MagicMock(perf_counter=MagicMock(side_effect=lambda: 0.0)),
    )


def test_brain_walks_on_transient_error_not_just_fatal():
    """Pre-fix brain bailed on `TimeoutError` because it wasn't in
    `_FATAL_MODEL_FRAGMENTS`. Post-fix, brain walks for any error
    that isn't a clear programmer mistake (auth missing, bad URL).
    """
    import litellm

    import v2.brain as brain

    chain = [("primary", "p1"), ("secondary", "p2")]
    state = {"calls": 0}

    def _primary(_t):
        return chain[0]

    def _fallback(current, _t):
        for i, (m, _) in enumerate(chain):
            if m == current and i + 1 < len(chain):
                return chain[i + 1]
        return ("", "")

    def _fake_completion(*args, **kwargs):
        state["calls"] += 1
        model = kwargs.get("model")
        if model == "primary":
            # Transient timeout — pre-fix this caused brain to bail.
            raise TimeoutError("read timeout after 60s")
        # Secondary: clean JSON response.
        msg = MagicMock()
        msg.content = '{"intent": "ok", "confidence": 0.95}'
        msg.tool_calls = None
        choice = MagicMock()
        choice.message = msg
        choice.finish_reason = "stop"
        resp = MagicMock()
        resp.choices = [choice]
        resp.usage = MagicMock(prompt_tokens=100, completion_tokens=20)
        return resp

    with patch("claude_runner._get_litellm_model", side_effect=_primary), \
         patch("claude_runner._get_litellm_fallback", side_effect=_fallback), \
         patch("claude_runner._glm_kwargs", return_value={}), \
         patch("claude_runner._safe_temperature", return_value=0.0), \
         patch("claude_runner._extract_response",
               side_effect=lambda r: r.choices[0].message.content), \
         patch.object(litellm, "completion", side_effect=_fake_completion), \
         patch("cost.explicit_charge.mark_skip_hook_charge"), \
         patch("cost.explicit_charge.charge_completion"), \
         patch("db.log_llm_decision"):
        out = brain._llm_structured_call(
            system_prompt="s",
            user_prompt="u",
            task_type="routing",
        )

    assert out["ok"] is True, f"brain bailed instead of walking: {out}"
    assert state["calls"] == 2
    assert out["model"] == "secondary"
    assert out["parsed"]["confidence"] == 0.95


def test_brain_walks_on_low_confidence():
    """Founder rule: confidence < 0.72 walks to next model. Primary
    returns 0.45 — too low. Walker tries secondary which returns
    0.92."""
    import litellm

    import v2.brain as brain

    chain = [("primary", "p1"), ("secondary", "p2")]
    state = {"calls": []}

    def _primary(_t):
        return chain[0]

    def _fallback(current, _t):
        for i, (m, _) in enumerate(chain):
            if m == current and i + 1 < len(chain):
                return chain[i + 1]
        return ("", "")

    def _fake_completion(*args, **kwargs):
        model = kwargs.get("model")
        state["calls"].append(model)
        msg = MagicMock()
        if model == "primary":
            msg.content = '{"intent": "uncertain", "confidence": 0.45}'
        else:
            msg.content = '{"intent": "clearly_fix", "confidence": 0.92}'
        msg.tool_calls = None
        choice = MagicMock()
        choice.message = msg
        choice.finish_reason = "stop"
        resp = MagicMock()
        resp.choices = [choice]
        resp.usage = MagicMock(prompt_tokens=100, completion_tokens=20)
        return resp

    with patch("claude_runner._get_litellm_model", side_effect=_primary), \
         patch("claude_runner._get_litellm_fallback", side_effect=_fallback), \
         patch("claude_runner._glm_kwargs", return_value={}), \
         patch("claude_runner._safe_temperature", return_value=0.0), \
         patch("claude_runner._extract_response",
               side_effect=lambda r: r.choices[0].message.content), \
         patch.object(litellm, "completion", side_effect=_fake_completion), \
         patch("cost.explicit_charge.mark_skip_hook_charge"), \
         patch("cost.explicit_charge.charge_completion"), \
         patch("db.log_llm_decision"):
        out = brain._llm_structured_call(
            system_prompt="s",
            user_prompt="u",
            task_type="routing",
        )

    assert out["ok"] is True
    assert state["calls"] == ["primary", "secondary"]
    assert out["parsed"]["confidence"] == 0.92
    assert out["model"] == "secondary"


def test_brain_high_confidence_does_not_walk():
    """100%-sure-primary-failed contract: if primary returns
    confidence >= 0.72, brain MUST NOT walk. Walking unnecessarily
    burns LLM budget on a healthy primary."""
    import litellm

    import v2.brain as brain

    state = {"calls": []}

    def _primary(_t):
        return ("primary", "p1")

    def _fallback(current, _t):
        return ("secondary", "p2")

    def _fake_completion(*args, **kwargs):
        state["calls"].append(kwargs.get("model"))
        msg = MagicMock()
        msg.content = '{"intent": "fix", "confidence": 0.85}'
        msg.tool_calls = None
        choice = MagicMock()
        choice.message = msg
        choice.finish_reason = "stop"
        resp = MagicMock()
        resp.choices = [choice]
        resp.usage = MagicMock(prompt_tokens=100, completion_tokens=20)
        return resp

    with patch("claude_runner._get_litellm_model", side_effect=_primary), \
         patch("claude_runner._get_litellm_fallback", side_effect=_fallback), \
         patch("claude_runner._glm_kwargs", return_value={}), \
         patch("claude_runner._safe_temperature", return_value=0.0), \
         patch("claude_runner._extract_response",
               side_effect=lambda r: r.choices[0].message.content), \
         patch.object(litellm, "completion", side_effect=_fake_completion), \
         patch("cost.explicit_charge.mark_skip_hook_charge"), \
         patch("cost.explicit_charge.charge_completion"), \
         patch("db.log_llm_decision"):
        out = brain._llm_structured_call(
            system_prompt="s",
            user_prompt="u",
            task_type="routing",
        )

    assert out["ok"] is True
    assert state["calls"] == ["primary"], (
        "brain walked on a healthy primary — violates the "
        "100%-sure-primary-failed contract."
    )


def test_brain_no_confidence_field_does_not_walk():
    """When the parsed dict has no `confidence` key (e.g. metadata
    schema doesn't include it), brain must accept it normally — the
    low-confidence gate ABSTAINS, doesn't fail-closed."""
    import litellm

    import v2.brain as brain

    state = {"calls": []}

    def _fake_completion(*args, **kwargs):
        state["calls"].append(kwargs.get("model"))
        msg = MagicMock()
        msg.content = '{"branch_name": "feat/x", "commit_title": "do thing"}'
        msg.tool_calls = None
        choice = MagicMock()
        choice.message = msg
        choice.finish_reason = "stop"
        resp = MagicMock()
        resp.choices = [choice]
        resp.usage = MagicMock(prompt_tokens=100, completion_tokens=20)
        return resp

    with patch("claude_runner._get_litellm_model", return_value=("primary", "p1")), \
         patch("claude_runner._get_litellm_fallback", return_value=("secondary", "p2")), \
         patch("claude_runner._glm_kwargs", return_value={}), \
         patch("claude_runner._safe_temperature", return_value=0.0), \
         patch("claude_runner._extract_response",
               side_effect=lambda r: r.choices[0].message.content), \
         patch.object(litellm, "completion", side_effect=_fake_completion), \
         patch("cost.explicit_charge.mark_skip_hook_charge"), \
         patch("cost.explicit_charge.charge_completion"), \
         patch("db.log_llm_decision"):
        out = brain._llm_structured_call(
            system_prompt="s",
            user_prompt="u",
            task_type="metadata",
        )

    assert out["ok"] is True
    assert state["calls"] == ["primary"]


def test_brain_does_not_walk_on_clear_programmer_bug():
    """If the error is a clear programmer mistake (missing API key,
    malformed URL), siblings would fail identically. Walker bails
    cleanly so the operator sees the real error instead of N
    identical fallback failures."""
    import litellm

    import v2.brain as brain

    state = {"calls": []}

    def _fake_completion(*args, **kwargs):
        state["calls"].append(kwargs.get("model"))
        raise RuntimeError("missing api key for provider")

    with patch("claude_runner._get_litellm_model", return_value=("primary", "p1")), \
         patch("claude_runner._get_litellm_fallback", return_value=("secondary", "p2")), \
         patch("claude_runner._glm_kwargs", return_value={}), \
         patch("claude_runner._safe_temperature", return_value=0.0), \
         patch("claude_runner._extract_response", return_value=""), \
         patch.object(litellm, "completion", side_effect=_fake_completion), \
         patch("cost.explicit_charge.mark_skip_hook_charge"), \
         patch("cost.explicit_charge.charge_completion"), \
         patch("db.log_llm_decision"):
        out = brain._llm_structured_call(
            system_prompt="s",
            user_prompt="u",
            task_type="routing",
        )

    assert out["ok"] is False
    assert state["calls"] == ["primary"], (
        "Brain walked on a clear programmer bug — siblings would have "
        "failed identically, that's wasted LLM budget."
    )
