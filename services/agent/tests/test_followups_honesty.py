"""External-followups honesty (2026-07-30, SCORM lesson): a completion that hides
a required-but-external step (infra/CDN/env/migration) reads as done when it is
only half done. These pin the pure extractor + the render, incl. the real SCORM
case where Squad's fix needed a CloudFront behavior it could not make itself."""
from v2.orchestration.followups_honesty import (
    extract_contract_conflicts,
    extract_followups,
    render,
)

# ── locked-contract conflict surface (SCORM scorm_proxy_content) ──────────────

def test_locked_contract_directive_is_surfaced():
    # the REAL scorm_proxy_content contract that the SCORM fix silently broke
    contracts = [{
        "id": "scorm_proxy_content", "status": "locked", "type": "http_api",
        "notes": ("Endpoint streams raw SCORM package file bytes with the "
                  "correct content-type header rather than a JSON payload. The "
                  "frontend must use the absolute URL this endpoint returns as "
                  "the iframe src, never routing it through the Angular router."),
    }]
    cc = extract_contract_conflicts(contracts)
    assert len(cc) == 1
    assert "scorm_proxy_content" in cc[0] and "must use the absolute URL" in cc[0]
    out = render([], cc)
    assert "LOCKED contract" in out and "scorm_proxy_content" in out


def test_unlocked_or_directiveless_contract_is_ignored():
    assert extract_contract_conflicts([
        {"id": "c1", "status": "draft",
         "notes": "the frontend must use the absolute url"},          # not locked
        {"id": "c2", "status": "locked",
         "notes": "streams raw bytes with a content-type header"},    # no directive
        {"id": "c3", "status": "locked", "notes": ""},                # empty
    ]) == []


def test_render_combines_followups_and_conflicts():
    out = render(["add a cloudfront behavior"], ["`x` requires: must do y"])
    assert "Action required" in out and "LOCKED contract" in out


def test_scorm_cloudfront_followup_is_surfaced():
    # the exact shape of the SCORM spec's out-of-scope line
    task = (
        "Make the SCORM content same-origin.\n"
        "[Infra — our team, not Squad] Add a CloudFront behavior forwarding "
        "/api/scorm/proxy/* and /api/scorm/runtime/* to the v1 origin."
    )
    fu = extract_followups(task, "")
    assert any("cloudfront" in f.lower() for f in fu)
    section = render(fu)
    assert "Action required" in section and "CloudFront" in section


def test_env_var_and_migration_are_surfaced():
    summary = (
        "Added the billing webhook handler.\n"
        "You must set the STRIPE_WEBHOOK_SECRET environment variable.\n"
        "Run the database migration 0142_add_webhook_events before deploy."
    )
    fu = extract_followups("", summary)
    assert len(fu) >= 2
    joined = " ".join(fu).lower()
    assert "environment variable" in joined and "migration" in joined


def test_no_false_positive_on_plain_code_change():
    # a normal completed feature with NO external step → no caveat, no noise
    task = "Add a dark-mode toggle to the settings page."
    summary = "Added ThemeService and a toggle component; persisted to localStorage."
    assert extract_followups(task, summary) == []
    assert render([]) == ""


def test_incidental_topic_word_without_action_does_not_fire():
    # merely mentioning 'dns' or 'cdn' without an action verb must NOT trip it
    assert extract_followups("the cdn already serves these images", "") == []


def test_render_lists_and_caps():
    fu = ["add a cloudfront behavior", "set the env var", "run the migration"]
    out = render(fu)
    assert out.startswith("⚠️")
    for f in fu:
        assert f in out
