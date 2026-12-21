"""Regression tests for 2026-05-23 Acme funnel spec rejection.

Five attempts of the same funnel spec failed at spec_generation with
`spec_edit_project_without_todo` because Sonnet's `todo_type:"code_change"`
Main App todos were being false-positive dropped as "research-only".
Root cause:

  1. The model emits an EXPLICIT `todo_type` field — its OWN
     research-vs-change classification.
  2. The hardening loop's `_is_research_only_by_title` heuristic
     IGNORED that classification and re-classified via regex on
     title+description.
  3. The regex tripped on a substring false-positive (`تحقق من`
     "verify" matching inside `التحقق من` "the verification of" in
     legitimate form-validation descriptions).
  4. Adding more Arabic words to the regex is a treadmill that will
     keep missing forms.

Real fix: when the model classifies a todo as `code_change` /
`migration` / `config_change`, trust that classification — short-
circuit the heuristic. The regex is now a backstop ONLY for
unclassified / unknown todo_types (legacy specs or model errors).
"""
from __future__ import annotations

# ── PRIMARY: model's todo_type wins ─────────────────────────────────


def test_code_change_todo_type_short_circuits_heuristic():
    """The fix — `todo_type='code_change'` is the model's explicit
    'this is a code change' label. Trust it. The regex below would
    have flagged this as research-only because the description
    contains `التحقق من` (matches research marker substring) AND no
    Arabic build verb in the change-verb list. With the todo_type
    short-circuit, the function returns False immediately."""
    from v2.agents.spec_generator import _is_research_only_by_title
    title = "بناء مكون Opt-In Basic في الواجهة الأمامية (Angular)"
    desc = (
        "بناء مكون Angular لصفحة Opt-In Basic يعمل كالتالي:\n"
        "- عرض نموذج بسيط يحتوي على حقل Email (إجباري)\n"
        "- التحقق من صحة البيانات على جانب العميل قبل الإرسال.\n"
        "- إرسال البيانات إلى endpoint الـ Opt-In Basic في Backend V1."
    )
    assert _is_research_only_by_title(title, desc, "code_change") is False


def test_migration_todo_type_also_short_circuits():
    """migration / config_change are also model-classified change types."""
    from v2.agents.spec_generator import _is_research_only_by_title
    title = "تحليل الكود وإضافة migration"
    desc = "تحليل البنية ثم تطبيق migration على قاعدة البيانات"
    # The regex would have fired (`تحليل الكود` is a research marker
    # + no recognized change verb). The model said `migration` so
    # short-circuit.
    assert _is_research_only_by_title(title, desc, "migration") is False


def test_config_change_todo_type_short_circuits():
    from v2.agents.spec_generator import _is_research_only_by_title
    assert _is_research_only_by_title(
        title="تحليل ثم تطبيق إعدادات",
        desc="تحليل ثم تطبيق إعدادات",
        todo_type="config_change",
    ) is False


# ── BACKSTOP: regex still fires when todo_type is missing / unknown ─


def test_backstop_fires_when_todo_type_empty_and_research_only():
    """The original Studyportal incident — model didn't emit a
    todo_type (or emitted something unclassifiable), regex must
    still catch genuine research-only language."""
    from v2.agents.spec_generator import _is_research_only_by_title
    assert _is_research_only_by_title(
        title="قبل البدء بأي تعديل، يقوم المحلل بقراءة لوحة الإدارة",
        desc="قبل البدء بأي تعديل، يقوم المحلل بقراءة لوحة الإدارة واستخراج نظام التصميم",
        todo_type="",  # missing — heuristic backstop fires
    ) is True


def test_backstop_fires_with_unknown_todo_type():
    """Operator/legacy specs may pass non-canonical todo_types.
    Heuristic must still backstop."""
    from v2.agents.spec_generator import _is_research_only_by_title
    assert _is_research_only_by_title(
        title="قبل البدء، يقوم المحلل بقراءة الكود",
        desc="قبل البدء، يقوم المحلل بقراءة الكود",
        todo_type="something_weird",  # not in _CHANGE_TODO_TYPES
    ) is True


def test_verification_todo_type_still_uses_heuristic():
    """`verification` is its own todo_type but isn't a code-change
    type — it's checking the system, not modifying it. The heuristic
    SHOULD still consider its description for the research-only check.
    (verification todos can still be legitimate non-research work;
    the regex only fires when research markers ALSO match.)"""
    from v2.agents.spec_generator import _is_research_only_by_title
    # Verification todo with a research-only description → caught
    assert _is_research_only_by_title(
        title="قبل البدء بأي تعديل، يقوم المحلل بقراءة الكود",
        desc="قبل البدء بأي تعديل، يقوم المحلل بقراءة الكود",
        todo_type="verification",
    ) is True
    # Verification todo with clean description (no research markers) → passes
    assert _is_research_only_by_title(
        title="Smoke test the new endpoint",
        desc="POST /opt-in with a valid payload and confirm 201",
        todo_type="verification",
    ) is False


# ── Real incident: backwards compatibility with the 2-arg call form ─


def test_legacy_two_arg_call_still_works():
    """The old call signature `_is_research_only_by_title(title, desc)`
    must still work (todo_type defaults to '' which falls through to
    the heuristic backstop). Catches any caller this PR forgot to
    update."""
    from v2.agents.spec_generator import _is_research_only_by_title
    # Clean code-change todo — should not flag
    assert _is_research_only_by_title(
        "Build new login page",
        "Add /login with email + password fields",
    ) is False
    # Research-only todo — should flag
    assert _is_research_only_by_title(
        "Investigate the login flow",
        "Review the codebase and list all auth endpoints",
    ) is True


def test_acme_full_incident_with_classifier():
    """Pin the EXACT failing case. Sonnet's Main App todo with
    todo_type='code_change' must NOT be dropped."""
    from v2.agents.spec_generator import _is_research_only_by_title
    title = "بناء مكون Opt-In Advanced (نموذج متعدد الخطوات)"
    desc = (
        "بناء مكون Angular لصفحة Opt-In Advanced يعمل كالتالي:\n"
        "- عرض نموذج متعدد الخطوات يجلب الأسئلة من API.\n"
        "- التحقق من صحة كل خطوة قبل الانتقال للتالية.\n"
        "- إرسال البيانات النهائية إلى backend وحساب Lead Rate."
    )
    # WITH todo_type='code_change' (the actual model output)
    assert _is_research_only_by_title(title, desc, "code_change") is False


# ── 2026-06-11: demote-vs-reject when research-drop orphans a project ──


def test_research_drop_orphan_demotes_not_rejects():
    """When research-only-drop removes the ONLY todo covering a
    role=edit project, the edit-project-coverage gate must DEMOTE that
    project to role=reference and ship the spec — NOT hard-reject with
    spec_edit_project_without_todo. The project whose only work was
    investigation genuinely needs no code change.

    This is the exact prod failure: a valid Sonnet spec where one
    project's todo was dropped, then the coverage gate fired on the
    now-empty project."""
    from v2.agents.spec_generator import _validate_spec_json
    spec = {
        "intent": "x", "request_type": "work", "scope_hint": "targeted",
        "projects": {
            "proj_api": {"role": "edit", "why": "owns the endpoint"},
            "proj_main": {"role": "edit", "why": "investigate the main app"},
        },
        "todos": [
            {"title": "Add endpoint",
             "description": "The API exposes a templates list endpoint.",
             "todo_type": "code_change", "edit_project_ids": ["proj_api"]},
            {"title": "Investigate main app",
             "description": "Investigate the main app structure before any modification.",
             "todo_type": "verification", "edit_project_ids": ["proj_main"]},
        ],
    }
    ok, reason = _validate_spec_json(spec, {"proj_api", "proj_main"})
    assert ok is True, f"should demote+ship, not reject: {reason}"
    assert spec["projects"]["proj_main"]["role"] == "reference", (
        "the orphaned-by-drop edit project must be demoted to reference"
    )


def test_truly_orphaned_edit_project_still_rejects():
    """The fix must NOT mask a real model error: an edit project with
    NO todo AND no dropped todo (the model simply advertised it and
    delivered nothing) must still reject."""
    from v2.agents.spec_generator import _validate_spec_json
    spec = {
        "intent": "x", "request_type": "work", "scope_hint": "targeted",
        "projects": {
            "proj_api": {"role": "edit", "why": "a"},
            "proj_main": {"role": "edit", "why": "b"},
        },
        "todos": [
            {"title": "Add endpoint",
             "description": "The API exposes a list endpoint.",
             "todo_type": "code_change", "edit_project_ids": ["proj_api"]},
        ],
    }
    ok, reason = _validate_spec_json(spec, {"proj_api", "proj_main"})
    assert ok is False
    assert "spec_edit_project_without_todo" in reason
    assert "proj_main" in reason
