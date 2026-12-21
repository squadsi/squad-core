"""
tests/test_v2_brain.py — Unit tests for v2/brain.py.

The LLM-backed `decide()` call itself is NOT exercised here — that
requires GLM_API_KEY and hits real network. For live verification use:

    python -m scripts.probe_models
    python tests/live_brain_probe.py   # optional live check

This file covers the deterministic parts:
  - JSON parsing tolerance (code fences, prefix/suffix noise, garbage)
  - Schema validation (required fields, enum values, confidence range)
  - BrainDecision typed accessors
  - Feature flag BRAIN_ROUTING_PHONES allowlist logic
"""
from __future__ import annotations

import os

import pytest

from v2.brain import (
    _INTENTS,
    _NEXT_ACTIONS,
    BrainDecision,
    _parse_decision,
    _validate_decision,
    brain_routing_enabled_for,
)

# ═════════════════════════════════════════════════════════════════════
# JSON parser — tolerant of code fences and noise
# ═════════════════════════════════════════════════════════════════════


class TestParseDecision:
    def test_empty_returns_empty_dict(self):
        assert _parse_decision("") == {}
        assert _parse_decision(None) == {}

    def test_plain_json(self):
        assert _parse_decision('{"intent": "new_task"}') == {"intent": "new_task"}

    def test_code_fenced_json(self):
        text = '```json\n{"intent": "new_task", "confidence": 0.9}\n```'
        result = _parse_decision(text)
        assert result == {"intent": "new_task", "confidence": 0.9}

    def test_code_fence_without_lang(self):
        text = '```\n{"intent": "feedback"}\n```'
        assert _parse_decision(text) == {"intent": "feedback"}

    def test_prefix_and_suffix_noise(self):
        text = 'Here is my answer: {"intent": "new_task"} hope that helps!'
        assert _parse_decision(text) == {"intent": "new_task"}

    def test_garbage_returns_empty(self):
        assert _parse_decision("this is not json at all") == {}

    def test_nested_json(self):
        text = '{"intent": "new_task", "meta": {"a": 1, "b": [1, 2]}}'
        result = _parse_decision(text)
        assert result["meta"]["a"] == 1
        assert result["meta"]["b"] == [1, 2]

    def test_multiline_plain(self):
        text = """{
            "intent": "feedback",
            "project_ids": ["proj_a", "proj_b"],
            "confidence": 0.75
        }"""
        result = _parse_decision(text)
        assert result["intent"] == "feedback"
        assert result["project_ids"] == ["proj_a", "proj_b"]


# ═════════════════════════════════════════════════════════════════════
# Schema validator — required fields + enum + range
# ═════════════════════════════════════════════════════════════════════


class TestValidateDecision:
    def _valid(self):
        return {
            "intent": "new_task",
            "next_action": "analyze",
            "project_ids": ["proj_xxx"],
            "confidence": 0.9,
            "reply_text": "",
            "reasoning": "user reported a bug in auth",
        }

    def test_minimal_valid(self):
        ok, reason = _validate_decision(self._valid())
        assert ok, reason

    def test_not_a_dict(self):
        ok, reason = _validate_decision("not a dict")
        assert not ok
        assert "not a dict" in reason

    @pytest.mark.parametrize("bad_intent", ["", "random", "task", None, 42])
    def test_unknown_intent_rejected(self, bad_intent):
        # Post-2026-04-18 refactor, the validated field is called
        # `routing_class` internally; `intent` is a legacy alias kept
        # for back-compat. The error message references the new name
        # — accept either in the assertion so future renames don't
        # break unrelated tests.
        d = self._valid()
        d["intent"] = bad_intent
        ok, reason = _validate_decision(d)
        assert not ok
        reason_lower = reason.lower()
        assert ("routing_class" in reason_lower) or ("intent" in reason_lower), (
            f"expected reason to mention routing_class or intent, got: {reason!r}"
        )

    @pytest.mark.parametrize("intent", list(_INTENTS))
    def test_all_declared_intents_accepted(self, intent):
        d = self._valid()
        d["intent"] = intent
        ok, _ = _validate_decision(d)
        assert ok

    @pytest.mark.parametrize("bad_action", ["", "do_stuff", None, 42])
    def test_unknown_next_action_rejected(self, bad_action):
        d = self._valid()
        d["next_action"] = bad_action
        ok, reason = _validate_decision(d)
        assert not ok
        assert "next_action" in reason.lower()

    @pytest.mark.parametrize("action", list(_NEXT_ACTIONS))
    def test_all_declared_actions_accepted(self, action):
        d = self._valid()
        d["next_action"] = action
        ok, _ = _validate_decision(d)
        assert ok

    def test_project_ids_must_be_list(self):
        d = self._valid()
        d["project_ids"] = "proj_xxx"
        ok, reason = _validate_decision(d)
        assert not ok
        assert "project_ids" in reason

    def test_project_ids_empty_list_ok(self):
        d = self._valid()
        d["project_ids"] = []
        ok, _ = _validate_decision(d)
        assert ok

    @pytest.mark.parametrize("bad_conf", [-0.1, 1.5, "high", None])
    def test_confidence_out_of_range_rejected(self, bad_conf):
        d = self._valid()
        d["confidence"] = bad_conf
        ok, reason = _validate_decision(d)
        assert not ok
        assert "confidence" in reason.lower()

    @pytest.mark.parametrize("conf", [0.0, 0.5, 1.0])
    def test_confidence_edges_ok(self, conf):
        d = self._valid()
        d["confidence"] = conf
        ok, _ = _validate_decision(d)
        assert ok


# ═════════════════════════════════════════════════════════════════════
# BrainDecision typed accessor wrapper
# ═════════════════════════════════════════════════════════════════════


class TestBrainDecision:
    def test_attribute_access(self):
        d = BrainDecision({
            "intent": "feedback",
            "project_ids": ["proj_a"],
            "continues_session": "sess_123",
            "next_action": "replan",
            "reply_text": "sure",
            "confidence": 0.85,
            "reasoning": "because",
        })
        assert d.intent == "feedback"
        assert d.project_ids == ["proj_a"]
        assert d.continues_session == "sess_123"
        assert d.next_action == "replan"
        assert d.reply_text == "sure"
        assert d.confidence == 0.85
        assert d.reasoning == "because"

    def test_missing_fields_return_defaults(self):
        d = BrainDecision({})
        assert d.intent == "unclear"
        assert d.project_ids == []
        assert d.continues_session == ""
        assert d.next_action == "reply"
        assert d.reply_text == ""
        assert d.confidence == 0.0
        assert d.reasoning == ""

    def test_confidence_as_string_handled(self):
        d = BrainDecision({"confidence": "0.7"})
        assert d.confidence == 0.7

    def test_confidence_garbage_returns_zero(self):
        d = BrainDecision({"confidence": "nonsense"})
        assert d.confidence == 0.0


# ═════════════════════════════════════════════════════════════════════
# Feature flag — BRAIN_ROUTING + BRAIN_ROUTING_PHONES allowlist
# ═════════════════════════════════════════════════════════════════════


class TestBrainRoutingFlag:
    @pytest.fixture(autouse=True)
    def _clean_env(self, tmp_path, monkeypatch):
        """Isolate each test from stray BRAIN_ROUTING env vars AND point
        the file-based flag at a temporary path so tests can't read a
        stray /app/.brain_routing_phones from a dev machine."""
        saved = {
            k: os.environ.get(k)
            for k in ("BRAIN_ROUTING", "BRAIN_ROUTING_PHONES")
        }
        os.environ.pop("BRAIN_ROUTING", None)
        os.environ.pop("BRAIN_ROUTING_PHONES", None)
        # Redirect the file-based allowlist to a temp path
        import v2.brain
        self._flag_file = tmp_path / "brain_routing_phones"
        monkeypatch.setattr(v2.brain, "_BRAIN_FLAG_FILE", str(self._flag_file))
        yield
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_default_off(self):
        # Default when nothing is set: OFF. Production deploys
        # explicitly opt in via BRAIN_ROUTING=true in .env.
        assert not brain_routing_enabled_for("905348707240")

    def test_explicit_false_off(self):
        os.environ["BRAIN_ROUTING"] = "false"
        assert not brain_routing_enabled_for("905348707240")

    def test_explicit_true_on_for_everyone(self):
        os.environ["BRAIN_ROUTING"] = "true"
        assert brain_routing_enabled_for("905348707240")
        assert brain_routing_enabled_for("")
        assert brain_routing_enabled_for("anything")

    def test_allowlist_env_match(self):
        os.environ["BRAIN_ROUTING_PHONES"] = "905348707240"
        assert brain_routing_enabled_for("905348707240")

    def test_allowlist_env_miss(self):
        os.environ["BRAIN_ROUTING_PHONES"] = "905348707240"
        assert not brain_routing_enabled_for("905111111111")

    def test_allowlist_env_multiple(self):
        os.environ["BRAIN_ROUTING_PHONES"] = "905348707240,905111111111"
        assert brain_routing_enabled_for("905348707240")
        assert brain_routing_enabled_for("905111111111")
        assert not brain_routing_enabled_for("905222222222")

    def test_global_true_beats_allowlist(self):
        os.environ["BRAIN_ROUTING"] = "true"
        os.environ["BRAIN_ROUTING_PHONES"] = "905111111111"
        assert brain_routing_enabled_for("905348707240")

    def test_global_false_beats_allowlist(self):
        os.environ["BRAIN_ROUTING"] = "false"
        os.environ["BRAIN_ROUTING_PHONES"] = "905348707240"
        assert not brain_routing_enabled_for("905348707240")

    def test_unknown_flag_value_defaults_off(self):
        # Unknown values fall through to the allowlist/default path.
        # With nothing else set, default is OFF.
        os.environ["BRAIN_ROUTING"] = "maybe"
        assert not brain_routing_enabled_for("905348707240")

    def test_file_allowlist_match(self):
        self._flag_file.write_text("905348707240\n")
        assert brain_routing_enabled_for("905348707240")

    def test_file_allowlist_miss(self):
        self._flag_file.write_text("905348707240\n")
        assert not brain_routing_enabled_for("905111111111")

    def test_file_allowlist_multiple_lines(self):
        self._flag_file.write_text("905348707240\n# a comment\n905111111111\n")
        assert brain_routing_enabled_for("905348707240")
        assert brain_routing_enabled_for("905111111111")
        assert not brain_routing_enabled_for("905222222222")

    def test_file_allowlist_comma_separated(self):
        self._flag_file.write_text("905348707240, 905111111111")
        assert brain_routing_enabled_for("905348707240")
        assert brain_routing_enabled_for("905111111111")

    def test_file_allowlist_only_comments_is_off(self):
        # Comments-only file parses to an empty set → no allowlist
        # in effect → default OFF.
        self._flag_file.write_text("# disabled\n# 905348707240\n")
        assert not brain_routing_enabled_for("905348707240")

    def test_env_allowlist_beats_file(self):
        self._flag_file.write_text("905111111111")
        os.environ["BRAIN_ROUTING_PHONES"] = "905348707240"
        assert brain_routing_enabled_for("905348707240")
        assert not brain_routing_enabled_for("905111111111")
