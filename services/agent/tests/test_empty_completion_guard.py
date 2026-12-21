"""test_empty_completion_guard.py — false-"completed" (shipped nothing) lens."""
from __future__ import annotations

from v2.empty_completion_guard import scan, summary_block


def test_flags_unjustified_empty_success():
    # ok milestone, no output, no no-change claim → indefensible "done"
    r = [{"ok": True, "project_name": "portal", "files_changed": [], "diff_per_file": {}}]
    f = scan(r)
    assert len(f) == 1 and f[0]["class"] == "unjustified_empty"


def test_flags_suspect_no_change_when_sibling_shipped_code():
    # the Odoo case: frontend "no changes" while backend shipped a real diff
    r = [
        {"ok": True, "project_name": "b2bService", "files_changed": ["a.py", "b.py"]},
        {"ok": True, "project_name": "portal", "no_diff": True, "files_changed": []},
    ]
    f = scan(r)
    assert f == [{"project": "portal", "class": "suspect_no_change",
                  "no_diff_reason": ""}]


def test_clean_when_everything_shipped():
    r = [{"ok": True, "project_name": "x", "files_changed": ["a.py"]}]
    assert scan(r) == []


def test_lone_justified_no_change_is_not_flagged():
    # only project, claimed no-change, nothing else shipped → not suspect
    r = [{"ok": True, "project_name": "x", "no_diff": True, "files_changed": []}]
    assert scan(r) == []


def test_ignores_failed_and_never_raises():
    assert scan([{"ok": False, "project_name": "x"}]) == []
    assert scan(None) == [] and scan([{"garbage": 1}, 3]) == []


def test_summary_block_renders_and_empty():
    r = [{"ok": True, "project_name": "portal", "files_changed": []}]
    assert "shipped no code" in summary_block(scan(r))
    assert summary_block([]) == ""


# ── suspect_no_change is CROSS-PROJECT only (2026-08-19 false-positive) ──
def test_same_project_no_change_todo_not_suspect():
    """spec_4735327f: single project, one todo shipped, a SIBLING TODO in the
    SAME project is a legit per-todo no-op (its page already showed the data).
    The old global any_output flagged it → the customer was falsely told
    "shipped no code". Same-project sibling ships must NOT make it suspect."""
    r = [
        {"ok": True, "project_id": "proj_np", "project_name": "New Panel",
         "files_changed": ["user-detail.component.ts"]},
        {"ok": True, "project_id": "proj_np", "project_name": "New Panel",
         "no_diff": True, "files_changed": []},
    ]
    assert scan(r) == []


def test_cross_project_no_change_still_suspect_by_id():
    """The real Odoo class survives: this project shipped NOTHING while a
    different project shipped the other half."""
    r = [
        {"ok": True, "project_id": "proj_api", "files_changed": ["UsersController.cs"]},
        {"ok": True, "project_id": "proj_web", "no_diff": True, "files_changed": []},
    ]
    assert scan(r) == [{"project": "proj_web", "class": "suspect_no_change",
                        "no_diff_reason": ""}]


def test_multiproject_own_project_shipped_sibling_not_suspect():
    """The multi-project twin of spec_4735327f (fable P7): p1 shipped, p2 ALSO
    shipped a sibling todo, and p2 has a legit per-todo no-op. p2's own project
    shipped → NOT an uncovered half → must NOT fire, even though p1 (a different
    project) shipped too."""
    r = [
        {"ok": True, "project_id": "p1", "files_changed": ["a.py"]},
        {"ok": True, "project_id": "p2", "files_changed": ["b.py"]},
        {"ok": True, "project_id": "p2", "no_diff": True, "files_changed": []},
    ]
    assert scan(r) == []


def test_unknown_project_ship_does_not_fabricate_cross_project():
    """Production 'unknown' is "" or "?" (finalize's project_id default / DB-union
    fallback), NOT a missing key. An unattributable ship must not fabricate a
    cross-project suspicion against a known-project no-change milestone."""
    for ship in (
        {"ok": True, "project_id": "", "files_changed": ["x.py"]},
        {"ok": True, "project_id": "?", "files_changed": ["x.py"]},
    ):
        r = [ship, {"ok": True, "project_id": "proj_web",
                    "no_diff": True, "files_changed": []}]
        assert scan(r) == [], ship


# ── pipeline-verified no-op ⇒ reclassified, never accused (2026-08-20) ──
def test_verified_cross_project_no_op_reclassified_not_accused():
    """spec_4092b8c: the old admin panel CORRECTLY returned NO_CHANGES_NEEDED
    (feature already existed) while v1API + newpanel shipped — the guard fired
    and a paying customer was told "likely incomplete" about a correct spec.
    With the GATE-3 disk-verified stamp the finding is RECLASSIFIED (kept
    measurable) to suspect_no_change_verified and renders NOTHING."""
    r = [
        {"ok": True, "project_id": "v1api", "files_changed": ["CertsController.cs"]},
        {"ok": True, "project_id": "newpanel", "files_changed": ["certs.page.ts"]},
        {"ok": True, "project_id": "oldadmin", "project_name": "Old Admin",
         "no_diff": True, "no_diff_reason": "certificate editing already exists",
         "no_change_verified": True, "files_changed": []},
    ]
    f = scan(r)
    assert f == [{"project": "Old Admin", "class": "suspect_no_change_verified",
                  "no_diff_reason": "certificate editing already exists"}]
    assert summary_block(f) == ""


def test_unverified_cross_project_no_op_still_fires_as_today():
    """No verified flag (or a weak/non-True value) → suspect_no_change exactly
    as before; the model can't exempt itself by self-reporting a truthy blob."""
    for weak in ({}, {"no_change_verified": False},
                 {"no_change_verified": "true"}, {"no_change_verified": 1}):
        row = {"ok": True, "project_id": "oldadmin", "no_diff": True,
               "files_changed": [], **weak}
        r = [{"ok": True, "project_id": "v1api", "files_changed": ["a.cs"]}, row]
        f = scan(r)
        assert [x["class"] for x in f] == ["suspect_no_change"], weak
        assert "flagged for review" in summary_block(f)


def test_verified_flag_never_touches_unjustified_empty():
    """unjustified_empty (done, no output, NO no-change claim) is untouched —
    a verified flag can't excuse a milestone that never even claimed a no-op."""
    r = [
        {"ok": True, "project_id": "api", "files_changed": ["a.py"]},
        {"ok": True, "project_id": "web", "no_change_verified": True,
         "files_changed": []},
    ]
    f = scan(r)
    assert [x["class"] for x in f] == ["unjustified_empty"]
    assert "shipped no code" in summary_block(f)


def test_suspect_line_carries_the_milestones_own_reason():
    """Honest-copy fix: the unverified suspect line must carry the milestone's
    no_diff_reason and the softer "flagged for review" copy, not the flat
    accusation."""
    r = [
        {"ok": True, "project_id": "api", "files_changed": ["a.py"]},
        {"ok": True, "project_id": "web", "project_name": "Portal",
         "no_diff": True, "no_diff_reason": "page already shows this data",
         "files_changed": []},
    ]
    block = summary_block(scan(r))
    assert "reported no changes needed — page already shows this data —" in block
    assert "flagged for review" in block


def test_mixed_findings_render_only_the_unverified_ones():
    """A verified no-op next to a real unjustified empty: the block keeps the
    real finding and drops only the verified line."""
    r = [
        {"ok": True, "project_id": "api", "files_changed": ["a.py"]},
        {"ok": True, "project_id": "web", "no_diff": True,
         "no_change_verified": True, "files_changed": []},
        {"ok": True, "project_id": "mobile", "project_name": "Mobile",
         "files_changed": []},
    ]
    f = scan(r)
    assert sorted(x["class"] for x in f) == [
        "suspect_no_change_verified", "unjustified_empty"]
    block = summary_block(f)
    assert "Mobile" in block and "web" not in block
