"""
tests/test_v2_spec.py — unit tests for the spec-first shadow schema.

The LLM call in spec_generator.generate_spec is NOT exercised here —
that requires provider creds and real tokens. This file covers the
deterministic parts:

  - v2.spec.infer_scope_hint — emergent scope logic (the thing
    replacing the upfront bug-vs-feature classifier)
  - v2.agents.spec_generator._parse_spec_json — JSON tolerance
  - v2.agents.spec_generator._validate_spec_json — schema hardening
  - v2.agents.spec_generator._sentinel_spec — failure fallback shape
  - v2.orchestration.spec_dual_write.spec_dual_write_enabled_for —
    env + allowlist precedence matches the sonnet canary pattern
"""
from __future__ import annotations

import os

import pytest

from v2.agents.spec_generator import (
    _parse_spec_json,
    _sentinel_spec,
    _validate_spec_json,
)
from v2.orchestration.action_dispatch import (
    ACTION_IDS,
    classify_action,
    current_target_session_id,
    current_target_session_id_var,
    is_button_action,
)
from v2.orchestration.spec_dual_write import spec_dual_write_enabled_for
from v2.spec import (
    _SCOPE_HINTS,
    _SPEC_STATES,
    _TODO_STATES,
    infer_scope_hint,
)


@pytest.fixture(autouse=True)
def _flag_cleanup_2026_11_09(monkeypatch):
    pass


# ═════════════════════════════════════════════════════════════════════
# infer_scope_hint — the emergent scope classifier
# ═════════════════════════════════════════════════════════════════════


class TestInferScopeHint:
    def test_no_todos_returns_unknown(self):
        assert infer_scope_hint([]) == "unknown"
        assert infer_scope_hint(None) == "unknown"  # type: ignore[arg-type]

    def test_single_todo_single_project_is_minimal(self):
        hint = infer_scope_hint([
            {"description": "fix typo", "project_ids": ["p1"]},
        ])
        assert hint == "minimal"

    def test_single_todo_no_projects_is_minimal(self):
        # Zero projects is still <=1 — caller classes this as minimal.
        hint = infer_scope_hint([
            {"description": "fix typo", "project_ids": []},
        ])
        assert hint == "minimal"

    def test_single_todo_two_projects_is_targeted(self):
        hint = infer_scope_hint([
            {"description": "add /health", "project_ids": ["p1", "p2"]},
        ])
        assert hint == "targeted"

    def test_single_todo_three_projects_is_targeted(self):
        hint = infer_scope_hint([
            {"description": "rename config key", "project_ids": ["p1", "p2", "p3"]},
        ])
        assert hint == "targeted"

    def test_single_todo_four_projects_is_sprint(self):
        hint = infer_scope_hint([
            {"description": "unify X", "project_ids": ["p1", "p2", "p3", "p4"]},
        ])
        assert hint == "sprint"

    def test_two_todos_two_projects_total_is_targeted(self):
        hint = infer_scope_hint([
            {"description": "A", "project_ids": ["p1"]},
            {"description": "B", "project_ids": ["p2"]},
        ])
        assert hint == "targeted"

    def test_three_todos_any_shape_is_sprint(self):
        hint = infer_scope_hint([
            {"description": "A", "project_ids": ["p1"]},
            {"description": "B", "project_ids": ["p1"]},
            {"description": "C", "project_ids": ["p1"]},
        ])
        assert hint == "sprint"

    def test_unified_instructor_center_is_sprint(self):
        """Regression: the message that motivated this whole refactor.
        One logical feature, multiple todos, multiple projects — must
        be classified sprint so the new flow can decompose properly.
        """
        hint = infer_scope_hint([
            {"description": "instructor profile page", "project_ids": ["portal", "b2b"]},
            {"description": "instructor file storage model", "project_ids": ["backend"]},
            {"description": "product ↔ instructor links", "project_ids": ["admin", "portal"]},
        ])
        assert hint == "sprint"

    def test_duplicate_project_ids_counted_once(self):
        # Todo lists two todos against the same project — scope should
        # still see n_projects=1, but n_todos=2 → targeted (per the
        # `n_todos <= 2 and n_projs <= 2 → targeted` branch).
        hint = infer_scope_hint([
            {"description": "A", "project_ids": ["p1"]},
            {"description": "B", "project_ids": ["p1"]},
        ])
        assert hint == "targeted"

    def test_garbage_project_ids_filtered(self):
        # Non-strings / empty strings in project_ids must not break
        # counting. Emergent scope is only computed from valid IDs.
        hint = infer_scope_hint([
            {"description": "A", "project_ids": ["p1", "", None, 42]},  # type: ignore[list-item]
        ])
        assert hint == "minimal"


# ═════════════════════════════════════════════════════════════════════
# State enum coverage — mirrors migration CHECK constraints (spec states thru 079)
# ═════════════════════════════════════════════════════════════════════


class TestStateEnums:
    def test_spec_states_match_migration(self):
        expected = {
            "generating", "generation_failed",
            "pending_approval", "approved", "revising",
            "rejected", "executing",
            "completed", "partial_success", "failed",
            "cancelled", "expired", "no_changes_needed",
            "completed_unverified",
        }
        assert _SPEC_STATES == expected

    def test_todo_states_match_migration(self):
        expected = {
            "pending", "executing", "completed",
            "failed", "cancelled", "skipped",
        }
        assert _TODO_STATES == expected

    def test_scope_hints_match_migration(self):
        expected = {"minimal", "targeted", "sprint", "question", "chat", "unknown"}
        assert _SCOPE_HINTS == expected


# ═════════════════════════════════════════════════════════════════════
# _parse_spec_json — LLM JSON tolerance
# ═════════════════════════════════════════════════════════════════════


class TestParseSpecJson:
    def test_empty_returns_empty_dict(self):
        assert _parse_spec_json("") == {}
        assert _parse_spec_json(None) == {}  # type: ignore[arg-type]

    def test_plain_json(self):
        assert _parse_spec_json('{"intent": "fix X"}') == {"intent": "fix X"}

    def test_code_fence_json(self):
        raw = '```json\n{"intent": "fix X", "scope_hint": "minimal"}\n```'
        got = _parse_spec_json(raw)
        assert got == {"intent": "fix X", "scope_hint": "minimal"}

    def test_code_fence_no_language(self):
        assert _parse_spec_json('```\n{"intent": "X"}\n```') == {"intent": "X"}

    def test_prose_before_and_after(self):
        raw = 'Here is the spec: {"intent": "fix X"} hope that helps'
        assert _parse_spec_json(raw) == {"intent": "fix X"}

    def test_garbage_returns_empty(self):
        assert _parse_spec_json("this is not json") == {}

    def test_nested_structure_preserved(self):
        raw = (
            '{"intent": "X", "todos": [{"description": "A", '
            '"project_ids": ["p1", "p2"]}]}'
        )
        got = _parse_spec_json(raw)
        assert got["todos"][0]["project_ids"] == ["p1", "p2"]


# ═════════════════════════════════════════════════════════════════════
# _validate_spec_json — schema hardening
# ═════════════════════════════════════════════════════════════════════


class TestValidateSpecJson:
    def _valid(self) -> dict:
        return {
            "intent": "Add unified instructor center",
            "per_project_analysis": {
                "p1": {"affects": True, "why": "has profiles", "summary": "new page"},
                "p2": {"affects": False, "why": "unrelated", "summary": ""},
            },
            "todos": [
                {"description": "instructor page", "acceptance": "page renders", "project_ids": ["p1"]},
            ],
            "acceptance_criteria": ["end-to-end: user clicks instructor name"],
            "scope_hint": "targeted",
            "confidence": 0.8,
            "reasoning": "cross-project profile work",
        }

    def _known_pids(self) -> set[str]:
        return {"p1", "p2", "p3"}

    def test_valid_passes(self):
        d = self._valid()
        ok, reason = _validate_spec_json(d, self._known_pids())
        assert ok, reason

    def test_not_a_dict_fails(self):
        ok, reason = _validate_spec_json("not a dict", self._known_pids())  # type: ignore[arg-type]
        assert not ok
        assert "not a dict" in reason

    def test_missing_intent_fails(self):
        d = self._valid()
        del d["intent"]
        ok, reason = _validate_spec_json(d, self._known_pids())
        assert not ok
        assert "intent" in reason

    def test_empty_intent_fails(self):
        d = self._valid()
        d["intent"] = "  "
        ok, _reason = _validate_spec_json(d, self._known_pids())
        assert not ok

    def test_todos_must_be_list(self):
        d = self._valid()
        d["todos"] = "not a list"
        ok, reason = _validate_spec_json(d, self._known_pids())
        assert not ok
        assert "todos" in reason

    def test_unknown_project_ids_dropped_silently(self):
        # LLM hallucinates a project_id that doesn't exist. Validator
        # strips it rather than rejecting the whole spec — hard reject
        # would lose an otherwise-good spec for one typo.
        d = self._valid()
        d["todos"][0]["project_ids"] = ["p1", "hallucinated_proj"]
        ok, _ = _validate_spec_json(d, self._known_pids())
        assert ok
        assert d["todos"][0]["project_ids"] == ["p1"]

    def test_unknown_per_project_analysis_entries_dropped(self):
        d = self._valid()
        d["per_project_analysis"]["not_real"] = {"affects": True, "why": "x", "summary": "y"}
        ok, _ = _validate_spec_json(d, self._known_pids())
        assert ok
        assert "not_real" not in d["per_project_analysis"]

    def test_empty_todo_description_rejects_spec(self):
        """Per fix notes 2026-05-04 — bad todos must reject the spec,
        never get silently dropped. ONE bad todo = sentinel returned
        to the customer with the reason."""
        d = self._valid()
        d["todos"] = [
            {"description": "  ", "project_ids": ["p1"]},
            {"description": "real todo", "project_ids": ["p1"]},
        ]
        ok, reason = _validate_spec_json(d, self._known_pids())
        assert ok is False, "blank description must reject, not silently drop"
        assert "no description" in reason

    def test_scope_hint_normalized_to_unknown(self):
        d = self._valid()
        d["scope_hint"] = "bogus"
        ok, _ = _validate_spec_json(d, self._known_pids())
        assert ok
        assert d["scope_hint"] == "unknown"

    @pytest.mark.parametrize("scope", list(_SCOPE_HINTS))
    def test_all_valid_scope_hints_accepted(self, scope):
        d = self._valid()
        d["scope_hint"] = scope
        # chat/question conflict rule requires empty todos for those
        # scopes — otherwise the validator auto-upgrades to "targeted".
        if scope in ("chat", "question"):
            d["todos"] = []
        ok, _ = _validate_spec_json(d, self._known_pids())
        assert ok

    def test_chat_with_nonempty_todos_upgrades_to_targeted(self):
        d = self._valid()
        d["scope_hint"] = "chat"
        # d["todos"] already has one entry
        ok, _ = _validate_spec_json(d, self._known_pids())
        assert ok
        assert d["scope_hint"] == "targeted"

    @pytest.mark.parametrize("conf,expected", [
        (-0.5, 0.0),
        (0.0, 0.0),
        (0.5, 0.5),
        (1.0, 1.0),
        (1.5, 1.0),
        ("not a number", 0.0),
        (None, 0.0),
    ])
    def test_confidence_clamped_and_coerced(self, conf, expected):
        d = self._valid()
        d["confidence"] = conf
        ok, _ = _validate_spec_json(d, self._known_pids())
        assert ok
        assert d["confidence"] == expected

    def test_acceptance_criteria_filters_non_strings(self):
        d = self._valid()
        d["acceptance_criteria"] = ["real criterion", "", None, 42, "another"]  # type: ignore[list-item]
        ok, _ = _validate_spec_json(d, self._known_pids())
        assert ok
        assert d["acceptance_criteria"] == ["real criterion", "another"]


# ═════════════════════════════════════════════════════════════════════
# _sentinel_spec — failure fallback
# ═════════════════════════════════════════════════════════════════════


class TestSentinelSpec:
    def test_sentinel_has_required_fields(self):
        s = _sentinel_spec(
            projects=[{"id": "p1"}, {"id": "p2"}],
            intent="original user message",
            error="upstream failure",
        )
        assert s["intent"]
        assert s["scope_hint"] == "unknown"
        assert s["todos"] == []
        assert s["acceptance_criteria"] == []
        assert s["confidence"] == 0.0
        assert "upstream failure" in s["reasoning"]

    def test_sentinel_covers_every_project(self):
        s = _sentinel_spec(
            projects=[{"id": "p1"}, {"id": "p2"}, {"id": "p3"}],
            intent="x",
            error="y",
        )
        assert set(s["per_project_analysis"].keys()) == {"p1", "p2", "p3"}
        for entry in s["per_project_analysis"].values():
            assert entry["affects"] is False

    def test_sentinel_handles_empty_projects(self):
        s = _sentinel_spec(projects=[], intent="x", error="y")
        assert s["per_project_analysis"] == {}


# ═════════════════════════════════════════════════════════════════════
# spec_dual_write_enabled_for — env + allowlist precedence
# ═════════════════════════════════════════════════════════════════════


class TestSpecDualWriteGate:
    """Post-2026-04-19 rewrite: dual-write is a fleet default, not a
    per-phone allowlist. Kill switch via SPEC_DUAL_WRITE=false env.
    Phone arg is preserved in the signature but no longer consulted.
    """

    @pytest.fixture(autouse=True)
    def _clean_env(self):
        saved = os.environ.get("SPEC_DUAL_WRITE")
        os.environ.pop("SPEC_DUAL_WRITE", None)
        yield
        if saved is None:
            os.environ.pop("SPEC_DUAL_WRITE", None)
        else:
            os.environ["SPEC_DUAL_WRITE"] = saved

    def test_default_on_for_everyone(self):
        # No env var set → default ON, every phone gets dual-write.
        assert spec_dual_write_enabled_for("905348707240")
        assert spec_dual_write_enabled_for("anyone_else")
        assert spec_dual_write_enabled_for("")

    def test_kill_switch_false(self):
        os.environ["SPEC_DUAL_WRITE"] = "false"
        assert not spec_dual_write_enabled_for("905348707240")
        assert not spec_dual_write_enabled_for("anyone")

    def test_explicit_true_is_same_as_default(self):
        # "true" is redundant (default is on) but accepted.
        os.environ["SPEC_DUAL_WRITE"] = "true"
        assert spec_dual_write_enabled_for("905348707240")

    def test_unknown_flag_value_defaults_on(self):
        # Anything that isn't "false" leaves the default in place.
        os.environ["SPEC_DUAL_WRITE"] = "maybe"
        assert spec_dual_write_enabled_for("anyone")


# ═════════════════════════════════════════════════════════════════════
# Button-action dispatch — structured click events bypass parse_approval
# ═════════════════════════════════════════════════════════════════════


class TestActionDispatch:
    """Lock in the contract that prevents the eaa1f1e2 Revise-cascade
    regression: Slack button clicks must resolve to ApprovalResult
    objects directly via classify_action, not by parse_approval
    running on a synthesized emoji string."""

    def test_known_action_ids_includes_core_buttons(self):
        # Every button the Slack dispatchers emit must be recognised.
        for aid in (
            "approve_analysis", "approve_plan",
            "revise_analysis",  "revise_plan",
            "cancel_task",
            "sq_action",
            "approve_todo", "revise_todo",  # spec per-todo buttons
        ):
            assert aid in ACTION_IDS, f"missing action_id: {aid!r}"

    @pytest.mark.parametrize("aid", [
        "approve_analysis", "approve_plan",
        "revise_analysis",  "revise_plan",
        "cancel_task",
        "sq_action",
    ])
    def test_is_button_action_true_for_known(self, aid):
        assert is_button_action(aid)

    @pytest.mark.parametrize("val", [
        None, "", "   ", "random", "approved", "approve", "\u2705",
    ])
    def test_is_button_action_false_for_everything_else(self, val):
        assert not is_button_action(val)

    def test_classify_approve_analysis(self):
        r = classify_action("approve_analysis", total_projects=3)
        assert r is not None
        assert r.action == "approve_all"
        assert r.approved_indices == [1, 2, 3]

    def test_classify_approve_plan_same_as_approve_analysis(self):
        # Both buttons are the "I'm happy, proceed" semantic — they
        # differ only in which stage they appear at in the UI.
        r = classify_action("approve_plan", total_projects=2)
        assert r is not None
        assert r.action == "approve_all"
        assert r.approved_indices == [1, 2]

    def test_classify_revise_analysis_returns_revise_with_empty_feedback(self):
        # This is the critical contract: Revise buttons are a
        # two-step gesture. The click itself carries no feedback —
        # the handler responds by asking the user what to change,
        # and the user's NEXT typed message goes through
        # parse_approval (no action contextvar set) which classifies
        # that free text as revise with populated revision_text.
        r = classify_action("revise_analysis")
        assert r is not None
        assert r.action == "revise"
        assert r.revision_text == ""

    def test_classify_revise_plan_is_revise(self):
        r = classify_action("revise_plan")
        assert r is not None
        assert r.action == "revise"

    def test_classify_cancel_task_is_cancel(self):
        r = classify_action("cancel_task")
        assert r is not None
        assert r.action == "cancel"

    def test_classify_sq_action_returns_none(self):
        # sq_action is the generic "button whose value carries the
        # payload" wrapper. By the time we dispatch we have the
        # payload as `text`; the action field alone isn't enough.
        # None signals "fall through to the text path."
        assert classify_action("sq_action") is None

    @pytest.mark.parametrize("bad", ["", "   ", "nonsense", None])
    def test_classify_unknown_returns_none(self, bad):
        assert classify_action(bad or "") is None

    def test_revise_is_not_cancel(self):
        """Regression for session eaa1f1e2 (2026-04-19): the Slack
        Revise button was emitting ❌ which parse_approval mapped
        to action=cancel, silently closing child sessions and
        cascading sprint stories to dependency-failed. The whole
        point of the structured-action refactor is that Revise and
        Cancel now produce *different* ApprovalResult.action values.
        """
        revise = classify_action("revise_analysis")
        cancel = classify_action("cancel_task")
        assert revise is not None and cancel is not None
        assert revise.action == "revise"
        assert cancel.action == "cancel"
        assert revise.action != cancel.action


# ═════════════════════════════════════════════════════════════════════
# Target-session contextvar — prevents cross-session approvals
# ═════════════════════════════════════════════════════════════════════


class TestTargetSessionContextVar:
    """Lock in the contract that prevents the 2026-04-19
    cross-session approval bug: user X clicking Approve on user Y's
    task was approving X's own active task instead. With this
    contextvar set at /message, the orchestrator MUST target the
    session it names rather than doing a get_active_session(phone)
    lookup on the clicker."""

    def test_default_empty(self):
        # Each test gets a fresh contextvar since contextvars are
        # per-task; no teardown needed for the module-level default.
        assert current_target_session_id() == ""

    def test_setting_via_var(self):
        token = current_target_session_id_var.set("sess_abc123")
        try:
            assert current_target_session_id() == "sess_abc123"
        finally:
            current_target_session_id_var.reset(token)
        # After reset, default is back.
        assert current_target_session_id() == ""

    def test_whitespace_stripped(self):
        token = current_target_session_id_var.set("   sess_xyz  ")
        try:
            assert current_target_session_id() == "sess_xyz"
        finally:
            current_target_session_id_var.reset(token)

    def test_empty_string_treated_as_unset(self):
        token = current_target_session_id_var.set("")
        try:
            assert current_target_session_id() == ""
        finally:
            current_target_session_id_var.reset(token)


# ═════════════════════════════════════════════════════════════════════
# Spec-first dispatch gate + approval UI rendering
# ═════════════════════════════════════════════════════════════════════


class TestLegacyOrchestratorsGate:
    """legacy_orchestrators_enabled() drives the top-level dispatch in
    main.py. Default must be False so new messages route to the spec
    orchestrator, not V1/V2. LEGACY_ORCHESTRATORS=true is the kill
    switch that rolls back to the old behaviour."""

    @pytest.fixture(autouse=True)
    def _clean_env(self):
        saved = os.environ.get("LEGACY_ORCHESTRATORS")
        os.environ.pop("LEGACY_ORCHESTRATORS", None)
        yield
        if saved is None:
            os.environ.pop("LEGACY_ORCHESTRATORS", None)
        else:
            os.environ["LEGACY_ORCHESTRATORS"] = saved

    def test_default_false(self):
        from v2.orchestration.spec_orchestrator import legacy_orchestrators_enabled
        assert legacy_orchestrators_enabled() is False

    def test_kill_switch_true(self):
        os.environ["LEGACY_ORCHESTRATORS"] = "true"
        from v2.orchestration.spec_orchestrator import legacy_orchestrators_enabled
        assert legacy_orchestrators_enabled() is True

    def test_other_values_are_false(self):
        # Only "true" flips it. Anything else keeps the default.
        from v2.orchestration.spec_orchestrator import legacy_orchestrators_enabled
        for v in ("false", "1", "TRUE", "yes", "   "):
            os.environ["LEGACY_ORCHESTRATORS"] = v
            assert legacy_orchestrators_enabled() is (v.strip().lower() == "true"), (
                f"{v!r} should gate correctly"
            )


class TestSpecApprovalMessage:
    """format_spec_approval_message produces the text that
    slack_formatter turns into per-todo + global action buttons.
    Lock in the shape so regressions in the button placement are
    caught before they reach production."""

    def _spec(self) -> dict:
        return {
            "id": "spec_abc123",
            "user_message": "Add instructor profile pages",
            "scope_hint": "sprint",
            "analysis": {
                "intent": "Create unified instructor profiles",
                "per_project_analysis": {
                    "p1": {"affects": True, "why": "profile UI", "summary": "pages"},
                    "p2": {"affects": False, "why": "unrelated", "summary": ""},
                    "p3": {"affects": True, "why": "backend", "summary": "API"},
                },
                "confidence": 0.85,
            },
            "acceptance_criteria": ["one unified file per instructor"],
        }

    def _todos(self) -> list[dict]:
        return [
            {
                "id": "todo_1",
                "description": "Create instructor data model",
                "acceptance": "model exists + CRUD API",
                "project_ids": ["p3"],
            },
            {
                "id": "todo_2",
                "description": "Build profile page",
                "acceptance": "page renders",
                "project_ids": ["p1"],
            },
        ]

    def test_no_fake_per_todo_buttons(self):
        # Phase B.1.1 fix (2026-04-20): per-todo text buttons were
        # rendering as raw emoji-text, not clickable. Removed from the
        # UI until Phase B.3 ships real block-kit per-todo rows.
        from v2.orchestration.spec_approval_ui import format_spec_approval_message
        msg = format_spec_approval_message(self._spec(), self._todos(), "sess_x")
        assert "Approve todo 1" not in msg
        assert "Revise todo 1" not in msg
        assert "Approve todo 2" not in msg

    def test_project_names_not_ids_when_projects_provided(self):
        # 2026-04-20 complaint: raw proj_0a132aa24ec9 UUIDs were showing
        # instead of "Backend v1" etc. The renderer must resolve pids
        # against the projects dict.
        from v2.orchestration.spec_approval_ui import format_spec_approval_message
        spec = self._spec()
        todos = [{
            "id": "t1", "description": "Fix X", "acceptance": "Y",
            "project_ids": ["p1", "p3"],
        }]
        projects = {
            "p1": {"name": "Backend v1"},
            "p2": {"name": "Website"},
            "p3": {"name": "Admin Panel"},
        }
        msg = format_spec_approval_message(
            spec, todos, "sess_x", projects=projects,
        )
        assert "Backend v1" in msg
        assert "Admin Panel" in msg
        # Raw proj_ IDs must NOT appear when a projects dict is passed.
        assert "p1" not in msg.replace("Backend v1", "").replace("Admin Panel", "")
        assert "proj_" not in msg

    def test_project_id_fallback_when_no_projects_dict(self):
        # If the caller forgets to pass projects, fall back to raw id
        # so the user sees SOMETHING — but log a warning in practice.
        from v2.orchestration.spec_approval_ui import format_spec_approval_message
        spec = self._spec()
        todos = [{
            "id": "t1", "description": "Fix", "project_ids": ["p1"],
        }]
        msg = format_spec_approval_message(spec, todos, "sess_x")
        assert "p1" in msg

    def test_todos_render_in_order(self):
        from v2.orchestration.spec_approval_ui import format_spec_approval_message
        msg = format_spec_approval_message(self._spec(), self._todos(), "sess_x")
        idx1 = msg.find("Create instructor data model")
        idx2 = msg.find("Build profile page")
        assert 0 < idx1 < idx2

    def test_todo_button_value_format(self):
        # Canonical button-value shape so the dispatcher can correlate
        # clicks back to a specific (spec, todo) pair.
        from v2.orchestration.spec_approval_ui import todo_button_value
        assert todo_button_value("spec_abc", "todo_xyz") == "spec_abc:todo_xyz"


# ═════════════════════════════════════════════════════════════════════
# Phase 4 — spec quality fixes (4.2 ambiguity, 4.4 typo) + No-Deletion Law
# ═════════════════════════════════════════════════════════════════════


class TestPhase4AmbiguityRule:
    """Phase 4.2 — `_validate_spec_json` must reject specs whose todo
    descriptions name two PascalCase artifacts joined by `or`."""

    def _base_spec(self, todos: list) -> dict:
        return {
            "intent": "rebuild components",
            "projects": {"P1": {"role": "edit", "why": "x"}},
            "todos": todos,
            "acceptance_criteria": [],
            "scope_hint": "targeted",
            "confidence": 0.8,
            "reasoning": "",
        }

    def test_pascal_or_pascal_is_soft_now(self):
        """2026-06-11: the ambiguity check was DOWNGRADED from a hard
        reject to a logged flag. A surface regex (PascalCase 'or'
        PascalCase) hard-killing a spec produced false positives
        ("supports Stripe or PayPal") and the analyzer resolves the
        actual artifact from the codebase anyway. The spec is now
        ACCEPTED; the signal is logged, not rejected."""
        spec = self._base_spec([
            {"description": "Replace LessonCard or LessonRow with new design",
             "edit_project_ids": ["P1"]}
        ])
        ok, reason = _validate_spec_json(spec, {"P1"})
        assert ok is True, (
            f"ambiguity should be soft (flag, not reject) now: {reason}"
        )

    def test_allows_single_artifact(self):
        spec = self._base_spec([
            {"description": "Replace LessonCard with new design",
             "edit_project_ids": ["P1"]}
        ])
        ok, reason = _validate_spec_json(spec, {"P1"})
        assert ok, reason

    def test_allows_lowercase_or(self):
        # `update X or remove it` — right side lowercase = legitimate
        spec = self._base_spec([
            {"description": "Update LessonCard or remove it if unused",
             "edit_project_ids": ["P1"]}
        ])
        ok, reason = _validate_spec_json(spec, {"P1"})
        assert ok, reason

    def test_allows_whichever_disclaimer(self):
        spec = self._base_spec([
            {"description": "Use ButtonPrimary or ButtonAccent, whichever is available",
             "edit_project_ids": ["P1"]}
        ])
        ok, reason = _validate_spec_json(spec, {"P1"})
        assert ok, reason

    def test_allows_ts_type_unions(self):
        # `Foo or None` — type narrowing isn't artifact ambiguity
        spec = self._base_spec([
            {"description": "Return CourseDto or None when not found",
             "edit_project_ids": ["P1"]}
        ])
        ok, reason = _validate_spec_json(spec, {"P1"})
        assert ok, reason


class TestNoDeletionLaw:
    """No-Deletion Law (founder rule 2026-05-21) — SquadCode never
    deletes files or removes code. `_validate_spec_json` must reject any
    spec whose todos express deletion: the removed `cleanup` todo_type,
    or a `done_when` satisfied only by code / a file no longer existing.
    """

    def _spec(self, todos: list, scope: str = "targeted") -> dict:
        return {
            "intent": "complete the opt-in endpoint",
            "projects": {"P1": {"role": "edit", "why": "x"}},
            "todos": todos,
            "acceptance_criteria": [],
            "scope_hint": scope,
            "confidence": 0.9,
            "reasoning": "",
        }

    def test_rejects_cleanup_todo_type(self):
        spec = self._spec([
            {"description": "Build the new opt-in endpoint",
             "todo_type": "code_change", "edit_project_ids": ["P1"]},
            {"description": "Remove the legacy opt-in callers",
             "todo_type": "cleanup", "edit_project_ids": ["P1"]},
        ])
        ok, reason = _validate_spec_json(spec, {"P1"})
        assert ok is False
        assert "no_deletion" in reason.lower() or "deletion" in reason.lower()

    def test_rejects_deletion_done_when(self):
        spec = self._spec([
            {"description": "Drop the old reporting endpoint",
             "todo_type": "code_change", "edit_project_ids": ["P1"],
             "done_when": "the old reporting endpoint file is deleted from the repo"},
        ])
        ok, reason = _validate_spec_json(spec, {"P1"})
        assert ok is False
        assert "deletion" in reason.lower()

    def test_rejects_no_remaining_callers_done_when(self):
        spec = self._spec([
            {"description": "Switch callers to the new flow",
             "todo_type": "code_change", "edit_project_ids": ["P1"],
             "done_when": "no remaining callers of the old flow exist"},
        ])
        ok, reason = _validate_spec_json(spec, {"P1"})
        assert ok is False
        assert "deletion" in reason.lower()

    def test_allows_build_new_leave_old(self):
        # The correct re-framing: build the new path, leave the old code.
        spec = self._spec([
            {"description": "Point opt-in callers at the new endpoint; "
                            "the old endpoint stays in place, unused",
             "todo_type": "code_change", "edit_project_ids": ["P1"],
             "done_when": "live callers use the new endpoint; the old "
                          "endpoint still exists in the repo, unused"},
        ])
        ok, reason = _validate_spec_json(spec, {"P1"})
        assert ok, reason


class TestEditProjectCoverage:
    """Every project marked role=edit (advertised as "affected") must
    be targeted by at least one todo. The funnel spec that listed
    Backend V1 + Main App as affected but emitted both todos on Backend
    only is the bug this guards.
    """

    def _spec(self, projects: dict, todos: list) -> dict:
        return {
            "intent": "implement the opt-in funnel work",
            "projects": projects,
            "todos": todos,
            "acceptance_criteria": [],
            "scope_hint": "targeted",
            "confidence": 0.9,
            "reasoning": "",
        }

    def test_rejects_edit_project_with_no_todo(self):
        spec = self._spec(
            {"P1": {"role": "edit", "why": "backend"},
             "P2": {"role": "edit", "why": "frontend"}},
            [{"description": "Complete the Opt-In backend endpoint",
              "todo_type": "code_change", "edit_project_ids": ["P1"]}],
        )
        ok, reason = _validate_spec_json(spec, {"P1", "P2"})
        assert ok is False
        assert "P2" in reason
        assert "without_todo" in reason.lower()

    def test_allows_when_every_edit_project_covered(self):
        # 2026-06-06: contracts now required for multi-project specs
        # (Phase 8 root-cause). Include a token contract so this test
        # exercises ONLY the project-coverage validator path —
        # multi_project_requires_contracts has its own dedicated tests.
        spec = self._spec(
            {"P1": {"role": "edit", "why": "backend"},
             "P2": {"role": "edit", "why": "frontend"}},
            [{"description": "Complete the Opt-In backend endpoint",
              "todo_type": "code_change", "edit_project_ids": ["P1"]},
             {"description": "Complete the Opt-In frontend page",
              "todo_type": "code_change", "edit_project_ids": ["P2"]}],
        )
        spec["contracts"] = [{
            "id": "opt_in_submit",
            "transport": "http",
            "endpoint": {"method": "POST", "path": "/v1/opt-in"},
            "producer": {"project_id": "P1", "todo_idx": 0},
            "consumers": [{"project_id": "P2", "todo_idx": 1}],
        }]
        ok, reason = _validate_spec_json(spec, {"P1", "P2"})
        assert ok, reason

    def test_reference_project_needs_no_todo(self):
        # role=reference is not "affected" — it needs no todo.
        spec = self._spec(
            {"P1": {"role": "edit", "why": "backend"},
             "P2": {"role": "reference", "why": "score logic source"}},
            [{"description": "Complete the Opt-In backend endpoint",
              "todo_type": "code_change", "edit_project_ids": ["P1"]}],
        )
        ok, reason = _validate_spec_json(spec, {"P1", "P2"})
        assert ok, reason


class TestNonactionableSpecGate:
    """Spec generation runs ONLY on a confirmed spec (brain decides
    spec-vs-chat upstream). `_spec_is_nonactionable` is the
    deterministic floor; it does NO message-content / keyword
    detection, only output shape.

    2026-05-27 contract narrowing (pinned by these tests):
        The gate now checks ONLY `len(todos) == 0`. The earlier
        version also rejected `scope_hint in {question,chat,unknown}`
        and `request_type in {question,chat,unknown}`. That was too
        aggressive — Sonnet honestly picks `scope_hint='unknown'` on
        valid 6-todo specs whenever discovery couldn't ground the
        sizing; the force-work retry then produced a smaller spec
        with less context. Downstream backstops (duplicate-work,
        routing, customer_summary) catch the real quality issues.
    """

    def test_zero_todos_is_nonactionable(self):
        from v2.agents.spec_generator import _spec_is_nonactionable
        assert _spec_is_nonactionable(
            {"scope_hint": "targeted", "todos": []}) is True

    def test_scope_unknown_with_todos_is_actionable(self):
        """Post-2026-05-27 contract: `scope_hint='unknown'` is no
        longer a rejection — Sonnet picks it honestly when discovery
        can't ground the size, and the spec is still valid if todos
        exist."""
        from v2.agents.spec_generator import _spec_is_nonactionable
        assert _spec_is_nonactionable(
            {"scope_hint": "unknown", "todos": [{"x": 1}]}) is False

    def test_request_type_question_with_todos_is_actionable(self):
        """Post-2026-05-27 contract: `request_type` is no longer
        gated here. The brain already classified spec-vs-chat
        upstream; relitigating that here on weak shape signals
        produced false-negative force-work retries."""
        from v2.agents.spec_generator import _spec_is_nonactionable
        assert _spec_is_nonactionable(
            {"request_type": "question", "scope_hint": "targeted",
             "todos": [{"x": 1}]}) is False

    def test_healthy_work_spec_is_actionable(self):
        from v2.agents.spec_generator import _spec_is_nonactionable
        assert _spec_is_nonactionable(
            {"request_type": "work", "scope_hint": "targeted",
             "todos": [{"x": 1}]}) is False


class TestPhase4TypoRegression:
    """Phase 4.4 — sanity check that no obvious Arabic typo (a known
    one-off from spec gen on customer's task) leaks past validation."""

    # Known Arabic typo from earlier customer-facing spec output.
    # `التوضو` is gibberish — was a one-off but we want a guard so
    # it doesn't slip into a fixture or memory by mistake.
    _KNOWN_TYPOS = ("التوضو",)

    def test_validator_does_not_introduce_typos(self):
        # Round-trip a clean spec through the validator. Confirm no
        # typo strings appear in any field after backfill.
        spec = {
            "intent": "إعادة بناء مكونات الدروس والدورات",
            "projects": {"P1": {"role": "edit", "why": "edit project"}},
            "todos": [
                {"description": "Build new LessonCard from scratch",
                 "edit_project_ids": ["P1"]},
                {"description": "Find all callers of old LessonCard. Migrate or delete them. Confirm no remaining imports.",
                 "edit_project_ids": ["P1"]},
            ],
            "acceptance_criteria": ["كل المكونات يجب إعادة تصميمها"],
            "scope_hint": "sprint",
            "confidence": 0.9,
            "reasoning": "",
        }
        ok, reason = _validate_spec_json(spec, {"P1"})
        assert ok, reason
        flat = (
            (spec.get("intent") or "")
            + " " + " ".join(spec.get("acceptance_criteria") or [])
            + " " + " ".join((t.get("description") or "")
                             for t in spec.get("todos") or [])
        )
        for typo in self._KNOWN_TYPOS:
            assert typo not in flat, (
                f"Known typo {typo!r} appeared after validation"
            )


class TestStripUnsolicitedTestTodos:
    """Founder rule 2026-05-18: no auto-emitted verification/test_update
    todos unless the customer explicitly used a test verb (English /
    Arabic / Turkish). Catches the Apple Pay regression where Sonnet
    auto-spawned "اختبار شامل لتدفق Apple Pay" on a request that never
    mentioned testing."""

    def test_strips_when_user_did_not_ask(self):
        from v2.agents.spec_generator import _strip_unsolicited_test_todos
        parsed = {
            "todos": [
                {"todo_type": "code_change", "title": "Fix Apple Pay button"},
                {"todo_type": "verification", "title": "Test Apple Pay flow"},
                {"todo_type": "test_update", "title": "Add unit tests"},
            ]
        }
        stripped = _strip_unsolicited_test_todos(parsed, "Fix the Apple Pay button")
        assert stripped == 2
        assert len(parsed["todos"]) == 1
        assert parsed["todos"][0]["todo_type"] == "code_change"

    def test_keeps_when_user_asked_english(self):
        from v2.agents.spec_generator import _strip_unsolicited_test_todos
        parsed = {
            "todos": [
                {"todo_type": "code_change", "title": "Fix Apple Pay button"},
                {"todo_type": "verification", "title": "Test Apple Pay flow"},
            ]
        }
        stripped = _strip_unsolicited_test_todos(
            parsed, "Fix Apple Pay button and add tests"
        )
        assert stripped == 0
        assert len(parsed["todos"]) == 2

    def test_keeps_when_user_asked_arabic(self):
        from v2.agents.spec_generator import _strip_unsolicited_test_todos
        parsed = {
            "todos": [
                {"todo_type": "code_change", "title": "إصلاح زر آبل باي"},
                {"todo_type": "verification", "title": "اختبار شامل"},
            ]
        }
        # "اختبار" = test/testing in Arabic — explicit verb.
        stripped = _strip_unsolicited_test_todos(
            parsed, "أصلح زر آبل باي مع اختبار شامل"
        )
        assert stripped == 0
        assert len(parsed["todos"]) == 2

    def test_payment_work_alone_does_not_auto_add(self):
        """Payment/auth/billing work without a test verb → strip any
        auto-emitted test todos. The previous prompt rule had a
        risk-tier exception that founder rejected."""
        from v2.agents.spec_generator import _strip_unsolicited_test_todos
        parsed = {
            "todos": [
                {"todo_type": "code_change",
                 "title": "Add Apple Pay to checkout"},
                {"todo_type": "verification",
                 "title": "Verify payment goes through"},
            ]
        }
        # "Verify" is not a test verb — the verification belongs in
        # done_when, not as a standalone todo.
        stripped = _strip_unsolicited_test_todos(
            parsed, "Add Apple Pay to checkout — make sure payments verify in sandbox"
        )
        assert stripped == 1
        assert parsed["todos"][0]["todo_type"] == "code_change"

    def test_no_op_when_no_test_todos(self):
        from v2.agents.spec_generator import _strip_unsolicited_test_todos
        parsed = {
            "todos": [
                {"todo_type": "code_change", "title": "Refactor X"},
                {"todo_type": "code_change", "title": "Update Y callers"},
            ]
        }
        stripped = _strip_unsolicited_test_todos(parsed, "Refactor X and clean up Y")
        assert stripped == 0
        assert len(parsed["todos"]) == 2


class TestPhase3DAGMetadata:
    """Phase 3 of Build Strategy: spec_generator emits depends_on_todos +
    touches_files_glob + extends risk to include 'critical'. Pure metadata
    — no execution change. Phase 4's DAG-aware driver consumes them."""

    def _base_spec(self, todos):
        """Minimal valid spec wrapper."""
        return {
            "intent": "test spec",
            "projects": {"P1": {"role": "edit", "why": "edit"}},
            "todos": todos,
            "acceptance_criteria": [],
            "scope_hint": "targeted",
            "confidence": 0.9,
            "reasoning": "test",
        }

    # ── risk=critical accepted ────────────────────────────────────

    def test_validator_accepts_risk_critical(self):
        """Phase 3 extended _VALID_RISKS to include 'critical' for auth /
        payment / migration / tenant-isolation work."""
        spec = self._base_spec([
            {
                "title": "Rotate database master password",
                "todo_type": "config_change",
                "primary_artifact": "db-creds",
                "description": "Rotate the prod database master password.",
                "edit_project_ids": ["P1"],
                "done_when": "New password set, old revoked.",
                "risk": "critical",
            }
        ])
        ok, reason = _validate_spec_json(spec, {"P1"})
        assert ok, reason
        # Persisted into data.risk
        assert spec["todos"][0]["data"]["risk"] == "critical"

    def test_validator_defaults_invalid_risk_to_medium(self):
        spec = self._base_spec([
            {
                "title": "Add login button",
                "todo_type": "code_change",
                "primary_artifact": "LoginButton",
                "description": "Add a login button on the homepage.",
                "edit_project_ids": ["P1"],
                "done_when": "Button visible + clickable on /home.",
                "risk": "nonsense-value",
            }
        ])
        ok, _ = _validate_spec_json(spec, {"P1"})
        assert ok
        assert spec["todos"][0]["data"]["risk"] == "medium"

    # ── depends_on_todos roundtrip ────────────────────────────────

    def test_depends_on_todos_persisted_in_data(self):
        spec = self._base_spec([
            {
                "title": "Add DTO",
                "todo_type": "code_change",
                "primary_artifact": "AuthDTO",
                "description": "Add the AuthDTO type.",
                "edit_project_ids": ["P1"],
                "done_when": "AuthDTO compiles.",
                "depends_on_todos": [],
                "touches_files_glob": ["src/dto/auth.dto.ts"],
            },
            {
                "title": "Wire endpoint",
                "todo_type": "code_change",
                "primary_artifact": "/api/auth",
                "description": "Add the POST /api/auth endpoint.",
                "edit_project_ids": ["P1"],
                "done_when": "Endpoint returns 200 on valid input.",
                "depends_on_todos": ["Add DTO"],
                "touches_files_glob": ["src/api/auth.controller.ts"],
            },
        ])
        ok, _ = _validate_spec_json(spec, {"P1"})
        assert ok
        # First todo: empty deps OK
        assert spec["todos"][0]["data"]["depends_on_todos"] == []
        # Second todo: depends on first, persisted
        assert spec["todos"][1]["data"]["depends_on_todos"] == ["Add DTO"]
        # touches_files_glob round-trips
        assert spec["todos"][0]["data"]["touches_files_glob"] == ["src/dto/auth.dto.ts"]
        assert spec["todos"][1]["data"]["touches_files_glob"] == ["src/api/auth.controller.ts"]

    def test_depends_on_dangling_refs_dropped_silently(self):
        """When the LLM hallucinates a dependency on a non-existent
        todo title, validator drops it (logs) rather than rejecting
        the whole spec. Phase 4's DAG builder never sees dangling
        edges."""
        spec = self._base_spec([
            {
                "title": "Real todo",
                "todo_type": "code_change",
                "primary_artifact": "X",
                "description": "Do X.",
                "edit_project_ids": ["P1"],
                "done_when": "X done.",
                "depends_on_todos": ["Hallucinated title", "Real todo", "Real todo"],
                # Note: also self-reference + duplicate of self → both should be filtered
            }
        ])
        ok, _ = _validate_spec_json(spec, {"P1"})
        assert ok
        # Hallucinated ref dropped; self-reference dropped
        assert spec["todos"][0]["data"]["depends_on_todos"] == []

    def test_depends_on_self_reference_dropped(self):
        spec = self._base_spec([
            {
                "title": "Solo todo",
                "todo_type": "code_change",
                "primary_artifact": "X",
                "description": "Solo work.",
                "edit_project_ids": ["P1"],
                "done_when": "Done.",
                "depends_on_todos": ["Solo todo"],
            }
        ])
        ok, _ = _validate_spec_json(spec, {"P1"})
        assert ok
        # Self-reference filtered out
        assert spec["todos"][0]["data"]["depends_on_todos"] == []

    # ── Field type tolerance ──────────────────────────────────────

    def test_depends_on_todos_missing_field_defaults_to_empty(self):
        """Spec_generator output predates Phase 3 → fields absent.
        Validator must back-fill to [] so consumers can read uniformly."""
        spec = self._base_spec([
            {
                "title": "Legacy todo",
                "todo_type": "code_change",
                "primary_artifact": "X",
                "description": "Pre-Phase-3 spec.",
                "edit_project_ids": ["P1"],
                "done_when": "Done.",
                # depends_on_todos + touches_files_glob omitted entirely
            }
        ])
        ok, _ = _validate_spec_json(spec, {"P1"})
        assert ok
        assert spec["todos"][0]["data"]["depends_on_todos"] == []
        assert spec["todos"][0]["data"]["touches_files_glob"] == []

    def test_depends_on_todos_wrong_type_silently_ignored(self):
        """LLM emits a string instead of a list → treat as empty."""
        spec = self._base_spec([
            {
                "title": "Todo A",
                "todo_type": "code_change",
                "primary_artifact": "X",
                "description": "Work.",
                "edit_project_ids": ["P1"],
                "done_when": "Done.",
                "depends_on_todos": "Todo B",  # wrong type
                "touches_files_glob": "src/foo.ts",  # wrong type
            }
        ])
        ok, _ = _validate_spec_json(spec, {"P1"})
        assert ok
        assert spec["todos"][0]["data"]["depends_on_todos"] == []
        assert spec["todos"][0]["data"]["touches_files_glob"] == []

    def test_touches_files_glob_non_string_entries_filtered(self):
        spec = self._base_spec([
            {
                "title": "Todo",
                "todo_type": "code_change",
                "primary_artifact": "X",
                "description": "Work.",
                "edit_project_ids": ["P1"],
                "done_when": "Done.",
                "touches_files_glob": [
                    "src/foo.ts",
                    None,             # filtered
                    123,              # filtered
                    "",               # filtered (empty)
                    "src/bar/**/*",
                    {"glob": "x"},    # filtered
                ],
            }
        ])
        ok, _ = _validate_spec_json(spec, {"P1"})
        assert ok
        # Only the two legit string entries survive
        assert spec["todos"][0]["data"]["touches_files_glob"] == ["src/foo.ts", "src/bar/**/*"]
