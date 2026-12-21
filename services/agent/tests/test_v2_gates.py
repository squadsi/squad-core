"""
tests/test_v2_gates.py — PR-3 Validation Gate Tests.

The old 77-test suite was driven by a regex `_ANALYSIS_REQUIRED` list
that was constantly out of sync with real LLM output. PR-3 replaced
that regex with a single v2.brain.classify() call, so these tests now
cover:

  1. The deterministic pre-checks (empty, too short) that stay in
     pure Python and never touch the LLM.
  2. The integration shape: validate_analysis() / is_refusal() /
     is_technical_text() call classify() with the right prompt and
     interpret the response correctly.
  3. The LLM-failure fallback behavior: an empty result from classify
     must not silently block the pipeline.

Live classification behavior is verified separately by
scripts/probe_models.py and the e2e tests on the agent container.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from v2.gates import (
    analysis_has_changes_for_project,
    is_refusal,
    is_technical_text,
    order_projects_for_execution,
    pick_execution_repo,
    sanitize_analysis,
    validate_analysis,
    validate_execution_result,
)

# ═════════════════════════════════════════════════════════════════════
# Deterministic pre-checks — these don't touch classify()
# ═════════════════════════════════════════════════════════════════════


class TestValidateAnalysisDeterministic:
    """Empty / length-floor checks that never invoke the LLM."""

    def test_empty_string_rejected(self):
        with patch("v2.gates.classify") as mock:
            ok, reason = validate_analysis("")
            assert ok is False
            assert "empty" in reason.lower()
            mock.assert_not_called()

    def test_whitespace_only_rejected(self):
        with patch("v2.gates.classify") as mock:
            ok, reason = validate_analysis("   \n\n\t  ")
            assert ok is False
            assert "empty" in reason.lower()
            mock.assert_not_called()

    def test_too_short_rejected(self):
        with patch("v2.gates.classify") as mock:
            ok, reason = validate_analysis("File: `foo.py` — tiny")
            assert ok is False
            assert "too short" in reason.lower()
            mock.assert_not_called()

    def test_exactly_500_chars_reaches_classifier(self):
        # Confirms the length floor is inclusive of >= 500, and that
        # classify() is invoked for anything at the floor or above.
        text = "x" * 500
        with patch("v2.gates.classify", return_value={"valid": True}) as mock:
            ok, _ = validate_analysis(text)
            assert ok is True
            mock.assert_called_once()


# ═════════════════════════════════════════════════════════════════════
# validate_analysis integration with classify()
# ═════════════════════════════════════════════════════════════════════


def _long_text(core: str = "The bug is in src/foo.py line 42.") -> str:
    """Pad a short core above the 500-char floor so deterministic
    checks let us reach classify()."""
    return core + "\nRealistic context line.\n" * 30


class TestValidateAnalysisClassifyIntegration:
    def test_valid_response_passes(self):
        with patch("v2.gates.classify", return_value={
            "valid": True,
            "is_refusal": False,
            "is_preamble": False,
            "has_tool_tag_leak": False,
            "has_file_refs": True,
            "has_actionable_plan": True,
            "reason": "Valid analysis with diagnosis + file refs.",
            "confidence": 0.95,
        }) as mock:
            ok, reason = validate_analysis(_long_text())
            assert ok is True
            assert reason == "ok"
            mock.assert_called_once()

    def test_feature_plan_passes(self):
        # Regression: session a1f0bdd7 — a valid feature-implementation
        # plan was blocked because the old gate prompt demanded a "bug
        # diagnosis". Feature requests legitimately have no diagnosis,
        # so the gate must accept has_actionable_plan on its own.
        with patch("v2.gates.classify", return_value={
            "valid": True,
            "is_refusal": False,
            "is_preamble": False,
            "has_tool_tag_leak": False,
            "has_file_refs": True,
            "has_actionable_plan": True,
            "reason": "Valid feature plan with concrete steps + file refs.",
            "confidence": 0.92,
        }):
            ok, reason = validate_analysis(_long_text())
            assert ok is True
            assert reason == "ok"

    def test_refusal_rejected(self):
        with patch("v2.gates.classify", return_value={
            "valid": False,
            "is_refusal": True,
            "is_preamble": False,
            "has_tool_tag_leak": False,
            "has_file_refs": False,
            "has_actionable_plan": False,
            "reason": "Refusal — asks user to paste code.",
            "confidence": 0.9,
        }):
            ok, reason = validate_analysis(_long_text())
            assert ok is False
            assert "refusal" in reason.lower() or "paste" in reason.lower()

    def test_preamble_rejected(self):
        with patch("v2.gates.classify", return_value={
            "valid": False,
            "is_preamble": True,
            "reason": "Preamble only, no findings.",
            "confidence": 0.88,
        }):
            ok, reason = validate_analysis(_long_text())
            assert ok is False
            assert "preamble" in reason.lower() or "no findings" in reason.lower()

    def test_tool_tag_leak_rejected(self):
        # A REAL leak: a literal <read_file> tag in the text. The
        # deterministic backstop confirms the leak (regex matches), so
        # the classifier's has_tool_tag_leak=True is trusted.
        leaky = _long_text("Bug in src/foo.py. <read_file>src/foo.py</read_file>")
        with patch("v2.gates.classify", return_value={
            "valid": False,
            "has_tool_tag_leak": True,
            "reason": "Leaked tool tags in output.",
            "confidence": 0.95,
        }):
            ok, reason = validate_analysis(leaky)
            assert ok is False
            assert "tool" in reason.lower() or "leak" in reason.lower()

    def test_spurious_tool_tag_leak_on_json_plan_rescued(self):
        # Regression: spec ms_53ef58efec894135 (2026-05-20). The GATE-1
        # classifier was run on PLANNER output, saw the legitimate
        # `{"machine_plan": ...}` JSON contract, and reported
        # has_tool_tag_leak=true ("tool-tag-like JSON structure"). That
        # spurious flag blocked the rescue path and a valid plan was
        # killed. The deterministic backstop must override the flag —
        # there is no literal <tool> XML in the text — so the rescue
        # (has_plan + has_refs, no refusal, no real leak) fires.
        plan = _long_text(
            'Root cause in MAS.Services/Services/APIService.cs line 16796.\n'
            '{"machine_plan": {"files_to_modify": '
            '[{"path": "MAS.Services/Services/APIService.cs"}]}}'
        )
        with patch("v2.gates.classify", return_value={
            "valid": False,
            "is_refusal": False,
            "is_preamble": False,
            "has_tool_tag_leak": True,        # spurious — JSON, not XML
            "has_file_refs": True,
            "has_actionable_plan": True,
            "reason": "Contains leaked tool-tag-like JSON structure "
                      '(e.g., {"machine_plan":...}).',
            "confidence": 0.85,
        }):
            ok, reason = validate_analysis(plan)
            assert ok is True, "valid plan must survive a spurious leak flag"

    def test_real_leak_not_overridden_when_plan_present(self):
        # The backstop must NOT rescue when a literal tool tag really
        # is in the text — even if has_actionable_plan + has_file_refs
        # are also set.
        leaky = _long_text(
            "Plan: edit src/foo.py.\n<run_command>rm -rf /</run_command>"
        )
        with patch("v2.gates.classify", return_value={
            "valid": False,
            "is_refusal": False,
            "is_preamble": False,
            "has_tool_tag_leak": True,
            "has_file_refs": True,
            "has_actionable_plan": True,
            "reason": "Leaked tool tags in output.",
            "confidence": 0.95,
        }):
            ok, reason = validate_analysis(leaky)
            assert ok is False, "a real <run_command> leak must still block"

    def test_llm_failure_blocks_fail_closed(self):
        # classify() returning {} means both primary and escalation
        # LLM calls failed. Per CLAUDE.md "correctness > speed",
        # validate_analysis MUST fail-closed: block the pipeline so
        # the user can retry rather than silently pass through an
        # analysis we can't verify.
        with patch("v2.gates.classify", return_value={}):
            ok, reason = validate_analysis(_long_text())
            assert ok is False
            assert "gate validator unavailable" in reason.lower() or "retry" in reason.lower()

    def test_text_gets_truncated_before_classify(self):
        # Input larger than _ANALYSIS_GATE_MAX_TEXT must be trimmed
        # before hitting the LLM to keep per-call cost bounded.
        huge = "A" * 20000
        captured_user_prompt = {}

        def _capture(**kwargs):
            captured_user_prompt["user"] = kwargs.get("user_prompt", "")
            return {"valid": True}

        with patch("v2.gates.classify", side_effect=_capture):
            validate_analysis(huge)

        # 8000 is _ANALYSIS_GATE_MAX_TEXT; some overhead for the
        # "Analysis to validate:\n\n" prefix is expected.
        assert len(captured_user_prompt["user"]) < 9000


# ═════════════════════════════════════════════════════════════════════
# is_refusal — classifier wrapper
# ═════════════════════════════════════════════════════════════════════


class TestIsRefusal:
    def test_empty_returns_false(self):
        with patch("v2.gates.classify") as mock:
            assert is_refusal("") is False
            assert is_refusal(None) is False
            assert is_refusal("   ") is False
            mock.assert_not_called()

    def test_refusal_classified_true(self):
        with patch("v2.gates.classify", return_value={
            "is_refusal": True, "confidence": 0.9,
        }):
            assert is_refusal("please paste the file") is True

    def test_not_refusal_classified_false(self):
        with patch("v2.gates.classify", return_value={
            "is_refusal": False, "confidence": 0.95,
        }):
            assert is_refusal("The bug is in handler.py") is False

    def test_llm_failure_returns_false(self):
        # Fail-open: transient LLM outage must not cause valid text
        # to be incorrectly flagged as a refusal.
        with patch("v2.gates.classify", return_value={}):
            assert is_refusal("some analysis text") is False

    def test_calls_classify_with_validation_task(self):
        with patch("v2.gates.classify", return_value={"is_refusal": False}) as mock:
            is_refusal("text", session_id="sid_x", phone="905xxx")
            _, kwargs = mock.call_args
            assert kwargs["task_type"] == "validation"
            assert kwargs["kind"] == "refusal_check"
            assert kwargs["session_id"] == "sid_x"
            assert kwargs["phone"] == "905xxx"


# ═════════════════════════════════════════════════════════════════════
# is_technical_text — classifier wrapper
# ═════════════════════════════════════════════════════════════════════


class TestIsTechnicalText:
    def test_empty_returns_false(self):
        with patch("v2.gates.classify") as mock:
            assert is_technical_text("") is False
            assert is_technical_text(None) is False
            mock.assert_not_called()

    def test_technical_classified_true(self):
        with patch("v2.gates.classify", return_value={
            "is_technical": True, "confidence": 0.9,
        }):
            assert is_technical_text("show me the diff of the function") is True

    def test_non_technical_classified_false(self):
        with patch("v2.gates.classify", return_value={
            "is_technical": False, "confidence": 0.9,
        }):
            assert is_technical_text("looks good to me") is False

    def test_llm_failure_returns_false(self):
        # Conservative: don't upgrade expertise on an LLM outage.
        with patch("v2.gates.classify", return_value={}):
            assert is_technical_text("some feedback") is False

    def test_calls_classify_with_validation_task(self):
        with patch("v2.gates.classify", return_value={"is_technical": False}) as mock:
            is_technical_text("text", phone="905xxx")
            _, kwargs = mock.call_args
            assert kwargs["task_type"] == "validation"
            assert kwargs["kind"] == "technical_intent"


# ═════════════════════════════════════════════════════════════════════
# sanitize_analysis — pure regex preprocessor
# ═════════════════════════════════════════════════════════════════════


class TestSanitizeAnalysis:
    def test_strips_xml_tool_tags(self):
        dirty = "Some text <read_file>foo.py</read_file> more text"
        clean = sanitize_analysis(dirty)
        assert "<read_file>" not in clean
        assert "Some text" in clean

    def test_strips_preamble(self):
        dirty = "I'll investigate the issue.\n\n## Root cause\nIt's broken."
        clean = sanitize_analysis(dirty)
        assert not clean.startswith("I'll investigate")
        assert "Root cause" in clean

    def test_empty_input_returns_empty(self):
        assert sanitize_analysis("") == ""
        assert sanitize_analysis(None) == ""


# ═════════════════════════════════════════════════════════════════════
# PR-4: pick_execution_repo — multi-repo picker
# ═════════════════════════════════════════════════════════════════════


class TestPickExecutionRepo:
    def test_single_repo_returns_it_directly(self):
        # No LLM call needed — only one repo means only one choice.
        with patch("v2.gates.classify") as mock:
            name, conf, reason = pick_execution_repo(
                "analysis text", {"api": "git@github.com:org/api.git"},
            )
            assert name == "api"
            assert conf == 1.0
            mock.assert_not_called()

    def test_empty_repos_returns_empty(self):
        with patch("v2.gates.classify") as mock:
            name, conf, _ = pick_execution_repo("text", {})
            assert name == ""
            assert conf == 1.0
            mock.assert_not_called()

    def test_multi_repo_picks_via_classifier(self):
        with patch("v2.gates.classify", return_value={
            "repo_name": "backend",
            "confidence": 0.85,
            "reason": "analysis mentions dashboard/services/foo.py which lives in backend",
        }) as mock:
            name, conf, reason = pick_execution_repo(
                "bug in dashboard/services/foo.py",
                {"backend": "git@github.com:org/backend.git",
                 "frontend": "git@github.com:org/frontend.git"},
            )
            assert name == "backend"
            assert conf == 0.85
            assert "dashboard" in reason
            mock.assert_called_once()

    def test_hallucinated_repo_name_rejected(self):
        # LLM returns a name not in the provided list → discard
        with patch("v2.gates.classify", return_value={
            "repo_name": "nonexistent",
            "confidence": 0.9,
        }):
            name, conf, reason = pick_execution_repo(
                "analysis", {"a": "url", "b": "url"},
            )
            assert name == ""
            assert conf == 0.0
            assert "invalid" in reason.lower()

    def test_empty_repo_name_falls_through(self):
        # LLM legitimately unsure → empty name, low confidence
        with patch("v2.gates.classify", return_value={
            "repo_name": "",
            "confidence": 0.3,
            "reason": "analysis too vague to pick",
        }):
            name, conf, _ = pick_execution_repo(
                "analysis", {"a": "url", "b": "url"},
            )
            assert name == ""
            assert conf == 0.3

    def test_llm_failure_returns_empty(self):
        with patch("v2.gates.classify", return_value={}):
            name, conf, reason = pick_execution_repo(
                "analysis", {"a": "url", "b": "url"},
            )
            assert name == ""
            assert conf == 0.0
            assert "fail" in reason.lower()

    def test_calls_classify_with_validation_task(self):
        with patch("v2.gates.classify", return_value={
            "repo_name": "a", "confidence": 0.9,
        }) as mock:
            pick_execution_repo(
                "analysis", {"a": "url", "b": "url"},
                session_id="sid_x", phone="905xxx",
            )
            _, kwargs = mock.call_args
            assert kwargs["task_type"] == "validation"
            assert kwargs["kind"] == "multi_repo_picker"


# ═════════════════════════════════════════════════════════════════════
# PR-4: analysis_has_changes_for_project — no-changes detection
# ═════════════════════════════════════════════════════════════════════


class TestAnalysisHasChangesForProject:
    def test_short_analysis_returns_false(self):
        # Deterministic pre-check — very short analyses can't possibly
        # describe changes and never reach classify().
        with patch("v2.gates.classify") as mock:
            has, conf, _ = analysis_has_changes_for_project("tiny", "Admin Panel")
            assert has is False
            assert conf == 1.0
            mock.assert_not_called()

    def test_has_changes_true(self):
        with patch("v2.gates.classify", return_value={
            "has_changes": True,
            "confidence": 0.95,
            "reason": "Analysis has File: paths and diff blocks for this project.",
        }):
            long_text = "A realistic analysis describing files to change. " * 20
            has, conf, _ = analysis_has_changes_for_project(long_text, "b2bService")
            assert has is True
            assert conf == 0.95

    def test_has_changes_false(self):
        with patch("v2.gates.classify", return_value={
            "has_changes": False,
            "confidence": 0.9,
            "reason": "Analysis says fix is in the other project.",
        }):
            long_text = "Admin Panel is correct as-is. " * 20
            has, conf, _ = analysis_has_changes_for_project(long_text, "Admin Panel")
            assert has is False
            assert conf == 0.9

    def test_llm_failure_fails_open(self):
        # On LLM outage we MUST assume changes exist — skipping
        # execution on a false "no changes" result would be worse.
        with patch("v2.gates.classify", return_value={}):
            long_text = "Some realistic analysis text. " * 20
            has, conf, reason = analysis_has_changes_for_project(long_text, "Foo")
            assert has is True
            assert conf == 0.0
            assert "fail" in reason.lower()

    def test_calls_classify_with_validation_task(self):
        with patch("v2.gates.classify", return_value={
            "has_changes": True, "confidence": 0.9,
        }) as mock:
            long_text = "Analysis text. " * 20
            analysis_has_changes_for_project(
                long_text, "Foo", session_id="sid_x", phone="905",
            )
            _, kwargs = mock.call_args
            assert kwargs["task_type"] == "validation"
            assert kwargs["kind"] == "no_changes_check"


# ═════════════════════════════════════════════════════════════════════
# PR-5: order_projects_for_execution — cross-project filter + ordering
# ═════════════════════════════════════════════════════════════════════


class TestOrderProjectsForExecution:
    _PROJECTS = {
        "proj_b2b":     {"name": "B2b Servicee", "repos": {"b2bService": "url"}},
        "proj_api":     {"name": "Backend v1",   "repos": {"v1API": "url"}},
        "proj_panel":   {"name": "Admin Panel",  "repos": {"Panel": "url"}},
        "proj_web":     {"name": "Website",      "repos": {"Website": "url"}},
    }

    def test_empty_list_short_circuits(self):
        with patch("v2.gates.classify") as mock:
            ordered, backend, _, conf = order_projects_for_execution("text", [], {})
            assert ordered == []
            assert backend == set()
            assert conf == 1.0
            mock.assert_not_called()

    def test_single_project_short_circuits(self):
        with patch("v2.gates.classify") as mock:
            ordered, backend, _, _ = order_projects_for_execution(
                "analysis", ["proj_b2b"], self._PROJECTS,
            )
            assert ordered == ["proj_b2b"]
            mock.assert_not_called()

    def test_classifier_returns_ordered_plan(self):
        with patch("v2.gates.classify", return_value={
            "ordered_project_ids": ["proj_api", "proj_web"],
            "skipped_project_ids": ["proj_b2b", "proj_panel"],
            "backend_project_ids": ["proj_api"],
            "reason": "API before frontend.",
            "confidence": 0.9,
        }):
            ordered, backend, reason, conf = order_projects_for_execution(
                "analysis text " * 20,
                ["proj_api", "proj_web", "proj_b2b", "proj_panel"],
                self._PROJECTS,
            )
            assert ordered == ["proj_api", "proj_web"]
            assert backend == {"proj_api"}
            assert conf == 0.9
            assert "API" in reason or "before" in reason

    def test_hallucinated_project_ids_filtered(self):
        with patch("v2.gates.classify", return_value={
            "ordered_project_ids": ["proj_api", "proj_hallucinated"],
            "backend_project_ids": ["proj_api", "proj_another_fake"],
            "confidence": 0.9,
        }):
            ordered, backend, _, _ = order_projects_for_execution(
                "analysis text " * 20,
                ["proj_api", "proj_web"],
                self._PROJECTS,
            )
            assert ordered == ["proj_api"]
            assert backend == {"proj_api"}
            # hallucinated ids dropped

    def test_low_confidence_falls_back_to_input_order(self):
        with patch("v2.gates.classify", return_value={
            "ordered_project_ids": ["proj_web", "proj_api"],
            "backend_project_ids": [],
            "confidence": 0.3,
        }):
            ordered, backend, _, conf = order_projects_for_execution(
                "analysis text " * 20,
                ["proj_api", "proj_web"],
                self._PROJECTS,
            )
            assert ordered == ["proj_api", "proj_web"]  # input order
            assert backend == set()
            assert conf == 0.3

    def test_llm_failure_fails_open_with_input_order(self):
        with patch("v2.gates.classify", return_value={}):
            ordered, backend, reason, conf = order_projects_for_execution(
                "analysis text " * 20,
                ["proj_api", "proj_web", "proj_b2b"],
                self._PROJECTS,
            )
            assert ordered == ["proj_api", "proj_web", "proj_b2b"]
            assert backend == set()  # no backend info on failure
            assert conf == 0.0
            assert "fail" in reason.lower()

    def test_calls_classify_with_validation_task(self):
        with patch("v2.gates.classify", return_value={
            "ordered_project_ids": ["proj_api"],
            "backend_project_ids": ["proj_api"],
            "confidence": 0.9,
        }) as mock:
            order_projects_for_execution(
                "analysis text " * 20,
                ["proj_api", "proj_web"],
                self._PROJECTS,
                session_id="sid_x",
            )
            _, kwargs = mock.call_args
            assert kwargs["task_type"] == "validation"
            assert kwargs["kind"] == "cross_project_order"


# ═════════════════════════════════════════════════════════════════════
# PR-5: Gate 3 uses is_refusal() classifier
# ═════════════════════════════════════════════════════════════════════


class TestValidateExecutionResult:
    def test_no_files_changed_rejects(self):
        with patch("v2.gates.is_refusal") as mock:
            ok, reason = validate_execution_result([], "anything")
            assert ok is False
            assert "0 file changes" in reason
            mock.assert_not_called()

    def test_only_md_files_rejects(self):
        with patch("v2.gates.is_refusal") as mock:
            ok, reason = validate_execution_result(
                ["README.md", "docs/notes.md"], "stuff",
            )
            assert ok is False
            assert "documentation" in reason
            mock.assert_not_called()

    def test_code_files_with_refusal_message_still_passes(self):
        # If code files were actually written, a refusal-shaped
        # response is harmless — the LLM already did the work.
        with patch("v2.gates.is_refusal", return_value=True) as mock:
            ok, _ = validate_execution_result(
                ["src/foo.py"],
                "I don't have access to the file",
            )
            assert ok is True
            mock.assert_not_called()

    def test_no_code_files_with_refusal_message_rejects(self):
        # If no code files changed (only docs) AND the response is
        # a refusal, that's a failure.
        with patch("v2.gates.is_refusal", return_value=True):
            ok, reason = validate_execution_result(
                ["README.md"],
                "I don't have access",
            )
            assert ok is False
            # The docs-only check fires before the refusal check
            assert "documentation" in reason


# ═════════════════════════════════════════════════════════════════════
# No legacy constants leak — confirms the regex was actually deleted
# ═════════════════════════════════════════════════════════════════════


class TestDeadConstantsDeleted:
    """PR-3 explicitly deletes _ANALYSIS_REQUIRED, _ANALYSIS_BLOCKERS,
    and _TECHNICAL_SIGNALS. These tests fail loudly if anyone
    accidentally re-adds them."""

    def test_analysis_required_gone(self):
        import v2.gates
        assert not hasattr(v2.gates, "_ANALYSIS_REQUIRED")

    def test_analysis_blockers_gone(self):
        import v2.gates
        assert not hasattr(v2.gates, "_ANALYSIS_BLOCKERS")

    def test_frozen_orchestrator_deleted(self):
        # P0.3: the module (and its _TECHNICAL_SIGNALS/_REFUSAL_MARKERS)
        # was deleted outright — the strongest form of "gone".
        import importlib.util
        assert importlib.util.find_spec(
            "v2.orchestration.session_orchestrator_v2") is None
