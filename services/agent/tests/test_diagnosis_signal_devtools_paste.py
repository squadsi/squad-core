"""Red→green for the browser/DevTools bug-report shape in the diagnosis
failure-signal extractor.

Defect (grounded in spec_f2cf70016bbc4c5e / S-C65VWV, tenant Example):
a customer pastes a browser DevTools trace of the failing request —

    Request URL
    https://v1.example-academy.test/v1/users/27
    Request Method
    PATCH
    Status Code
    405 Method Not Allowed

`extract_signal_deterministic` used to recover NEITHER the endpoint nor
the method here: the `METHOD /path` pattern needs the verb immediately
before a bare `/path` (DevTools states the verb on its own line, AFTER
the URL), and the bare-path pattern's lookbehind rejects a path that
sits inside a full `https://host/path` URL. So `endpoint == ""` →
`signal_is_verifiable` returns False (no INPUT anchor) → the pasted,
reproducible bug is NOT classified as a verifiable bug → the pipeline
does not bias scope to "bug" → Squad over-scopes and regenerates the
wrong endpoint instead of a targeted fix.

The fix makes the deterministic layer recover the method + endpoint from
this shape (and the "VERB https://host/path" inline form), while a
reference/docs URL in a feature ask stays non-verifiable.
"""
from __future__ import annotations

from v2.agents.diagnosis.signal import extract_signal_deterministic
from v2.reproduce_verify import signal_is_verifiable

DEVTOOLS_MULTILINE = (
    "في لوحة التحكم الجديدة\n"
    "يتم استخدم هذه ال endpoint وهي خاطئة وغير موجودة اصلا\n"
    "Request URL\n"
    "https://v1.example-academy.test/v1/users/27\n"
    "Request Method\n"
    "PATCH\n"
    "Status Code\n"
    "405 Method Not Allowed\n"
    "استخدم ال endpoint الصحيحة"
)

SLACK_INLINE = (
    "PATCH https://v1.example-academy.test/v1/users/27 Status Code 405 "
    "Method Not Allowed — use the correct endpoint"
)


def test_devtools_multiline_recovers_method_endpoint_status():
    """The canonical DevTools paste (verb + URL on separate labeled lines)."""
    sig = extract_signal_deterministic(DEVTOOLS_MULTILINE)
    assert sig.endpoint == "/v1/users/27", sig.to_dict()
    assert sig.http_method == "PATCH", sig.to_dict()
    assert sig.http_status == "405", sig.to_dict()


def test_devtools_paste_is_verifiable_bug():
    """The whole point: with the endpoint recovered, the reproducible bug
    report crosses `signal_is_verifiable` (INPUT anchor AND observable
    failure) so downstream scope classification treats it as a bug."""
    sig = extract_signal_deterministic(DEVTOOLS_MULTILINE)
    assert signal_is_verifiable(sig.to_dict()) is True


def test_slack_inline_verb_before_url():
    """`VERB https://host/path` recovers method + endpoint atomically."""
    sig = extract_signal_deterministic(SLACK_INLINE)
    assert sig.endpoint == "/v1/users/27", sig.to_dict()
    assert sig.http_method == "PATCH", sig.to_dict()
    assert signal_is_verifiable(sig.to_dict()) is True


def test_method_before_bare_path_still_works():
    """Regression guard: the original `POST /path` shape is unchanged."""
    sig = extract_signal_deterministic("POST /v1/coupon/MC26 returned error 400")
    assert sig.endpoint == "/v1/coupon/MC26", sig.to_dict()
    assert sig.http_method == "POST", sig.to_dict()


def test_reference_url_in_feature_ask_stays_non_verifiable():
    """Load-bearing negative (adversarial review): a docs/reference URL in a
    NON-bug message must NOT become a bug anchor just because a status-looking
    number is present. No HTTP verb and no `Request URL` label → the URL is
    not accepted as an endpoint → not verifiable → scope stays non-bug."""
    msg = (
        "the method returns POST data, see "
        "https://docs.stripe.com/api/errors it shows error 500 sometimes"
    )
    sig = extract_signal_deterministic(msg)
    assert sig.endpoint == "", sig.to_dict()
    assert signal_is_verifiable(sig.to_dict()) is False


def test_reference_url_in_add_a_page_ask_stays_non_verifiable():
    """A feature ask that pastes a reference link + mentions an error code
    must not flip to a bug anchor on the reference path."""
    msg = (
        "please add a page like https://github.com/org/repo/blob/main/README.md "
        "and also fix the error 500 on checkout"
    )
    sig = extract_signal_deterministic(msg)
    assert sig.endpoint == "", sig.to_dict()
    assert signal_is_verifiable(sig.to_dict()) is False


# ── Slack-wrapped endpoint + contrastive-absence symptom (spec_3787efb7) ──
# Real Example bug report (tenant b83fc283, 2026-08-20): the B2B report shows
# CUZ courses assigned to an assignment, but the v1 read endpoint returns none.
# It carries NO HTTP verb, NO status, NO "expected…but got…" cue — the anchor is
# a Slack `<url|label>` endpoint and a natural-language "shows X … but returns
# no X" symptom. `extract_signal_deterministic` used to pull ZERO signal → the
# bug was classified `scope="question"` → bug-localization + diagnosis were
# SKIPPED → the planner never located the read path, emitted empty plans for 42
# rounds and hard-failed `planner_emitted_empty_plan` (the fix was never built).
CONTRAST_SLACK_WRAPPED = (
    "<https://b2bservice.example-academy.test/learning-paths/1295/company-courses"
    "?companyId=319&amp;page=1&amp;sort_by=name"
    "|b2bservice.example-academy.test/learning-paths/1295/company-courses?…>\n"
    "shows that two cuz courses are assigned to the assignment id but the endpoint\n"
    "<https://v1.example-academy.test/v2/assigned-training"
    "|v1.example-academy.test/v2/assigned-training> returns no cuz courses"
)


def test_slack_wrapped_endpoint_recovered_past_the_report_url():
    """Scan EVERY url: the message LEADS with a b2b report link (guard-fail),
    then names the FAILING endpoint after the word 'endpoint'. `.search` used to
    stop at the first url and miss the real one."""
    sig = extract_signal_deterministic(CONTRAST_SLACK_WRAPPED)
    assert sig.endpoint == "/v2/assigned-training", sig.to_dict()


def test_contrastive_absence_populates_expected_actual():
    """'shows X … but returns no X' is a concrete expected-vs-actual the
    cue-word regex misses; the contrastive pass recovers it (link collapsed so
    the wrapped URL between 'but' and 'returns' doesn't blow the gap). The
    greedy object recovers the WHOLE noun phrase, not just its first word."""
    sig = extract_signal_deterministic(CONTRAST_SLACK_WRAPPED)
    assert sig.actual and "no cuz courses" in sig.actual.lower(), sig.to_dict()
    assert sig.expected and "cuz courses" in sig.expected.lower(), sig.to_dict()


def test_contrastive_bug_is_verifiable():
    """The whole point: endpoint (INPUT) + stated actual (FAILURE) → verifiable
    → the scope-signal override forces scope='bug' → localization runs."""
    sig = extract_signal_deterministic(CONTRAST_SLACK_WRAPPED)
    assert signal_is_verifiable(sig.to_dict()) is True


def test_contrastive_endpointless_still_verifiable():
    """An expected/actual pair alone (no endpoint) is a verifiable anchor."""
    sig = extract_signal_deterministic(
        "The dashboard shows 5 enrolled students but the report returns no students.")
    assert signal_is_verifiable(sig.to_dict()) is True


def test_absence_of_errors_is_not_a_failure():
    """Adversarial negative: an ABSENCE of errors/warnings/issues is a PASS —
    'but shows no errors' must never manufacture a bug signal."""
    sig = extract_signal_deterministic(
        "The checkout page loads fine but shows no errors in the console.")
    assert sig.actual == "" and signal_is_verifiable(sig.to_dict()) is False, sig.to_dict()


def test_requirement_phrasing_is_not_a_symptom():
    """Adversarial negative: '…but SHOULD/MUST return no duplicates' STATES a
    rule (a feature/requirement), not an observed symptom — must not flip."""
    sig = extract_signal_deterministic(
        "The importer should merge rows but must return no duplicates in output.")
    assert sig.actual == "" and signal_is_verifiable(sig.to_dict()) is False, sig.to_dict()


def test_want_more_feature_ask_is_not_a_symptom():
    """A 'we have N but I want M' feature ask has no observation-verb + absence
    clause → no contrastive signal, stays non-verifiable."""
    sig = extract_signal_deterministic(
        "We have 3 report tabs but I want 5 and a CSV export button.")
    assert signal_is_verifiable(sig.to_dict()) is False, sig.to_dict()


# ── fable adversarial battery 2026-08-21 — each MUST stay non-verifiable ──
def test_fable_polite_wish_register_not_a_bug():
    """FP-A: 'we'd like it to show no ads' — a wish, not a symptom."""
    sig = extract_signal_deterministic(
        "The app works fine but we'd like it to show no ads for premium users")
    assert signal_is_verifiable(sig.to_dict()) is False, sig.to_dict()


def test_fable_please_make_request_not_a_bug():
    """FP-B: 'please make the report include no test data' — a request."""
    sig = extract_signal_deterministic(
        "Everything looks good, but please make the report include no test data")
    assert signal_is_verifiable(sig.to_dict()) is False, sig.to_dict()


def test_fable_adjective_does_not_bypass_stoplist():
    """FP-C: greedy object sees the whole phrase, so 'no known issues' is caught
    by the 'issues' stoplist word — an adjective can't smuggle it past."""
    sig = extract_signal_deterministic(
        "Deployed the fix this morning, but the scanner shows no known issues anymore")
    assert signal_is_verifiable(sig.to_dict()) is False, sig.to_dict()


def test_fable_praise_zero_complaints_not_a_bug():
    """FP-D: 'had 0 complaints' — praise; 'complaints' is stoplisted and the
    source clause asserts no presence."""
    sig = extract_signal_deterministic(
        "We shipped the redesign last week but had 0 complaints from users")
    assert signal_is_verifiable(sig.to_dict()) is False, sig.to_dict()


def test_fable_temporal_yet_not_a_contrast():
    """FP-E: 'yet' dropped from the conjunction set — its temporal use in
    punctuation-light chat is indistinguishable from contrastive."""
    sig = extract_signal_deterministic(
        "no rush yet the settings page shows no export button so can you add one")
    assert signal_is_verifiable(sig.to_dict()) is False, sig.to_dict()


def test_fable_requirement_word_far_from_verb_still_guards():
    """LB-3: a requirement word >16 chars before the verb (the old fixed
    window missed it) is caught by scanning the full conjunction→verb gap."""
    sig = extract_signal_deterministic(
        "The cleanup works but it should, after the migration, return no orphaned rows")
    assert signal_is_verifiable(sig.to_dict()) is False, sig.to_dict()


def test_fable_wanted_new_endpoint_is_not_a_bug_anchor():
    """Change-1: a URL the customer asks to CREATE ('want a new endpoint …')
    must not be mined as a bug endpoint even though 'endpoint' precedes it."""
    sig = extract_signal_deterministic(
        "Full report at https://acme.atlassian.net/browse/PROJ-123 . We want a new "
        "endpoint https://api.acme.com/v2/refunds for processing refunds, customers "
        'saw "Refund failed" in the old flow')
    assert sig.endpoint == "", sig.to_dict()
    assert signal_is_verifiable(sig.to_dict()) is False, sig.to_dict()


def test_long_paste_is_bounded_and_fast():
    """The scan is capped (head+tail) → no event-loop stall on a big paste."""
    import time
    big = ("lorem ipsum but however whereas " * 4000) + \
          " the report shows 5 rows but returns no rows"
    t0 = time.perf_counter()
    extract_signal_deterministic(big)
    assert (time.perf_counter() - t0) < 0.5


# ── fable round-2 battery 2026-08-21 — count-carrying feature/praise/question ──
# The presence gate leaked these (a digit/"has" passed it); echo-or-endpoint
# drops them because the ABSENT thing is not what the source clause is about.
def test_fable_r2_count_feature_ask_not_a_bug():
    for msg in (
        "The dashboard has 3 tabs but has no export button, can you add one?",
        "The report shows 40 columns but includes no totals row. Please add a totals row.",
        "The player has many settings but shows no ads, love it!",
        "The suite ran 500 tests but shows no flakes this time, nice work",
        "The course has 4 modules but the app shows no offline mode - is that planned?",
    ):
        sig = extract_signal_deterministic(msg)
        assert signal_is_verifiable(sig.to_dict()) is False, (msg, sig.to_dict())


def test_fable_r2_trailing_clause_does_not_mask_real_bug():
    """F3: greedy object is cut at the clause break, so a bug that MENTIONS
    'error'/'bug' in a trailing clause is not wrongly stoplisted away. The
    absent 'courses' echoes the source → real bug survives."""
    sig = extract_signal_deterministic(
        "The admin shows 5 courses but the API returns no courses and the error banner stays blank")
    assert signal_is_verifiable(sig.to_dict()) is True, sig.to_dict()
    assert sig.actual == "returns no courses", sig.to_dict()


def test_fable_r2_recently_shipped_endpoint_is_a_bug():
    """F4: 'the NEW orders endpoint … fails 500' is a bug report about
    recently-shipped code — 'new' is not a create cue."""
    sig = extract_signal_deterministic(
        "the new orders endpoint https://api.example.test/v2/orders fails with "
        "'Internal Server Error' for every tenant")
    assert sig.endpoint == "/v2/orders", sig.to_dict()
    assert signal_is_verifiable(sig.to_dict()) is True


def test_fable_r2_should_be_url_is_not_a_bug_anchor():
    """F4: 'the endpoint should be <url>' is a wish, not a failing request."""
    sig = extract_signal_deterministic(
        "The endpoint should be https://api.example.test/v2/export and return a csv file for admins")
    assert sig.endpoint == "", sig.to_dict()
    assert signal_is_verifiable(sig.to_dict()) is False, sig.to_dict()


def test_fable_r2_status_cue_after_the_number():
    """F6: 'fails with 500' / 'returns 500' — the status cue can follow the
    number, not only precede it."""
    for msg in (
        "the enroll call POST /v2/enroll fails with 500 for every tenant",
        "GET /v2/report returns 500 intermittently",
    ):
        sig = extract_signal_deterministic(msg)
        assert sig.http_status == "500", (msg, sig.to_dict())
        assert signal_is_verifiable(sig.to_dict()) is True, msg
