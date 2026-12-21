"""Repeat-area detector (2026-07-30, SCORM lesson). A tenant back on an area with
≥2 COMPLETED specs is the strongest signal the earlier layer wasn't the root
cause. These pin the pure detection logic (the DB read is best-effort/untested)."""
from v2.agents.diagnosis.repeat_area import (
    RepeatAreaSignal,
    detect_repeat_area,
    significant_tokens,
)


def test_significant_tokens_drops_stopwords_and_urls():
    toks = significant_tokens(
        "the scorm attendance is not recorded <https://x.co/a> [attached pdf]")
    assert "scorm" in toks and "attendance" in toks and "recorded" in toks
    # stopwords + url + attachment marker gone
    assert "the" not in toks and "not" not in toks and "attached" not in toks
    assert not any(t.startswith("http") for t in toks)


def test_no_signal_below_min_prior():
    # only ONE completed spec shares the area → below min_prior=2 → no signal
    priors = [
        {"id": "s1", "state": "completed",
         "user_message": "scorm attendance progress not recorded"},
        {"id": "s2", "state": "completed", "user_message": "add a coupon field"},
    ]
    assert detect_repeat_area("scorm progress attendance broken", priors) is None


def test_repeat_area_detected_scorm():
    priors = [
        {"id": "s1", "state": "completed",
         "user_message": "scorm attendance not recorded, store progress"},
        {"id": "s2", "state": "completed",
         "user_message": "fix scorm progress commit and attendance autosave"},
        {"id": "s3", "state": "failed",
         "user_message": "scorm progress attendance certificate"},  # not counted
    ]
    sig = detect_repeat_area("scorm attendance progress still not counting", priors)
    assert isinstance(sig, RepeatAreaSignal)
    assert sig.count == 2                     # only the two COMPLETED ones
    assert set(sig.matched_spec_ids) == {"s1", "s2"}
    assert "scorm" in sig.keywords
    assert "diagnose-first" in sig.recommendation


def test_only_completed_and_partial_count():
    priors = [
        {"id": "s1", "state": "cancelled",
         "user_message": "scorm attendance progress"},
        {"id": "s2", "state": "rejected",
         "user_message": "scorm attendance progress"},
        {"id": "s3", "state": "partial_success",
         "user_message": "scorm attendance progress record"},
    ]
    # two are cancelled/rejected → don't count; only one partial → below min_prior
    assert detect_repeat_area("scorm attendance progress", priors) is None


def test_short_or_empty_message_is_safe():
    assert detect_repeat_area("", [{"id": "s", "state": "completed",
                                    "user_message": "scorm progress"}]) is None
    assert detect_repeat_area("hi", []) is None
