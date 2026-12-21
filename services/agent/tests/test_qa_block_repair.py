"""missing_qa_block is a FORMAT failure, never a customer-facing refusal.

Live incident 2026-07-19: a legit question ("give me the status enum
options") ran 7 tool rounds on prod, the model answered WITHOUT the `qa`
JSON block, fail-closed parsing defaulted to answerable=False
("missing_qa_block"), and the customer got "🚫 No Comment."

Pins the two fixes:
  1. renderer: missing_qa_block renders the soft try-again line — the
     fixed "No Comment" is reserved for REAL guardrail verdicts.
  2. models: qa_from_json still fails closed (unchanged safety), and real
     refusal reasons still render No Comment.
"""
from v2.agents.discovery.models import DiscoveryReport
from v2.agents.qa.models import QAAnswer, QAReport, qa_from_json
from v2.agents.qa.renderer import render_qa


def _report(qa: QAAnswer) -> QAReport:
    return QAReport(core=DiscoveryReport(), qa=qa)


def test_missing_block_renders_soft_retry_not_no_comment():
    qa = qa_from_json(None)      # parser's fail-closed default
    assert qa.answerable is False
    assert qa.refusal_reason == "missing_qa_block"
    out = render_qa(_report(qa), language="en")
    assert "No Comment" not in out
    assert "try again" in out


def test_real_refusals_still_render_no_comment():
    for reason in ("off_workspace", "secret_request", "high_risk", ""):
        qa = QAAnswer(answerable=False, refusal_reason=reason)
        out = render_qa(_report(qa), language="en")
        assert "No Comment" in out, reason


def test_arabic_soft_retry_for_missing_block():
    qa = QAAnswer(answerable=False, refusal_reason="missing_qa_block")
    out = render_qa(_report(qa), language="ar")
    assert "لا تعليق" not in out


def test_agent_repair_prompt_is_wired():
    """The loop repairs a missing block once before giving up: pin the
    mechanism pieces — counter init + repair message + bounded to 1 —
    by source inspection (the full loop needs a live LLM gateway)."""
    import inspect

    from v2.agents.qa import agent as qa_agent
    src = inspect.getsource(qa_agent)
    assert "qa_block_repairs = 0" in src
    assert 'qa.refusal_reason == "missing_qa_block"' in src
    assert "qa_block_repairs < 1" in src
    assert "qa.block_repair" in src
