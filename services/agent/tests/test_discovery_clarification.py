"""Regression tests for the 2026-05-23 grounded-clarification refactor.

Pins:
  1. The customer-safe sanitizer drops questions with code-ish refs
     (file paths, line numbers, SQL, DevTools mentions, backtick code).
     Per `feedback_acceptance_check_customer_facing.md` — clean text
     only, never half-stripped.
  2. The under-grounded heuristic flags only the truly empty cases:
     low confidence AND no findings AND no plan, OR explicit error
     with nothing to fall back on. High-confidence reports with minor
     questions stay internal; spec_gen's own confidence gate handles
     those (Bug 1c, same PR).

The end-to-end "_run_discovery_phase emits clarification" path is
integration-tested via the live pipeline — the orchestrator has heavy
DB / wa_send / discovery-agent dependencies that aren't worth
recreating in unit-land for the marginal coverage gain. The sanitizer
+ heuristic ARE the surfaces most likely to regress on a refactor.
"""
from __future__ import annotations

from dataclasses import dataclass, field

# ── 1. Customer-safe question sanitizer ─────────────────────────────


def test_clean_question_passes_through():
    """A normal customer-friendly question survives unchanged."""
    from v2.orchestration.spec_orchestrator import _customer_safe_question
    q = "Should the transcript scroll automatically with the video?"
    assert _customer_safe_question(q) == q


def test_arabic_question_passes_through():
    """Arabic / RTL text mustn't trip the heuristics."""
    from v2.orchestration.spec_orchestrator import _customer_safe_question
    q = "هل تقصد أن النص يتمرر تلقائياً مع الفيديو؟"
    assert _customer_safe_question(q) == q


def test_question_with_file_path_dropped():
    """Discovery sometimes leaks 'in src/components/Foo.tsx' — drop it."""
    from v2.orchestration.spec_orchestrator import _customer_safe_question
    assert _customer_safe_question(
        "Should the change touch src/components/Foo.tsx or just the parent?"
    ) == ""


def test_question_with_extension_only_dropped():
    """Bare filename with code extension is still a leak."""
    from v2.orchestration.spec_orchestrator import _customer_safe_question
    for q in (
        "Do you want a change in transcript.tsx?",
        "Update Settings.cs?",
        "Modify api.py too?",
    ):
        assert _customer_safe_question(q) == "", f"should drop: {q!r}"


def test_question_with_line_col_dropped():
    from v2.orchestration.spec_orchestrator import _customer_safe_question
    assert _customer_safe_question(
        "Confirm the error at lib/foo.ts:42:5 is the one to fix?"
    ) == ""


def test_question_with_sql_keyword_dropped():
    """SQL DML/DDL is operator language, not customer language."""
    from v2.orchestration.spec_orchestrator import _customer_safe_question
    for q in (
        "Should we add a SELECT on users for active filter?",
        "Add an INSERT into audit_log on submit?",
        "CREATE TABLE for the new feature?",
    ):
        assert _customer_safe_question(q) == "", f"should drop: {q!r}"


def test_question_with_devtools_dropped():
    from v2.orchestration.spec_orchestrator import _customer_safe_question
    for q in (
        "Should the console.log calls stay?",
        "Open DevTools to verify the network panel?",
        "Where in stderr does it print?",
    ):
        assert _customer_safe_question(q) == "", f"should drop: {q!r}"


def test_question_with_backtick_code_dropped():
    """Backticks signal code refs — drop."""
    from v2.orchestration.spec_orchestrator import _customer_safe_question
    assert _customer_safe_question(
        "Should the `handleSubmit` callback also fire?"
    ) == ""


def test_too_short_question_dropped():
    from v2.orchestration.spec_orchestrator import _customer_safe_question
    for q in ("?", "yes?", "no??"):
        assert _customer_safe_question(q) == "", f"too short: {q!r}"


def test_too_long_question_dropped():
    from v2.orchestration.spec_orchestrator import _customer_safe_question
    assert _customer_safe_question("Q? " + ("x" * 400)) == ""


def test_empty_or_none_returns_empty():
    from v2.orchestration.spec_orchestrator import _customer_safe_question
    assert _customer_safe_question("") == ""
    assert _customer_safe_question(None) == ""  # type: ignore[arg-type]


def test_whitespace_only_returns_empty():
    from v2.orchestration.spec_orchestrator import _customer_safe_question
    assert _customer_safe_question("   \t\n  ") == ""


# ── 2. Under-grounded discovery heuristic ───────────────────────────


@dataclass
class _StubReport:
    """Minimal stand-in for DiscoveryReport with just the fields the
    heuristic inspects. Local — avoids importing the heavy discovery
    package and its litellm transitive imports in this test."""
    confidence: float = 0.0
    findings: list = field(default_factory=list)
    plan: list = field(default_factory=list)
    error: str = ""


def _h(report):
    """Shortcut to call the heuristic via a stub orchestrator instance."""
    # _discovery_under_grounded is a regular method that only reads
    # attributes of `report` — no self state. Bind it via Class.method
    # so we don't have to construct a full SpecOrchestrator.
    from v2.orchestration.spec_orchestrator import SpecOrchestrator
    return SpecOrchestrator._discovery_under_grounded(None, report)  # type: ignore[arg-type]


def test_high_confidence_with_findings_is_grounded():
    """The Example case post-fix shape — Sonnet returned conf=1.0
    and 5 component findings. Must NOT trigger clarification; spec_gen
    handles the rest."""
    assert _h(_StubReport(confidence=1.0, findings=[{}] * 5, plan=[])) is False


def test_low_confidence_but_with_plan_is_grounded():
    """Discovery's own confidence dipped, but it produced an actionable
    plan. spec_gen can work from the plan — don't bother the customer."""
    assert _h(_StubReport(confidence=0.4, findings=[], plan=[{}, {}])) is False


def test_low_conf_no_findings_no_plan_is_under_grounded():
    """The truly bad case — discovery can't ground at all. Surface
    questions to the customer."""
    assert _h(_StubReport(confidence=0.4, findings=[], plan=[])) is True


def test_exact_threshold_boundary():
    """Threshold is 0.7 — strictly less than means under-grounded."""
    assert _h(_StubReport(confidence=0.7, findings=[], plan=[])) is False
    assert _h(_StubReport(confidence=0.69, findings=[], plan=[])) is True


def test_error_with_no_grounding_is_under_grounded():
    """Discovery raised (caught + persisted as error). Nothing to
    fall back on → clarify with the customer."""
    assert _h(_StubReport(
        confidence=0.0, findings=[], plan=[],
        error="discovery failed safely: TimeoutError",
    )) is True


def test_error_but_with_findings_is_grounded():
    """Partial-but-useful — discovery surfaced findings before failing.
    Better to ship to spec_gen with the partial signal than block the
    customer."""
    assert _h(_StubReport(
        confidence=0.4, findings=[{}], plan=[],
        error="discovery failed safely: hit_tool_budget",
    )) is False


def test_zero_confidence_with_findings_is_grounded():
    """confidence=0 but findings present (model didn't self-rate but
    DID read files). spec_gen can work from the findings."""
    assert _h(_StubReport(confidence=0.0, findings=[{}, {}, {}], plan=[])) is False


# ── 2026-09-28: a non-technical customer must never get an infra/internal question
def test_infra_and_internal_questions_dropped():
    from v2.orchestration.spec_orchestrator import _customer_safe_question
    for q in (
        "Which AWS region and credentials are used for Bedrock in the production "
        "EBS environment, and has the chosen model been granted explicit access?",
        "The academy subscription project appears to be V1 "
        "(proj_60bcd6ca3d9f/acmev1) because it owns /payments/proccess-subscription",
        "Which IAM role does the CloudWatch log group use?",
        "Should the new column be added via a migration file to the database table?",
    ):
        assert _customer_safe_question(q) == "", f"should drop (technical): {q!r}"


def test_plain_business_questions_still_pass():
    from v2.orchestration.spec_orchestrator import _customer_safe_question
    for q in (
        "Which subscription package should be the default — Basic or Pro?",
        "Should new users get a 7-day free trial?",
        "Do you want the certificate emailed automatically to students?",
        "Should we launch in the Gulf region first?",
        "Do you want to notify the academy owner when a payment fails?",
    ):
        assert _customer_safe_question(q) == q, f"should keep (plain): {q!r}"


# ── 2026-09-29 (#557/#560 gap RECURRENCE): a non-technical customer must never be
# asked to SHARE backend logs, nor about ALB/CloudFront/nginx/SSE-buffering infra.
def test_logs_and_infra_topology_questions_dropped():
    from v2.orchestration.spec_orchestrator import _customer_safe_question
    for q in (
        # the two EXACT questions the planner leaked to the Example customer
        "Can you share the v1 backend logs around the failing request "
        "(the logged Coach streaming exception) for lecture 20682 / course 399?",
        "Is there an ALB/CloudFront/nginx layer in front of v1.example-academy.test "
        "that may buffer or terminate long SSE responses despite "
        "X-Accel-Buffering: no?",
        # near-miss variants
        "Could you send us the CloudWatch logs for that request?",
        "Please attach the error logs from the log group for course 399.",
        "Is there a reverse proxy or CDN buffering the streaming response?",
        "Is nginx in front of the API terminating the SSE connection early?",
        "Can you paste the stack trace from the failing request?",
        "Is there an API gateway or load balancer that might buffer long responses?",
    ):
        assert _customer_safe_question(q) == "", f"should drop (infra/logs): {q!r}"


def test_log_related_business_decisions_still_pass():
    # A product DECISION that merely mentions logging is not a self-serve
    # diagnostic — the customer must still be able to answer it.
    from v2.orchestration.spec_orchestrator import _customer_safe_question
    for q in (
        "Should we email students a receipt when a payment succeeds?",
        "Should we keep a history of the last five quiz attempts?",
    ):
        assert _customer_safe_question(q) == q, f"should keep (business): {q!r}"
