"""Offline unit test for clarification_guard.clarification_redundant.

2026-09-11 (spec_ad2f27bd): the planner asked the customer for the "Full URL the
button calls" when the request LITERALLY contained
`/api/certificates/26228/downloadRequest` (404). That is a squad defect, but it
looked like an ordinary clarification, so SISA never saw it. This pins the
detector that stamps such a case `redundant_clarification`.

Pure + I/O-free — no DB, no import of the heavy pipeline. Loaded by file path so
the module's zero heavy deps aren't shadowed by the `v2` package __init__ chain
(which uses runtime `X | None` unions and won't import under Python 3.9).
"""
import importlib.util
import os

_GUARD_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "v2", "agents", "clarification_guard.py",
)
_spec = importlib.util.spec_from_file_location("clarification_guard", _GUARD_PATH)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
clarification_redundant = _mod.clarification_redundant
asks_user_to_self_serve_diagnostic = _mod.asks_user_to_self_serve_diagnostic


def test_self_serve_flags_the_coach_streaming_offload():
    # the exact 2026-09-28 questions the planner punted onto the founder
    assert asks_user_to_self_serve_diagnostic(
        "Do backend logs for the affected user on lecture 20682 show "
        "'Coach: streaming failed' (stream_error), 'failed to build context', or no request log?"
    ) is True
    assert asks_user_to_self_serve_diagnostic(
        "Does calling the same endpoint locally with numeric courseId/lectureId "
        "(not strings) return SSE frames successfully?"
    ) is True


def test_self_serve_flags_logs_run_and_locate_offloads():
    for q in ("Can you check the logs and tell me if it shows an error?",
              "Please run the endpoint locally and tell me if it returns data",
              "Which file implements the Coach mode buttons?",
              "Do the server logs reveal a context_error?"):
        assert asks_user_to_self_serve_diagnostic(q) is True, q


def test_self_serve_flags_the_2026_09_29_recurrence_exact_questions():
    # 2026-09-29 (#557/#560 gap RECURRENCE): the two EXACT questions the planner
    # punted onto the non-technical Example customer. BOTH must be rejected.
    assert asks_user_to_self_serve_diagnostic(
        "Can you share the v1 backend logs around the failing request "
        "(the logged Coach streaming exception) for lecture 20682 / course 399?"
    ) is True
    assert asks_user_to_self_serve_diagnostic(
        "Is there an ALB/CloudFront/nginx layer in front of v1.example-academy.test "
        "that may buffer or terminate long SSE responses despite "
        "X-Accel-Buffering: no?"
    ) is True


def test_self_serve_flags_share_logs_and_infra_near_misses():
    # (a) share/send/attach/paste logs, log group, stack trace — read-only diag
    for q in ("Could you send us the CloudWatch logs for that request?",
              "Please attach the error logs from the log group for course 399.",
              "Can you paste the stack trace from the failing request?"):
        assert asks_user_to_self_serve_diagnostic(q) is True, q
    # (b) infra / edge topology — operator-owned, never a customer question
    for q in ("Is there a reverse proxy or CDN buffering the streaming response?",
              "Is nginx in front of the API terminating the SSE connection early?",
              "Is there an API gateway or load balancer that might buffer long "
              "responses?"):
        assert asks_user_to_self_serve_diagnostic(q) is True, q


def test_self_serve_does_not_flag_legit_user_only_questions():
    # decisions / secrets / external facts only the user knows must still ask
    for q in ("Which Stripe account — the platform account or each academy's own?",
              "Should we log errors to CloudWatch or Sentry?",
              "Can you share a link or example that shows the current behaviour?",
              "Which file should the new config live in?",
              "Do you want auto-renewal enabled by default?",
              # 2026-09-29: near legit business asks that MUST still reach the user
              "Should we launch in the Gulf region first?",
              "Do you want a buffer of a few days before the trial ends?"):
        assert asks_user_to_self_serve_diagnostic(q) is False, q


def test_self_serve_empty_is_false():
    assert asks_user_to_self_serve_diagnostic("") is False
    assert asks_user_to_self_serve_diagnostic(None) is False


def test_asks_for_url_that_request_already_gave_is_redundant():
    # The exact spec_ad2f27bd shape (Arabic question + English "Full URL").
    question = "ما هو المسار الكامل (Full URL) الذي يستدعيه الزر؟"
    ask = (
        "زر تحميل الشهادة يرجع 404 عند استدعاء "
        "/api/certificates/26228/downloadRequest — صلحه"
    )
    assert clarification_redundant(question, ask) is True


def test_english_endpoint_question_with_given_path_is_redundant():
    question = "What is the full endpoint / route the button calls?"
    ask = "The button hits https://api.example.test/api/certificates/26228/downloadRequest and 404s."
    assert clarification_redundant(question, ask) is True


def test_url_question_but_request_has_no_url_is_not_redundant():
    # Genuinely ambiguous — the customer gave no URL/path to work from.
    question = "What URL should the new button call?"
    ask = "Add a download button to the certificate page."
    assert clarification_redundant(question, ask) is False


def test_non_url_question_is_not_redundant():
    # A different kind of clarification, even if the request has a path.
    question = "Which environment should this deploy to, staging or prod?"
    ask = "Fix /api/certificates/26228/downloadRequest which returns 404."
    assert clarification_redundant(question, ask) is False


def test_empty_inputs_are_not_redundant():
    assert clarification_redundant("", "") is False
    assert clarification_redundant("What is the URL?", "") is False
    assert clarification_redundant("", "/api/x/y") is False
