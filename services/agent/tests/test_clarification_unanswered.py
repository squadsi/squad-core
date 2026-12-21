"""2026-09-24 fix — a LEGITIMATE planner clarification the customer never answered.

When the planner asks a clarifying question and the customer resends a new message
(superseding it) or lets the 24h TTL lapse, the spec died into the `unknown`
bucket — and if the unanswered question merely MENTIONED "404", it was mislabeled
`repo_missing`, firing a wrong "your repos can't be found" message.

The fix: its own `clarification_unanswered` bucket (stamped at the supersession
point in clarification/state.py), matched BEFORE `repo_missing`, with the weak
bare-"404" trigger removed from `repo_missing`. These pin the classifier +
customer message + owner attribution.
"""
from __future__ import annotations


def test_bare_404_no_longer_means_repo_missing():
    from v2.orchestration.spec_pipeline_v2 import _classify_failure_cause
    # An unanswered clarification quoting the customer's own question — the ONLY
    # repo_missing trigger it used to hit was the bare "404".
    err = "customer asked: why do I get a 404 on /api/certificates/26228/download ?"
    assert _classify_failure_cause(err) != "repo_missing"


def test_real_missing_repo_still_classifies():
    from v2.orchestration.spec_pipeline_v2 import _classify_failure_cause
    assert _classify_failure_cause("fatal: repository not found") == "repo_missing"
    assert _classify_failure_cause(
        "ERROR: could not find remote repository") == "repo_missing"


def test_stamped_clarification_classifies_and_wins_over_404():
    from v2.orchestration.spec_pipeline_v2 import _classify_failure_cause
    assert _classify_failure_cause(
        "clarification_unanswered") == "clarification_unanswered"
    # even alongside a 404 mention, the clarification bucket (matched first) wins.
    assert _classify_failure_cause(
        "clarification_unanswered; customer asked about a 404") \
        == "clarification_unanswered"


def test_customer_blurb_is_honest_not_repos():
    from v2.orchestration.spec_pipeline_v2 import scrub_error_for_customer
    msg = scrub_error_for_customer("clarification_unanswered").lower()
    assert "hear back" in msg or "question" in msg
    assert "repos" not in msg and "repositories" not in msg


def test_owner_is_customer_env_not_unknown_not_squad():
    from observability.failure_ledger import classify_owner
    stage, cls = classify_owner("clarification_unanswered")
    assert cls == "customer_env"     # out of the 'unknown' blind spot, not squad
    assert stage == "clarification"
