"""2026-10-15 — Slice 1 of the net-new scaffold fix.

Last-20-specs audit: the failing todo was consistently the one that CREATES a
net-new artifact (new endpoint / model field+migration / page / template), while
modify-existing siblings completed. This pins the additive detector + the
scaffold-from-sibling directive + its wiring into BOTH executor entry points.
The module is pure (os+re) so it runs on the local py3.9 too.
"""
from __future__ import annotations

import os

_AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_detects_net_new_creation_english_and_arabic():
    from v2.agents.planning.additive_todo import is_additive_todo
    for t in (
        "add a new text property to the Course model",
        "Create a new endpoint that returns all courses",
        "إضافة خاصية نصية جديدة لعنوان الدورة إلى نموذج الدورة MAS_DEF_Course",
        "إنشاء قالب إيميل جديد بهوية ماستري",
        "add a new import page with an upload button",
        "introduce a new migration for the englishName column",
    ):
        assert is_additive_todo(t) is True, t


def test_does_not_fire_on_modify_or_fix_or_prose():
    from v2.agents.planning.additive_todo import is_additive_todo
    for t in (
        "complete the Opt-In endpoint in place by assigning the default rate",
        "fix the certificate export that prints 'user not found'",
        "update the existing course list response",
        "أصلح تصدير الشهادة الذي يطبع رسالة خطأ",
        "أكمل نقطة النهاية الموجودة دون تكرارها",
        "add a note to the README about setup",          # additive verb, NO code artifact
        "",
        # ── fable R1: the false-positive classes that re-opened duplication ──
        "add a parameter to the existing export endpoint",   # existing marker
        "add validation to the existing login form",         # existing marker
        "update the export endpoint to include the new field",  # 'update' + bare 'new'
        "address a new-line bug in the certificate template",   # 'new-line' not creation
        "fix the bug where the new field is not saved in the form",
        "تجديد صلاحية التوكن في جدول الاشتراكات",            # تجديد (renewal) ≠ جديد
        "عدّل الحقل الجديد في النموذج",                       # modify the new field
    ):
        assert is_additive_todo(t) is False, t


def test_directive_redirects_the_dup_guard_not_fights_it():
    """The directive must not tell the executor to ignore 'don't duplicate' — it
    redirects that instinct to CREATE-by-analogy (build the NEW name from a
    sibling pattern, don't duplicate a real existing one)."""
    from v2.agents.planning.additive_todo import scaffold_directive
    d = scaffold_directive().lower()
    assert "don't duplicate a real existing one" in d or "don't duplicate" in d
    assert "migration" in d and "sibling" in d


def test_wired_into_both_executor_entry_points():
    p = os.path.join(_AGENT_DIR, "v2", "orchestration", "spec_pipeline.py")
    src = open(p, encoding="utf-8").read()
    # _run_one_serial_todo_inner (the DAG/v2 execution path) + _execute_milestone
    assert src.count("additive_scaffold_block(") >= 2
    body_v2 = src.split("def _run_one_serial_todo_inner", 1)[1].split("\nasync def ", 1)[0]
    assert "additive_scaffold_block(" in body_v2, "v2 execution path must inject it"
    body_em = src.split("def _execute_milestone", 1)[1].split("\nasync def ", 1)[0]
    assert "additive_scaffold_block(" in body_em, "_execute_milestone must inject it"


def test_wired_into_planner_slice2():
    """Slice 2: the PLANNER (_plan_milestone) also appends the scaffold directive
    for additive todos, so the planner PLANS a build-from-sibling instead of
    emitting the 'do you want me to add it?' clarification (spec_e4a920d5)."""
    p = os.path.join(_AGENT_DIR, "v2", "orchestration", "spec_pipeline.py")
    src = open(p, encoding="utf-8").read()
    body = src.split("async def _plan_milestone", 1)[1].split("\nasync def ", 1)[0]
    assert "additive_scaffold_block(" in body, "planner must inject the directive"
    assert "task_text +=" in body, "directive must be appended to the planner task"
