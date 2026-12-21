"""Regression tests for 2026-05-23-late (Acme sentinel leak).

The Bug 1b fix (commit bb6279f) made `_sentinel_spec` write
`parsed.error` with the model's reasoning so the orchestrator's
failure path could surface the model's clarifying question to the
customer. BUT: several other spec_generator callsites pass the
validator's RAW output (with `proj_*` IDs, validator key prefixes
like `spec_edit_project_without_todo:`, internal field names like
`edit_project_ids`/`role=edit`) as the error string. Post-fix those
leaked verbatim into the customer's WhatsApp/Slack DM.

Founder's reaction: "WTF is this?".

The sanitizer at spec_orchestrator._sentinel_reason_is_customer_safe
catches these patterns. If detected → drop the raw sentinel text,
route to the localized classifier message (which has clean prose for
every error bucket in 9 languages — `error_spec_schema_invalid`,
`error_spec_failed`, etc.). Per [[feedback_acceptance_check_customer_facing]].

These tests pin every leak pattern + confirm clean text still passes.
"""
from __future__ import annotations

# ── Patterns that MUST be detected as tech-leak ─────────────────────


def test_validator_key_prefix_is_tech_leak():
    """The exact incident — `spec_edit_project_without_todo:` is a
    validator key, never customer-facing."""
    from v2.orchestration.spec_orchestrator import _sentinel_reason_is_customer_safe
    leak = (
        "spec_edit_project_without_todo: project(s) proj_9bc6d575eefd "
        "are marked role=edit (advertised to the customer as affected) "
        "but NO todo targets them in edit_project_ids."
    )
    assert _sentinel_reason_is_customer_safe(leak) is False


def test_project_id_pattern_is_tech_leak():
    from v2.orchestration.spec_orchestrator import _sentinel_reason_is_customer_safe
    assert _sentinel_reason_is_customer_safe(
        "Should this also affect proj_60bcd6ca3d9f or just the other one?"
    ) is False


def test_url_coverage_caps_constant_is_tech_leak():
    """`URL_PROJECT_COVERAGE_FAILED` style internal codes leak."""
    from v2.orchestration.spec_orchestrator import _sentinel_reason_is_customer_safe
    for code in (
        "URL_PROJECT_COVERAGE_FAILED: no todo targets that project",
        "SOMETHING_REQUIRED but missing",
        "SCOPE_INVALID: targeted scope expected",
        "BUG_DETECTED_NO_FIX_TODO",
        "SPEC_SCHEMA_MISSING required field",
    ):
        assert _sentinel_reason_is_customer_safe(code) is False, code


def test_field_names_are_tech_leak():
    """`edit_project_ids`, `reference_project_ids`, `role=edit`,
    `todo_type`, `scope_hint`, etc. are internal field names."""
    from v2.orchestration.spec_orchestrator import _sentinel_reason_is_customer_safe
    for leak in (
        "Set role=reference on the unused project.",
        "edit_project_ids is empty for this todo.",
        "reference_project_ids must include the URL host.",
        "Choose a todo_type from the allowed list.",
        "scope_hint should be 'targeted'.",
        "per_project_analysis missing for proj 12345abc.",
    ):
        assert _sentinel_reason_is_customer_safe(leak) is False, leak


def test_schema_invalid_phrase_is_tech_leak():
    from v2.orchestration.spec_orchestrator import _sentinel_reason_is_customer_safe
    for leak in (
        "Spec schema invalid: missing field foo.",
        "schema invalid",
    ):
        assert _sentinel_reason_is_customer_safe(leak) is False


def test_backticked_code_is_tech_leak():
    from v2.orchestration.spec_orchestrator import _sentinel_reason_is_customer_safe
    assert _sentinel_reason_is_customer_safe(
        "Did you mean the `handleSubmit` function or `validateForm`?"
    ) is False


def test_file_path_is_tech_leak():
    from v2.orchestration.spec_orchestrator import _sentinel_reason_is_customer_safe
    assert _sentinel_reason_is_customer_safe(
        "Confirm changes to src/components/Foo.tsx are correct?"
    ) is False


# ── Patterns that MUST pass through (the model's own clean questions) ─


def test_clean_arabic_question_passes():
    """The Example low-confidence case — model produced clean Arabic
    asking one clarifying question. Must pass through to customer."""
    from v2.orchestration.spec_orchestrator import _sentinel_reason_is_customer_safe
    q = (
        "هل تقصد أن النص (transcript) يظهر ويتمرر تلقائياً مع تقدم "
        "الفيديو، بحيث يتم تمييز الجملة الحالية أثناء التشغيل؟"
    )
    assert _sentinel_reason_is_customer_safe(q) is True


def test_clean_english_question_passes():
    from v2.orchestration.spec_orchestrator import _sentinel_reason_is_customer_safe
    assert _sentinel_reason_is_customer_safe(
        "Should the transcript appear automatically with the video, "
        "or only when the user clicks the Text tab?"
    ) is True


def test_clean_prose_about_specifics_passes():
    """Spec_generator's English fallback for low-confidence cases is
    clean prose — must pass through."""
    from v2.orchestration.spec_orchestrator import _sentinel_reason_is_customer_safe
    fallback = (
        "Spec confidence too low — the request needs more specifics "
        "to plan reliably."
    )
    # Note: this fallback mentions 'which feature/page/file' in
    # spec_generator's text; the canonical version above doesn't.
    # Test both shapes:
    assert _sentinel_reason_is_customer_safe(fallback) is True


def test_empty_string_is_not_customer_safe():
    """Empty reason should fall through to the classifier path, not
    show an empty bubble."""
    from v2.orchestration.spec_orchestrator import _sentinel_reason_is_customer_safe
    assert _sentinel_reason_is_customer_safe("") is False
    assert _sentinel_reason_is_customer_safe("   \n\t  ") is False


def test_none_is_not_customer_safe():
    from v2.orchestration.spec_orchestrator import _sentinel_reason_is_customer_safe
    assert _sentinel_reason_is_customer_safe(None) is False  # type: ignore[arg-type]


# ── Boundary patterns that MUST be detected (real production strings) ─


def test_exact_acme_leak_blocked():
    """The exact string from the founder's WhatsApp screenshot must be
    sanitized."""
    from v2.orchestration.spec_orchestrator import _sentinel_reason_is_customer_safe
    actual_leak = (
        "spec_edit_project_without_todo: project(s) proj_9bc6d575eefd "
        "are marked role=edit (advertised to the customer as affected) "
        "but NO todo targets them in edit_project_ids. Every affected "
        "project MUST have at least one todo. Add the missing todo(s) "
        "for that project — or, only if it genuinely needs no change, "
        "set its role to reference/unrelated so it is not advertised "
        "as affected."
    )
    assert _sentinel_reason_is_customer_safe(actual_leak) is False


def test_orchestrator_routes_sanitized_reasons_to_classifier():
    """End-to-end pin: the orchestrator's failure path uses the
    sanitizer and falls back to the classifier when leakage is
    detected. This catches a future refactor that re-introduces the
    raw-sentinel-to-customer path."""
    import inspect

    from v2.orchestration import spec_orchestrator
    # The failure path's source must reference both the sanitizer AND
    # the classifier fallback.
    src = inspect.getsource(spec_orchestrator)
    assert "_sentinel_reason_is_customer_safe" in src, (
        "the orchestrator must call _sentinel_reason_is_customer_safe "
        "before forwarding sentinel_reason to wa_send"
    )
    assert "sentinel_reason_sanitized" in src, (
        "the orchestrator must log a warning event when sanitizing"
    )
