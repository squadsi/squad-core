"""2026-06-21 staging bugs: (A) customer copy showed raw proj_<hex> IDs instead
of names; (B) Arabic idea produced an English proposal (content used phone-cache
lang, not the message language)."""
from __future__ import annotations

from v2.feature_design import _humanize_project_ids
from v2.feature_design_state import reply_language

# ── Bug A: project IDs → names ────────────────────────────────────────
_NAMES = {
    "proj_2e9e9cc76a3d": "Website",
    "proj_27940e9afbc2": "Backend v1",
    "proj_858f9245fd99": "Admin Panel",
}


def test_blocker_line_shows_names_not_ids():
    txt = "لسا ما مسحت مشروع «proj_2e9e9cc76a3d, proj_858f9245fd99» كامل."
    out = _humanize_project_ids(txt, _NAMES)
    assert "proj_" not in out
    assert "Website" in out and "Admin Panel" in out


def test_evidence_path_prefix_becomes_name():
    txt = "• Admin offer CRUD API — proj_27940e9afbc2/v1API/Controllers/MarketingController.cs"
    out = _humanize_project_ids(txt, _NAMES)
    assert out.startswith("• Admin offer CRUD API — Backend v1/v1API/")
    assert "proj_27940e9afbc2" not in out


def test_unknown_id_left_untouched():
    out = _humanize_project_ids("see proj_deadbeef99 here", _NAMES)
    assert "proj_deadbeef99" in out  # not in map → unchanged, never crashes


def test_empty_inputs_safe():
    assert _humanize_project_ids("", _NAMES) == ""
    assert _humanize_project_ids("x proj_27940e9afbc2", {}) == "x proj_27940e9afbc2"


# ── Bug B: the message language drives the reply ──────────────────────
def test_arabic_idea_detected_as_arabic():
    idea = ("بدي اعمل عرض سميه عرض كأس العالم اذا دفع الشخص رقم معين بحدده انا "
            "مثلا ٢٠٠ دولار بيحصل على عدد معين من الدورات")
    assert reply_language(idea) == "ar"  # → _ml='ar' is now passed to discovery


def test_english_idea_detected_as_english():
    assert reply_language("I want a World Cup bundle offer at a fixed price") == "en"
