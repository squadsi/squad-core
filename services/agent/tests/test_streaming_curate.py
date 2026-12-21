"""Customer streaming curation core (P1) — esp. the leak invariant.

The whole design's safety promise is: a route/verb/path/jargon can NEVER
reach a customer-facing label. These tests pin that structurally (the
chokepoint drops to a generic template) plus the taxonomy, suppression,
dedup, and never-raise behavior.
"""
from __future__ import annotations

from v2.streaming.curate import (
    CustomerEvent,
    StreamState,
    curate,
    scrub_label,
)


def _ev(t, **data):
    return {"type": t, "spec_ref": "S-TEST01", "data": data}


# ── THE leak invariant (safety-critical) ───────────────────────────────
def test_label_never_leaks_routes_verbs_paths_jargon():
    """The real live intent that motivated this — and friends — must NOT
    appear in the customer label. Each drops to the generic template."""
    leaky = [
        "Add the auth-gated GET /v1/bundle-user-order endpoint",
        "Call DELETE /api/users/user/{userId}",
        "Update PaymentDataService.cs in src/app/services",
        "Wire the EF migration for the Lead schema",
        "Add a DbSet<BundleUserOrder> to the DbContext",
        "Fix the controller handler at ACA.Data.Repositories",
        "POST /admin/funnels/{id} from the guard clause",
    ]
    for lbl in leaky:
        st, ev = curate(StreamState(), _ev("milestone_start", i=2, n=5, customer_label=lbl))
        assert ev is not None
        assert ev.label == "Working on the next change", f"LEAK: {lbl!r} -> {ev.label!r}"
        # and structurally: no forbidden token survives anywhere in the label
        assert scrub_label(ev.label) == ev.label


def test_clean_customer_label_passes_through():
    st, ev = curate(StreamState(), _ev(
        "milestone_start", i=2, n=5,
        customer_label="Building the bundle security gate",
    ))
    assert ev.label == "Building the bundle security gate"
    assert ev.phase == "building" and ev.step == {"i": 2, "n": 5}


def test_scrub_label_direct():
    assert scrub_label("Building the funnel page") == "Building the funnel page"
    assert scrub_label("GET /v1/x") is None
    assert scrub_label("touch /api/users") is None
    assert scrub_label("edit Foo.cs") is None
    assert scrub_label("the migration runs") is None       # banned word
    assert scrub_label("") is None
    assert scrub_label(None) is None
    # a benign sentence with 'get' as a normal verb (no slash) is fine
    assert scrub_label("Let users get their orders") == "Let users get their orders"


# ── taxonomy mapping ───────────────────────────────────────────────────
def test_taxonomy_phase_mapping():
    cases = {
        "clone_start": "understanding",
        "spec_gen_progress": "planning",
        "awaiting_approval": "paused",
        "milestone_start": "building",
        "preflight_status": "reviewing",
        "pr": "finalizing",
        "done": "done",
        "stuck_detected": "hiccup",
        "no_progress_stop": "stopped",
    }
    for t, phase in cases.items():
        data = {"i": 1, "n": 3} if t == "milestone_start" else {}
        _, ev = curate(StreamState(), _ev(t, **data))
        assert ev is not None and ev.phase == phase, f"{t} -> {ev.phase if ev else None}"


def test_hiccup_never_narrates_the_retry():
    """A retry/stall must surface as a soft liveness label, never 'failed'."""
    _, ev = curate(StreamState(), _ev("push_retry"))
    assert ev.phase == "hiccup" and ev.label == "Still working on it"
    assert "fail" not in ev.label.lower() and "retry" not in ev.label.lower()


# ── noise suppression ──────────────────────────────────────────────────
def test_tool_churn_is_suppressed():
    for t in ("tool_start", "tool_done", "clone_done"):
        _, ev = curate(StreamState(), _ev(t, tool="edit", file="x.cs"))
        assert ev is None


def test_unknown_event_emits_nothing():
    _, ev = curate(StreamState(), _ev("some_internal_thing"))
    assert ev is None


# ── dedup ──────────────────────────────────────────────────────────────
def test_dedup_same_phase_step():
    st1, e1 = curate(StreamState(), _ev("milestone_start", i=1, n=4, customer_label="Build A"))
    assert e1 is not None
    st2, e2 = curate(st1, _ev("milestone_start", i=1, n=4, customer_label="Build A"))
    assert e2 is None                       # same (building, (1,4)) → suppressed
    st3, e3 = curate(st2, _ev("milestone_start", i=2, n=4, customer_label="Build B"))
    assert e3 is not None and e3.step == {"i": 2, "n": 4}


def test_pct_derived_from_step():
    _, ev = curate(StreamState(), _ev("milestone_start", i=3, n=4, customer_label="x"))
    assert ev.pct == 50          # (3-1)/4 = 50%


def test_done_with_pr_count():
    _, ev = curate(StreamState(), _ev("done", pr_count=2))
    assert ev.phase == "done" and "2 pull requests" in ev.label


# ── structural: never raises; output always clean ─────────────────────
def test_never_raises_on_garbage():
    assert curate(StreamState(), None)[1] is None
    assert curate(StreamState(), {})[1] is None
    # non-dict data → safe fallback (generic building label), not a crash
    assert curate(StreamState(), {"type": "milestone_start", "data": "nope"})[1].label == "Working on the next change"
    assert curate(StreamState(), _ev("milestone_start", i="x", n=None))[1].label == "Working on the next change"


def test_paused_question_is_scrubbed():
    _, ev = curate(StreamState(), _ev("awaiting_approval", question="Should I touch /api/orders?"))
    assert ev.phase == "paused"
    assert ev.label == "Ready for your go-ahead"   # leaked route → generic


def test_event_dataclass_is_seqless_and_clean():
    _, ev = curate(StreamState(), _ev("pr"))
    assert isinstance(ev, CustomerEvent)
    assert ev.seq == 0 and ev.at == ""   # persister assigns seq + at, not curate
