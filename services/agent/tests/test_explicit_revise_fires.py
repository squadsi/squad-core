"""An EXPLICIT revise (📝 button / keyword) WITH a typed note must FIRE on the
note alone — never hang waiting for a redundant ✅ (live 2026-09-15, customer
spec_0b713c8257cc4ea6):

  16:15  customer: "…صفحة شهاداتي عند الضغط على تنزيل الشهادة تظهر رسالة خطأ…"
  16:25  customer: 📝                 (explicit Revise → empty window opens)
  16:25  customer: "هذا خطأ فرونت !!!" (the change note → buffered SILENTLY)
  …then nothing. For 40 min the sweep re-extended fire_at every ~7s
  (fire_expired_windows kept the revise-with-note OPEN "waiting for an
  explicit ✅"). The customer, having already clicked 📝 and said what was
  wrong, got zero response.

Root: the 2026-09-03 "never auto-fire a revise on silence" safety was written
for (a) a NOTE-LESS revise and (b) an INFERRED revise (a plain message
auto-classified as feedback → the destructive 'read as revise-all → wiped the
plan' case). It over-reached to ALSO hold an explicit revise that carried a
real note.

Fix pinned here:
  1. PendingIntent carries `explicit` (survives the JSON round-trip).
  2. fire_expired_windows fires when `has_fb and pi_item.explicit`; every other
     revise (note-less, or inferred/explicit=False) still waits for ✅.
  3. The inferred plain-message open site passes explicit=False; the button/
     keyword site defaults explicit=True.
"""
import inspect

from v2.orchestration import feedback_window as fw
from v2.orchestration.feedback_window import PendingIntent

# ── 1. the flag survives serialization ───────────────────────────────────────

def test_pending_intent_carries_explicit_through_json():
    pi = PendingIntent(action="revise", scope="all", points=[],
                       feedback_buffer="هذا خطأ فرونت", opened_at=1.0,
                       fire_at=2.0, explicit=True)
    back = PendingIntent.from_dict(pi.to_json())
    assert back.explicit is True
    # legacy rows (written before the field existed) default to NOT explicit,
    # so they keep the conservative hold-for-✅ behavior.
    legacy = PendingIntent.from_dict({"action": "revise", "feedback_buffer": "x"})
    assert legacy.explicit is False


# ── 2. open_window plumbs the flag ───────────────────────────────────────────

def test_open_window_accepts_explicit():
    sig = inspect.signature(fw.open_window)
    assert "explicit" in sig.parameters
    assert sig.parameters["explicit"].default is False


# ── 3. the fire decision: explicit + note → fire; else hold ───────────────────

def test_fire_gate_only_fires_explicit_revise_with_note():
    src = inspect.getsource(fw.fire_expired_windows)
    # the discriminator: a revise is held UNLESS it is explicit AND has a note.
    assert "if not (has_fb and pi_item.explicit):" in src
    # the note-less / inferred branches still re-arm + wait (never fire on silence)
    assert "pi_item.fire_at = time.time() + DEFAULT_TTL_SECONDS" in src
    # and the atomic-claim drop path for a note-less timeout is preserved
    assert "if mark_firing(sid) is None:" in src


# ── 4. inferred plain-message revise is NOT explicit ─────────────────────────

def test_inferred_plain_message_revise_is_not_explicit():
    import v2.orchestration.spec_orchestrator as so
    # the free-text-at-approval path (looks_like_revise_note) opens explicit=False
    whole = inspect.getsource(so)
    # both inferred sites must pass explicit=False; the confirmation-window helper
    # defaults explicit=True (button / keyword invocations).
    assert whole.count("explicit=False") >= 2
    sig = inspect.signature(so.SpecOrchestrator._open_confirmation_window)
    assert sig.parameters["explicit"].default is True
