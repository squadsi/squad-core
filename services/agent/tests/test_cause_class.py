"""deployment/runtime cause-class classifier (S3.1). High-precision console
fingerprints → class + a prior-spec sweep (how the human found SCORM: the
"unable to find the LMS API" line lived in EARLIER specs). Pure."""
from v2.agents.diagnosis.cause_class import (
    AUTH_REDIRECT_LOOP,
    CORS,
    CROSS_ORIGIN_API,
    analyze,
    classify_cause,
    involves_embed,
    sweep_prior_specs,
)


def test_scorm_console_line_classifies():
    assert classify_cause(
        "Warning: Course was unable to find the LMS API for SetDataChunk"
    ) == CROSS_ORIGIN_API
    assert classify_cause("window.parent.API_1484_11 was null") == CROSS_ORIGIN_API


def test_other_topology_classes():
    assert classify_cause(
        "Access to fetch blocked by CORS policy: No 'Access-Control-Allow-Origin'"
    ) == CORS
    assert classify_cause("net::ERR_TOO_MANY_REDIRECTS") == AUTH_REDIRECT_LOOP


def test_non_topology_symptoms_return_empty():
    # the coupon bug + plain feature asks must NOT get a topology class
    assert classify_cause("applyCoupon returns 'No Details' for MC26") == ""
    assert classify_cause("add an export-to-excel button to the report") == ""
    assert classify_cause("") == ""


def test_prior_spec_sweep_finds_recurring_class():
    # SCORM shape: the current message is generic, the class lives in priors
    priors = [
        "scorm attendance not recorded; console: unable to find the LMS API",
        "still not working — Course was unable to find the LMS API",
        "add a certificate on completion",          # unrelated
    ]
    assert sweep_prior_specs(priors) == CROSS_ORIGIN_API      # 2 hits ≥ min_recur
    assert sweep_prior_specs(["one off: unable to find the LMS API"]) == ""  # <2


def test_involves_embed():
    assert involves_embed("the scorm player iframe is blank") is True
    assert involves_embed("fix the coupon math") is False


def test_analyze_current_wins_else_sweep():
    a = analyze("progress still not counting for scorm courses",
                ["console: unable to find the LMS API",
                 "Course was unable to find the LMS API"])
    assert a["cause_class"] == CROSS_ORIGIN_API and a["from_prior_sweep"] is True
    assert a["is_topology"] is True and a["involves_embed"] is True
    b = analyze("Course was unable to find the LMS API", [])
    assert b["from_current"] is True and b["from_prior_sweep"] is False
