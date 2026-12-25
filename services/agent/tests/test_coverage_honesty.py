"""Z1 — coverage_honesty unit tests (pure classify + renderers + flag)."""
import importlib

import pytest

ch = importlib.import_module("v2.orchestration.coverage_honesty")


def _one(report, idx):
    return next(i for i in report if i["idx"] == idx)


class TestClassify:
    def test_delivered_when_all_covering_todos_completed(self):
        rep = ch.classify(
            ["Coupon box on checkout"],
            [{"criterion": "Coupon box on checkout",
              "covered_by_todo_titles": ["Add coupon UI", "Wire coupon API"]}],
            [],
            {"add coupon ui": "completed", "wire coupon api": "completed"},
        )
        assert rep[0]["verdict"] == ch.DELIVERED
        assert rep[0]["detail"] == ""

    def test_dropped_when_covering_todo_failed(self):
        rep = ch.classify(
            ["Attendance report"],
            [{"criterion": "Attendance report",
              "covered_by_todo_titles": ["Build attendance view"]}],
            [],
            {"build attendance view": "failed"},
        )
        assert rep[0]["verdict"] == ch.DROPPED
        assert "failed" in rep[0]["detail"]

    def test_partial_when_some_completed(self):
        rep = ch.classify(
            ["Full payment flow"],
            [{"criterion": "Full payment flow",
              "covered_by_todo_titles": ["Backend payment", "Frontend payment"]}],
            [],
            {"backend payment": "completed", "frontend payment": "skipped"},
        )
        assert rep[0]["verdict"] == ch.PARTIAL
        assert "1 of 2" in rep[0]["detail"]

    def test_not_planned_from_gap_list(self):
        # The spec_cd3272 class: promised criterion, no todo ever planned.
        rep = ch.classify(
            ["Attendance dropped criterion"],
            [{"criterion": "Attendance dropped criterion",
              "covered_by_todo_titles": []}],
            ["Attendance dropped criterion"],
            {},
        )
        assert rep[0]["verdict"] == ch.NOT_PLANNED

    def test_not_planned_from_empty_cover_even_without_gap_entry(self):
        rep = ch.classify(
            ["Orphan criterion"],
            [{"criterion": "Orphan criterion", "covered_by_todo_titles": []}],
            [],
            {},
        )
        assert rep[0]["verdict"] == ch.NOT_PLANNED

    def test_covering_todos_win_over_stale_gap_list(self):
        # P1-b (2026-09-30 fable review): the DISQUALIFYING false positive. A
        # criterion that HAS real covering todos which all COMPLETED must read
        # DELIVERED even when the STALE plan-time gap list still names it — the
        # gap list is a snapshot the plan later filled. Must never be
        # `not_planned` (that wrongly failed a delivered spec).
        rep = ch.classify(
            ["Record the subscription"],
            [{"criterion": "Record the subscription",
              "covered_by_todo_titles": ["Persist subscription row"]}],
            ["Record the subscription"],  # STALE gap entry for the same criterion
            {"persist subscription row": "completed"},
        )
        assert rep[0]["verdict"] == ch.DELIVERED
        assert rep[0]["verdict"] != ch.NOT_PLANNED

    def test_covering_todos_partial_win_over_stale_gap_list(self):
        # Same precedence, partial outcome: a criterion with covering todos is
        # classified by their OUTCOME (partial), never `not_planned`.
        rep = ch.classify(
            ["Charge the customer"],
            [{"criterion": "Charge the customer",
              "covered_by_todo_titles": ["Backend charge", "Frontend charge"]}],
            ["Charge the customer"],  # stale gap entry
            {"backend charge": "completed", "frontend charge": "skipped"},
        )
        assert rep[0]["verdict"] == ch.PARTIAL
        assert rep[0]["verdict"] != ch.NOT_PLANNED

    def test_unverified_when_no_structured_map(self):
        # Pre-Z1 spec: criteria exist but no criterion→todo map was persisted.
        rep = ch.classify(["Old spec criterion"], [], [], {"some todo": "completed"})
        assert rep[0]["verdict"] == ch.UNVERIFIED

    def test_never_claims_delivered_without_data(self):
        rep = ch.classify(["A"], [], [], {})
        assert all(i["verdict"] != ch.DELIVERED for i in rep)

    def test_skips_blank_and_non_string_criteria(self):
        rep = ch.classify(["", None, "  ", "Real one"], [], [], {})
        assert len(rep) == 1
        assert rep[0]["criterion"] == "Real one"

    def test_indices_are_one_based_and_stable(self):
        rep = ch.classify(["a", "b"], [], [], {})
        assert [i["idx"] for i in rep] == [1, 2]

    def test_criterion_truncated(self):
        rep = ch.classify(["x" * 500], [], [], {})
        assert len(rep[0]["criterion"]) <= 160


class TestRenderers:
    _rep_mixed = [
        {"idx": 1, "criterion": "Done thing", "verdict": ch.DELIVERED,
         "detail": "", "todos": ["t1"]},
        {"idx": 2, "criterion": "Missed thing", "verdict": ch.NOT_PLANNED,
         "detail": "no work item was planned for this", "todos": []},
    ]

    def test_customer_lines_mark_and_reason(self):
        out = ch.render_customer_lines(self._rep_mixed)
        assert "1. ✅ Done thing" in out
        assert "2. ⚠️ Missed thing — no work item was planned for this" in out
        # Escape hatch only when something is not delivered
        assert "reply and it gets picked up" in out

    def test_customer_lines_all_delivered_has_no_escape_hatch(self):
        out = ch.render_customer_lines([self._rep_mixed[0]])
        assert "⚠️" not in out
        assert "pick it up" not in out

    def test_customer_lines_empty_report(self):
        assert ch.render_customer_lines([]) == ""

    def test_pr_section_checkboxes(self):
        out = ch.render_pr_section(self._rep_mixed)
        assert "- [x] Done thing" in out
        assert "- [ ] Missed thing — _no work item was planned for this_" in out
        assert out.startswith("## Acceptance criteria")

    def test_pr_section_empty(self):
        assert ch.render_pr_section([]) == ""

    def test_no_internal_jargon_in_customer_lines(self):
        # Customer copy must not leak internal vocabulary.
        out = ch.render_customer_lines(self._rep_mixed).lower()
        for word in ("todo", "milestone", "spec", "coverage", "verdict"):
            assert word not in out


class TestFlagAndSafety:
    def test_enabled_defaults_off_on_flag_error(self, monkeypatch):
        import flags
        monkeypatch.setattr(flags, "is_on", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))
        assert ch.enabled("tenant-x") is False

    def test_build_report_never_raises(self, monkeypatch):
        from v2 import spec as spec_mod
        monkeypatch.setattr(spec_mod, "get_spec", lambda *_: (_ for _ in ()).throw(RuntimeError("boom")))
        assert ch.build_report("spec_deadbeef") == []

    def test_build_report_empty_spec(self, monkeypatch):
        from v2 import spec as spec_mod
        monkeypatch.setattr(spec_mod, "get_spec", lambda *_: None)
        assert ch.build_report("spec_missing") == []

    def test_build_report_classifies_from_db_shapes(self, monkeypatch):
        from v2 import spec as spec_mod
        monkeypatch.setattr(spec_mod, "get_spec", lambda *_: {
            "id": "spec_1",
            "acceptance_criteria": ["C1", "C2"],
            "analysis": {
                "acceptance_coverage": [
                    {"criterion": "C1", "covered_by_todo_titles": ["T1"]},
                    {"criterion": "C2", "covered_by_todo_titles": []},
                ],
                "acceptance_coverage_gaps": ["C2"],
            },
        })
        monkeypatch.setattr(spec_mod, "list_todos_for_spec", lambda *_: [
            {"state": "completed", "data": {"title": "T1"}},
        ])
        rep = ch.build_report("spec_1")
        assert _one(rep, 1)["verdict"] == ch.DELIVERED
        assert _one(rep, 2)["verdict"] == ch.NOT_PLANNED

    def test_persist_report_merges_analysis(self, monkeypatch):
        from v2 import spec as spec_mod
        calls = {}

        def _fake_update(spec_id, **kw):
            calls["spec_id"] = spec_id
            calls["kw"] = kw
            return {}

        monkeypatch.setattr(spec_mod, "update_spec", _fake_update)
        ch.persist_report("spec_9", [{"idx": 1}])
        assert calls["spec_id"] == "spec_9"
        blob = calls["kw"]["analysis"]["acceptance_coverage_report"]
        assert blob["items"] == [{"idx": 1}]
        assert blob["at"]
