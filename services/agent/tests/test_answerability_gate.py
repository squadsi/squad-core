"""Offline unit tests for v2.agents.answerability_gate (pure parts).

2026-09-11 (spec_ad2f27bd, "بناء رابع بوابة"): the HARD gate that decides whether
a planner clarification is already answered by the request. These pin the strict
contract: only a confident verdict WITH a concrete answer + evidence counts as
answerable — everything else fails toward asking the customer.

Loaded by file path so the module's zero heavy deps aren't shadowed by the `v2`
package __init__ chain (runtime `X | None` unions won't import under 3.9).
"""
import importlib.util
import os

_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "v2", "agents", "answerability_gate.py",
)
_spec = importlib.util.spec_from_file_location("answerability_gate", _PATH)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

build_answerability_prompt = _mod.build_answerability_prompt
parse_verdict = _mod.parse_verdict
is_answerable = _mod.is_answerable
answer_text = _mod.answer_text
ANSWERABLE_FLOOR = _mod.ANSWERABLE_FLOOR


def test_prompt_embeds_request_and_question_and_is_strict():
    system, user = build_answerability_prompt(
        "What is the Full URL the button calls?",
        "The download button hits /api/certificates/26228/downloadRequest and 404s.",
    )
    # request + question both present in the user turn
    assert "/api/certificates/26228/downloadRequest" in user
    assert "Full URL" in user
    # strictness contract present in the system turn
    assert "STRICT" in system
    assert "When in doubt" in system
    assert "verbatim" in system.lower() or "copied verbatim" in system.lower()


def test_confident_answerable_verdict_passes():
    v = {
        "answerable": True,
        "answer": "/api/certificates/26228/downloadRequest",
        "evidence": "the download button hits /api/certificates/26228/downloadRequest",
        "confidence": 0.95,
    }
    assert is_answerable(v) is True
    assert answer_text(v) == "/api/certificates/26228/downloadRequest"


def test_low_confidence_does_not_pass():
    v = {"answerable": True, "answer": "/api/x", "evidence": "x", "confidence": 0.5}
    assert is_answerable(v) is False


def test_answerable_but_no_answer_does_not_pass():
    v = {"answerable": True, "answer": "", "evidence": "something", "confidence": 0.99}
    assert is_answerable(v) is False


def test_answerable_but_no_evidence_does_not_pass():
    # A confident 'yes' with an answer but no quoted evidence is treated as a
    # guess — fail toward asking.
    v = {"answerable": True, "answer": "/api/x", "evidence": "", "confidence": 0.99}
    assert is_answerable(v) is False


def test_not_answerable_does_not_pass():
    v = {"answerable": False, "answer": "", "evidence": "", "confidence": 0.9}
    assert is_answerable(v) is False


def test_parse_verdict_is_defensive():
    # Garbage / missing / wrong-typed fields never raise and never pass.
    assert is_answerable(parse_verdict(None)) is False
    assert is_answerable(parse_verdict("nope")) is False
    assert is_answerable(parse_verdict({"confidence": "high"})) is False
    v = parse_verdict({"answerable": 1, "confidence": 3.0, "answer": " x ",
                       "evidence": " y "})
    assert v["confidence"] == 1.0        # clamped to [0,1]
    assert v["answer"] == "x"            # trimmed
    assert v["evidence"] == "y"


def test_floor_is_high_by_design():
    # A false positive means building on a guess, so the bar is steep.
    assert ANSWERABLE_FLOOR >= 0.7
