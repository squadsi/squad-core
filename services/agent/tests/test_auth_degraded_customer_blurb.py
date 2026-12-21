"""Pin the customer-facing message for auth-degraded executor failures.

Without this, every change to spec_pipeline_v2's classifier risks
silently demoting the auth_degraded bucket to the generic "auth"
bucket — losing the actionable message that tells the admin exactly
what to fix.

Tied to the 2026-06-07 incident: the previous customer message for
GitHub auth failures was "GitHub authentication kept failing on every
repo", which doesn't tell the admin (a) that NO PR was opened, or
(b) that they need to check the GitHub App installation.
"""
from __future__ import annotations


def test_executor_guard_raise_classifies_as_auth_degraded():
    """The error string produced by v2/agents/executor.py when it
    catches ExecutorAuthDegraded must classify as `auth_degraded`,
    not the generic `auth` bucket. The actionable customer blurb
    only fires for the specific bucket."""
    from v2.orchestration.spec_pipeline_v2 import _classify_failure_cause

    # Exact string the executor wrapper produces (see
    # services/agent/v2/agents/executor.py — ExecutorAuthDegraded catch).
    err = (
        "auth_degraded: refusing to write to 'v1' — GitHub "
        "authentication failed earlier in this milestone "
        "(PullAuthError: remote: Invalid username or token...). "
        "No PR opened; no half-committed edits."
    )
    assert _classify_failure_cause(err) == "auth_degraded", (
        "Executor-guard error string fell through to a different bucket. "
        "The customer would have gotten the wrong blurb."
    )


def test_marker_string_path_classifies_as_auth_degraded():
    """When the executor scans tool messages for the
    AUTH_ERROR_DO_NOT_PROCEED marker (LLM stopped without writing),
    the resulting failure string must also classify as auth_degraded."""
    from v2.orchestration.spec_pipeline_v2 import _classify_failure_cause

    err = (
        "auth_degraded: GitHub authentication failed for one or more "
        "repos during read. Aborted before any write to avoid "
        "committing code based on stale/missing source."
    )
    assert _classify_failure_cause(err) == "auth_degraded"


def test_raw_marker_in_tool_output_classifies_as_auth_degraded():
    """If the raw AUTH_ERROR_DO_NOT_PROCEED marker substring leaks
    through into the milestone's last_error (e.g. via the message
    scan), it must still classify cleanly."""
    from v2.orchestration.spec_pipeline_v2 import _classify_failure_cause

    err = (
        "AUTH_ERROR_DO_NOT_PROCEED: PullAuthError for repo=v1 "
        "file=foo.py: remote: Invalid username or token..."
    )
    assert _classify_failure_cause(err) == "auth_degraded"


def test_genuine_raw_github_auth_still_classifies_as_auth():
    """Belt-and-braces: didn't accidentally re-classify raw GitHub
    auth errors that have nothing to do with the executor guard."""
    from v2.orchestration.spec_pipeline_v2 import _classify_failure_cause

    err = (
        "pullautherror: remote: invalid username or token. "
        "Authentication failed for 'https://github.com/Owner/Repo.git'"
    )
    assert _classify_failure_cause(err) == "auth", (
        "Generic raw-auth bucket was over-shadowed by the new "
        "auth_degraded bucket. Customers without the executor guard "
        "would get the wrong message."
    )


def test_auth_degraded_blurb_is_actionable():
    """The customer blurb must (a) say no PR was opened so the
    customer doesn't go hunt for one, and (b) name the GitHub App
    so the admin knows exactly what to check."""
    from v2.orchestration.spec_pipeline_v2 import _CASCADE_CUSTOMER_BLURB

    blurb = _CASCADE_CUSTOMER_BLURB["auth_degraded"].lower()
    # No PR signal — customer shouldn't think a PR was opened.
    assert "wouldn't be built" in blurb or "no pr" in blurb or "before pushing" in blurb, (
        f"Auth-degraded blurb doesn't tell the customer that NO PR was "
        f"opened. They'll go looking for one and get confused. "
        f"Current blurb: {blurb!r}"
    )
    # GitHub App named explicitly — actionable for the admin.
    assert "github app" in blurb, (
        f"Auth-degraded blurb doesn't name the GitHub App. The admin "
        f"won't know what to check. Current blurb: {blurb!r}"
    )
    # Founder rule (feedback_no_hedging_in_errors): no probably / maybe / likely.
    for hedge in ("probably", "maybe", "likely", "might", "could be"):
        assert hedge not in blurb, (
            f"Auth-degraded blurb contains hedging word {hedge!r} — "
            f"violates feedback_no_hedging_in_errors hard rule."
        )
