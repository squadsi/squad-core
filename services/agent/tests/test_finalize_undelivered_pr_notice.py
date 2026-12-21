"""Red→green for finalize's undelivered-PR corrective notice.

Defect (prod, founder's own workspace, last 48h): spec_760e1bd0 (all 5 todos
completed, every milestone row carries a real PR #36) and spec_084f932 (all 3
todos completed, 2 real PRs) were stamped `failed` because the in-memory PR
counter under-read to 0 from replica-stale / cross-host `all_ms_results`. PR
#583 fixed the STORED state (promote failed→partial_success on a durable
re-read), but the customer SUMMARY was already composed + sent from the same
stale data and rendered the FALSE header "❌ Couldn't finish — no pull request
was opened." — the founder's verbatim disaster. `undelivered_pr_notice` emits a
corrective message naming the durable PR URL(s), but ONLY when the summary
surfaced zero PRs (so it never contradicts a truthful summary).
"""
from v2.orchestration.spec_pipeline_v2 import undelivered_pr_notice

_PR = "https://github.com/Example-Academy/b2bService/pull/36"
_PR2 = "https://github.com/Example-Academy/Studyportal/pull/200"


def test_notice_fires_when_summary_showed_zero_prs_but_pr_exists():
    """The under-report case: summary surfaced 0 PRs, DB proves one shipped."""
    msg = undelivered_pr_notice(0, [_PR])
    assert msg is not None
    assert _PR in msg
    # Honest in BOTH promotion arms — asserts only that a PR opened for the work
    # that completed, never "all your changes shipped" (sibling todos may fail).
    assert "no pull request" not in msg.lower()
    # Bilingual (English + Arabic surfaces).
    assert "pull request" in msg.lower()
    assert "Pull Request" in msg


def test_notice_lists_every_durable_pr():
    msg = undelivered_pr_notice(0, [_PR, _PR2])
    assert msg is not None
    assert _PR in msg and _PR2 in msg


def test_silent_when_summary_already_showed_a_pr():
    """Never contradict a truthful summary (pr_count<=_n_pr, so _n_pr>0 means
    the customer already saw a PR block)."""
    assert undelivered_pr_notice(1, [_PR]) is None
    assert undelivered_pr_notice(3, [_PR]) is None


def test_silent_when_no_durable_pr():
    """A genuinely empty failure (or the partial_success-rollup arm with zero
    durable PRs) must stay silent — never invent a PR."""
    assert undelivered_pr_notice(0, []) is None
    assert undelivered_pr_notice(0, None) is None
    assert undelivered_pr_notice(0, ["", "   "]) is None


def test_whitespace_urls_are_stripped_and_ignored():
    msg = undelivered_pr_notice(0, ["  " + _PR + "  ", ""])
    assert msg is not None
    assert _PR in msg
    # No stray leading/trailing padding carried into the rendered URL line.
    assert "  " + _PR not in msg
