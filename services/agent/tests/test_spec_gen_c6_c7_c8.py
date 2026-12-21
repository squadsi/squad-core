"""Regression tests for the C6/C7/C8 spec-generator findings from
the 2026-06-07 forensics audit (ops/reports/2026-06-07-48h-forensics.md).

C6 — Cross-project re-prompt failures used to collapse into ONE log
     line ("shipping original (don't block)"), making it impossible
     to tell a benign LLM stumble from a worse-than-original retry.
     The fix splits failures into 4 buckets and records the bucket
     on the result dict so ops can grep by class.

C7 — `contract.producer.todo_idx=-1: must be >= 0` was the validator's
     symptom message when the spec_generator LLM omitted the
     `todo_idx` field entirely from a contract party. The fix:
     ContractParty captures whether the source dict had the field,
     and the validator now reports the actual cause ("LLM omitted
     todo_idx") instead of the numeric symptom.

C8 — Discovery's authoritative `affected_project_ids` used to be
     enforced only AFTER the spec was generated, via the
     routing-contradiction backstop in spec_orchestrator (which
     burns an extra LLM call). The fix surfaces the list as a
     structured directive at the TOP of the FIRST prompt so the
     LLM gets the routing answer before it writes todos.
"""
from __future__ import annotations

# ─────────────────────────────────────────────────────────────────────
# C6 — retry-failure bucketing
# ─────────────────────────────────────────────────────────────────────

class TestC6RetryFailureBucketing:
    def test_same_error_class_returns_true_for_identical_messages(self):
        from v2.agents.spec_generator import _retry_failure_same_class
        msg = "contract validation failed — contract.producer.todo_idx=-1: must be >= 0"
        assert _retry_failure_same_class(msg, msg) is True

    def test_same_error_class_returns_false_for_different_indexed_token(self):
        """`todo[0]: …` and `todo[1]: …` are DIFFERENT class tokens —
        the retry hit a different todo. Bucketing should treat that as
        a different error (the LLM either fixed todo 0 and broke
        todo 1, or vice versa — operator should see it).

        If we wanted "same shape, different index" to compare equal,
        we'd strip the `[N]` segment first. We don't, because in
        practice 'todo[0]: missing acceptance' vs 'todo[1]: missing
        acceptance' is the operator-visible signal that the LLM
        shuffled what was wrong on the retry. Same TEXT after the
        token still produces equal tokens (handled below)."""
        from v2.agents.spec_generator import _retry_failure_same_class
        a = "todo[0]: missing acceptance"
        b = "todo[1]: missing acceptance"
        assert _retry_failure_same_class(a, b) is False

    def test_same_error_class_returns_true_for_same_class_different_message(self):
        """`contract validation failed — A` and `contract validation
        failed — B` ARE the same class; only the specific sub-message
        differs. Bucket comparison keys on the prefix before the
        em-dash, not the full string."""
        from v2.agents.spec_generator import _retry_failure_same_class
        a = "contract validation failed — todo_idx=-1: must be >= 0"
        b = "contract validation failed — consumers[0] is missing the `todo_idx` field"
        assert _retry_failure_same_class(a, b) is True

    def test_same_error_class_returns_false_for_different_validation_class(self):
        """`contract validation failed: …` vs `multi_project_requires_contracts: …`
        are different classes — the retry made it worse."""
        from v2.agents.spec_generator import _retry_failure_same_class
        a = "contract validation failed — todo_idx=-1: must be >= 0"
        b = "multi_project_requires_contracts: spec touches 2 distinct projects"
        assert _retry_failure_same_class(a, b) is False

    def test_same_error_class_empty_strings_equal(self):
        """Both empty (no validator complaint) compare equal — trivial."""
        from v2.agents.spec_generator import _retry_failure_same_class
        assert _retry_failure_same_class("", "") is True

    def test_same_error_class_empty_vs_nonempty_not_equal(self):
        from v2.agents.spec_generator import _retry_failure_same_class
        assert _retry_failure_same_class("", "todo[0]: oops") is False


# ─────────────────────────────────────────────────────────────────────
# C7 — ContractParty.todo_idx_missing_in_source
# ─────────────────────────────────────────────────────────────────────


class TestC7ContractPartyTodoIdxMissing:
    def test_from_dict_sets_missing_flag_when_field_absent(self):
        from v2.contracts.schema import ContractParty
        party = ContractParty.from_dict({"project_id": "p1"})
        assert party.todo_idx == -1
        assert party.todo_idx_missing_in_source is True, (
            "Source dict had no todo_idx field — flag MUST be True so "
            "the validator can emit the actionable error message."
        )

    def test_from_dict_does_not_set_missing_flag_when_field_present(self):
        from v2.contracts.schema import ContractParty
        party = ContractParty.from_dict({"project_id": "p1", "todo_idx": 0})
        assert party.todo_idx == 0
        assert party.todo_idx_missing_in_source is False

    def test_from_dict_does_not_set_missing_flag_for_explicit_negative(self):
        """If the LLM explicitly emits `todo_idx: -1`, the flag is False
        (the field WAS in source) — the validator uses the explicit-negative
        branch which is a separate (rarer) error class."""
        from v2.contracts.schema import ContractParty
        party = ContractParty.from_dict({"project_id": "p1", "todo_idx": -1})
        assert party.todo_idx == -1
        assert party.todo_idx_missing_in_source is False

    def test_validator_reports_missing_field_for_missing_source(self):
        """The validator's error message MUST name `todo_idx` as the
        missing field, not just complain about the numeric value."""
        from v2.contracts.schema import (
            Contract,
            ContractParty,
            HttpEndpoint,
            validate_contract,
        )
        contract = Contract(
            id="c1",
            endpoint=HttpEndpoint(method="POST", path="/foo"),
            producer=ContractParty(
                project_id="p1", todo_idx=-1,
                todo_idx_missing_in_source=True,
            ),
            consumers=(
                ContractParty(project_id="p2", todo_idx=0),
            ),
        )
        errors = validate_contract(contract)
        assert any("missing the `todo_idx` field" in e for e in errors), (
            f"Validator did not name `todo_idx` as the missing field. "
            f"Errors: {errors!r}"
        )
        # The legacy numeric-symptom message must NOT appear when the
        # missing-field message is the right diagnosis.
        assert not any(
            "todo_idx=-1: must be >= 0" in e for e in errors
        ), (
            f"Validator emitted the legacy numeric-symptom message "
            f"alongside the actionable one — should pick exactly one. "
            f"Errors: {errors!r}"
        )

    def test_validator_reports_numeric_range_for_explicit_negative(self):
        """When the LLM explicitly emits a negative todo_idx (rare),
        the legacy numeric-symptom message stays — that's the right
        diagnosis when the field WAS present."""
        from v2.contracts.schema import (
            Contract,
            ContractParty,
            HttpEndpoint,
            validate_contract,
        )
        contract = Contract(
            id="c1",
            endpoint=HttpEndpoint(method="POST", path="/foo"),
            producer=ContractParty(
                project_id="p1", todo_idx=-1,
                todo_idx_missing_in_source=False,
            ),
            consumers=(
                ContractParty(project_id="p2", todo_idx=0),
            ),
        )
        errors = validate_contract(contract)
        assert any("todo_idx=-1" in e for e in errors)
        assert not any("missing the `todo_idx` field" in e for e in errors), (
            f"Validator emitted the missing-field message when source "
            f"had an explicit -1 — wrong diagnosis. Errors: {errors!r}"
        )

    def test_validator_reports_missing_field_for_consumer_too(self):
        """Same fix applies to consumer parties, not just producer."""
        from v2.contracts.schema import (
            Contract,
            ContractParty,
            HttpEndpoint,
            validate_contract,
        )
        contract = Contract(
            id="c1",
            endpoint=HttpEndpoint(method="POST", path="/foo"),
            producer=ContractParty(project_id="p1", todo_idx=0),
            consumers=(
                ContractParty(
                    project_id="p2", todo_idx=-1,
                    todo_idx_missing_in_source=True,
                ),
            ),
        )
        errors = validate_contract(contract)
        assert any(
            "consumers[0] is missing the `todo_idx` field" in e
            for e in errors
        ), f"Errors: {errors!r}"


# ─────────────────────────────────────────────────────────────────────
# C8 — affected_projects hint injection
# ─────────────────────────────────────────────────────────────────────


class TestC8AffectedProjectsHint:
    def test_hint_empty_when_discovery_absent(self):
        from v2.agents.spec_generator import _build_affected_projects_hint
        assert _build_affected_projects_hint(None, []) == ""
        assert _build_affected_projects_hint({}, []) == ""

    def test_hint_empty_when_no_affected_project_ids(self):
        from v2.agents.spec_generator import _build_affected_projects_hint
        assert _build_affected_projects_hint(
            {"discovery_summary": "found stuff"}, []
        ) == ""
        assert _build_affected_projects_hint(
            {"discovery_affected_project_ids": []}, []
        ) == ""

    def test_hint_includes_each_affected_project_with_name(self):
        """When discovery names projects, the hint must render them by
        human-readable name (not just project_id) so the LLM can match
        against the per-project metadata block lower in the prompt."""
        from v2.agents.spec_generator import _build_affected_projects_hint
        hint = _build_affected_projects_hint(
            {"discovery_affected_project_ids": ["proj_backend", "proj_frontend"]},
            [
                {"id": "proj_backend", "name": "Backend V2"},
                {"id": "proj_frontend", "name": "Customer App"},
            ],
        )
        assert "Backend V2 (proj_backend)" in hint
        assert "Customer App (proj_frontend)" in hint

    def test_hint_falls_back_to_pid_when_project_name_missing(self):
        """If a project_id from discovery isn't in the enriched projects
        list (e.g. cross-workspace reference), render the pid as-is."""
        from v2.agents.spec_generator import _build_affected_projects_hint
        hint = _build_affected_projects_hint(
            {"discovery_affected_project_ids": ["proj_unknown"]},
            [],
        )
        assert "proj_unknown" in hint

    def test_hint_names_directives_both_directions(self):
        """The hint must spell out BOTH directions of the constraint —
        subset (no over-routing) and coverage (no under-routing) — so
        the LLM can't satisfy one rule by violating the other."""
        from v2.agents.spec_generator import _build_affected_projects_hint
        hint = _build_affected_projects_hint(
            {"discovery_affected_project_ids": ["proj_a", "proj_b"]},
            [
                {"id": "proj_a", "name": "A"},
                {"id": "proj_b", "name": "B"},
            ],
        )
        # Subset rule
        assert "MUST be a subset" in hint or "subset of the list above" in hint
        # Coverage rule
        assert (
            "MUST be covered" in hint or "every project above" in hint.lower()
            or "MUST be covered by at least one todo" in hint
        )

    def test_hint_warns_about_misleading_project_names(self):
        """Founder rule (project_atlas_architecture_doctrine): trust
        discovery's grounding over project NAMES because names are
        human-set and can mislead. The hint must surface that warning
        so the LLM doesn't route to a project just because its name
        sounds related."""
        from v2.agents.spec_generator import _build_affected_projects_hint
        hint = _build_affected_projects_hint(
            {"discovery_affected_project_ids": ["proj_a"]},
            [{"id": "proj_a", "name": "A"}],
        )
        # Some phrasing of "trust evidence over names"
        lower = hint.lower()
        assert (
            "trust discovery" in lower or "trust the evidence" in lower
            or "names are human-set" in lower or "trust discovery's evidence" in lower
        )
