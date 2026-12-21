"""A RE-SENT original task at an approval gate must NOT be read as a revise note
(live 2026-09-15, customer spec_0b713c8257cc4ea6):

  16:15  customer sends the cert-download ticket
  …the revise hung (fixed by #511); customer clicked ❌ Cancel (which only backed
  out the revise window, not the task), then RE-SENT the exact same ticket.
  17:58  Squad echoed the WHOLE ticket back: "Got it — I'll revise the plan: …
         Send ✅ to apply." — treating a fresh re-send as a revise.

Root: at an approval gate `looks_like_revise_note` classifies ANY substantive
free text as revise feedback. A verbatim re-paste of the ORIGINAL task is not a
change note — the customer thinks the task is stuck. It must route to the
Continue-vs-Cancel-and-start-fresh prompt, not a revise window.

`_looks_like_task_resend` compares distinctive tokens against the spec's original
task (`discovery_message`, else the first user message): a near-full re-send trips
it; a short revise modifier ('only backend') cannot.
"""
from v2.orchestration.spec_orchestrator import SpecOrchestrator

# the exact live ticket (Arabic prose + English error line)
_CERT = (
    "يوجد مشكلة في بوابة التعلم - صفحة شهاداتي عند الضغط على تنزيل الشهادة تظهر "
    "رسالة خطأ ولا تنزل الشهادة\nعلما ان الصفحة يكون فيها شهادات الدورات العادية "
    "وشهادات دورات سكورم والمشكلة على الدورات العادية لا يمكن تنزيل الشهادة\n"
    "Cannot download SCORM/CUZ certificate: missing companyId for course 4\n"
    "الدورة ليست سكورم !!"
)

# _looks_like_task_resend never touches self → call unbound with a dummy.
_resend = SpecOrchestrator._looks_like_task_resend


def _sess(orig=None, messages=None):
    return {"id": "s", "phone": "p", "data": {"discovery_message": orig or ""},
            "messages": messages or []}


def test_verbatim_resend_is_detected():
    assert _resend(None, _sess(_CERT), _CERT) is True


def test_resend_with_trivial_edit_still_detected():
    # a couple of extra chars / whitespace must not defeat it
    assert _resend(None, _sess(_CERT), _CERT + "\n\nياريت تحلها") is True


def test_short_revise_note_is_not_a_resend():
    s = _sess(_CERT)
    assert _resend(None, s, "only backend") is False
    assert _resend(None, s, "غيّر الجزء الخلفي فقط") is False


def test_falls_back_to_first_user_message_when_no_discovery_message():
    s = _sess(orig="", messages=[{"role": "user", "text": _CERT}])
    assert _resend(None, s, _CERT) is True


def test_no_original_task_means_no_match():
    assert _resend(None, _sess(orig=""), _CERT) is False


def test_never_raises_on_bad_input():
    assert _resend(None, {}, None) is False
    assert _resend(None, {"data": "not-a-dict"}, "x") is False
