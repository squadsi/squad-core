"""Supersession ruleset coherence (2026-06-28).

The spec-gen brief had conflicting rules for "exists but wrong"
(complete-in-place vs repair-or-replace vs build-new-leave-old-UNUSED)
and a No-Deletion law whose "leave old unused" prescription (a) created
dual live paths and (b) was itself REJECTED by the deletion detector when
phrased with "no remaining callers". This pins the coherent replacement:
one Supersession Law (build new + switch callers + mark dead + retire to
404, file stays), every "unused" restatement swept, and the deletion
detector carved out so the Law's own done_when phrasing is not rejected.
"""
from __future__ import annotations

import inspect


def test_brief_states_supersession_not_leave_unused():
    from v2.agents import spec_generator
    src = inspect.getsource(spec_generator)
    # the coherent rules are present
    assert "Converge in place" in src
    assert "Supersession" in src
    assert "superseded by" in src
    assert "returns 404" in src
    # every contradictory "leave old unused" prescription is swept
    assert "left in place, unused" not in src
    assert "leaves the old code in place, unused" not in src
    assert "old code still exists, unused" not in src
    assert "is unreferenced but still present" not in src


def test_supersession_done_when_is_not_flagged_as_deletion():
    """The Law's OWN prescribed retire phrasing must PASS the deletion
    detector (else the validator rejects its own output and loops)."""
    from v2.agents.spec_generator import _todo_demands_deletion
    prescribed = {"data": {"done_when": (
        "live callers use the new path; the old code is deprecated, "
        "retired (404), and unreferenced — still present on disk"
    )}}
    assert _todo_demands_deletion(prescribed) is False
    obsolete_phrasing = {"data": {"done_when": (
        "old endpoint marked [Obsolete], no remaining callers"
    )}}
    assert _todo_demands_deletion(obsolete_phrasing) is False


def test_real_deletion_is_still_flagged():
    """The carve-out must not blind the detector to genuine deletion."""
    from v2.agents.spec_generator import _todo_demands_deletion
    assert _todo_demands_deletion(
        {"data": {"done_when": "the legacy file is deleted from the repo"}}
    ) is True
    assert _todo_demands_deletion(
        {"data": {"done_when": "the old controller no longer exists"}}
    ) is True


def test_carveout_is_not_over_broad():
    """A genuine deletion must STILL be flagged even when a marker word
    appears incidentally elsewhere in the string (the carve-out must key on
    the matched phrase, not marker-presence-anywhere — a real regression
    this pins)."""
    from v2.agents.spec_generator import _todo_demands_deletion
    # file/repo deletion is HARD — no marker excuses it
    assert _todo_demands_deletion({"data": {"done_when": (
        "the legacy file is deleted from the repo; the old code is unreferenced"
    )}}) is True
    # "no longer exists" + a weak "still present" elsewhere — still a deletion
    assert _todo_demands_deletion({"data": {"done_when": (
        "the old controller no longer exists, code still present elsewhere"
    )}}) is True
    # "removed" with only a WEAK marker (unreferenced) is NOT excused
    assert _todo_demands_deletion({"data": {"done_when": (
        "the old service is removed and its callers are unreferenced"
    )}}) is True
    # "is removed" phrasing is HARD even next to a STRONG marker — the Law
    # mandates "retired (404)", never "removed", so no marker legitimizes it
    assert _todo_demands_deletion({"data": {"done_when": (
        "the old service is removed (deprecated path)"
    )}}) is True
    assert _todo_demands_deletion({"data": {"done_when": (
        "the controller is removed; it was deprecated last week"
    )}}) is True
    # in-place body-blanking has no file-restore backstop — must be caught here
    assert _todo_demands_deletion({"data": {"done_when": (
        "the method body is emptied out; only a stub remains"
    )}}) is True
    assert _todo_demands_deletion({"data": {"done_when": "blank out the file"}}) is True
    # generic noun "code" + synonyms ("purged", "no longer present")
    assert _todo_demands_deletion({"data": {"done_when": (
        "the old code is removed; nothing references it anymore"
    )}}) is True
    assert _todo_demands_deletion({"data": {"done_when": (
        "the deprecated module is purged from the codebase"
    )}}) is True
    assert _todo_demands_deletion({"data": {"done_when": (
        "the legacy route is no longer present in the codebase"
    )}}) is True


def test_deletion_caught_across_verbs_tenses_and_imperative():
    """Real deletions must flag across the whole verb family (delete/remove/
    purge/wipe/drop/discard/scrap/strip/erase/expunge/take out/get rid of),
    every tense (is/was/has been/gets), and bare imperatives (incl. an
    adjective between 'the' and the noun)."""
    from v2.agents.spec_generator import _todo_demands_deletion
    deletions = (
        "the old service has been removed", "the controller was wiped",
        "the module gets eliminated", "the legacy controller has been removed",
        "delete the old controller file", "remove the legacy service file",
        "purge the file", "wipe the controller", "the old endpoint is dropped",
        "drop the deprecated route", "the legacy module is discarded",
        "the old controller gets scrapped",
        "all the legacy code is stripped out of the module",
        "the old implementation is erased from the codebase",
        "the deprecated module is expunged from the codebase",
        "the deprecated endpoint is taken out of the codebase",
        "get rid of the old module", "the method body is emptied out",
        "blank out the file",
    )
    for dw in deletions:
        assert _todo_demands_deletion({"data": {"done_when": dw}}) is True, dw
    # NON-deletion verbs / unrelated nouns must NOT flag (no false-positive)
    for dw in (
        "the page gets rendered correctly", "strip whitespace from the input",
        "the dropdown opens on click", "drop-shadow renders correctly",
    ):
        assert _todo_demands_deletion({"data": {"done_when": dw}}) is False, dw


def test_deletion_caught_on_product_and_body_gut_nouns():
    """Product-surface code artifacts (page/view/screen/migration/...) and
    in-place body-gutting (no whole-file backstop) must flag."""
    from v2.agents.spec_generator import _todo_demands_deletion
    for dw in (
        "the old page is removed", "remove the legacy view",
        "the old migration is removed", "delete the old page",
        "the old model is removed", "the legacy resolver is removed",
        "the old reducer is dropped",
        "the function body is removed", "the file is left empty",
        "the handler is reduced to a no-op",
    ):
        assert _todo_demands_deletion({"data": {"done_when": dw}}) is True, dw
    # element-level / unrelated removals stay legit (no over-block)
    for dw in (
        "the request body is removed from the payload",
        "the email body is cleared", "remove the red border",
        "the view count updates", "clear the search field",
        "remove the loading spinner",
        # DB DROP COLUMN/TABLE is a legit migration op, not a code deletion
        "drop the column index", "drop the deprecated column from the leads table",
        "the unused table is dropped", "drop the table",
        # runtime DATA ops (delete/purge/wipe a row/record/cache) are app
        # logic, not code/file deletion — must stay legit (noun-gated)
        "the duplicate row is deleted from the results table",
        "the row is deleted", "the cache is purged",
        "stale records are wiped nightly", "the temp entry is eliminated",
    ):
        assert _todo_demands_deletion({"data": {"done_when": dw}}) is False, dw


def test_deletion_caught_on_pascalcase_artifacts():
    """Single-token PascalCase artifacts (C#/Angular) — the noun is in the
    token — must flag, without over-blocking non-deletion verbs."""
    from v2.agents.spec_generator import _todo_demands_deletion
    for dw in (
        "the LoginComponent is deleted", "the UserController is deleted",
        "delete the LoginComponent", "the PaymentService is removed",
        "the old AuthService has been removed",
        "delete the deprecated ReportController",
    ):
        assert _todo_demands_deletion({"data": {"done_when": dw}}) is True, dw
    for dw in (
        "the LoginComponent renders correctly", "the UserService returns 200",
        "the OrderModal opens on click",
        "the PaymentService is deprecated and retired, no remaining callers",
    ):
        assert _todo_demands_deletion({"data": {"done_when": dw}}) is False, dw


def test_legit_bugfix_done_when_not_false_flagged():
    """Noun-gating must keep legitimate bug-fix done_whens from flagging."""
    from v2.agents.spec_generator import _todo_demands_deletion
    assert _todo_demands_deletion(
        {"data": {"done_when": "the 404 error no longer occurs and the page loads"}}
    ) is False
    assert _todo_demands_deletion(
        {"data": {"done_when": "the new flow works end to end"}}
    ) is False


def test_legit_retire_phrasing_still_passes():
    """The Law's OWN prescribed done_when must NOT be flagged (no
    re-introduction of the self-reject loop)."""
    from v2.agents.spec_generator import _todo_demands_deletion
    assert _todo_demands_deletion({"data": {"done_when": (
        "live callers use the new path; the old code is deprecated, "
        "retired (returns 404 / unexported), and unreferenced — still "
        "present on disk; no remaining callers"
    )}}) is False


def test_broken_default_is_fix_in_place():
    from v2.agents import spec_generator
    src = inspect.getsource(spec_generator)
    assert "FIX-in-place" in src
    # supersede is the override, gated on interface/contract change
    assert "interface/contract itself must change" in src or \
           "interface-change row" in src
