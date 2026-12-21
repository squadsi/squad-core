"""howtouse ship (owner 2026-11-10 11:41): commit-trailer-no-pii / card-plan-all-steps / pr-title-clean.

Replays Example v1API PR #429's shapes with SYNTHETIC data only (no customer text, no real phone numbers):
  A) commit trailers never carry a phone tail / phone / email; titles, bodies, branch names are scrubbed; a
     test-time guard renders every customer-visible output from a phone-bearing session and asserts no PII.
  B) «What the plan was:» of a multi-step PR has one line per step (not step 1 only).
  C) PR title = concise model summary (validated, ≤72), deterministic fallback = the spec title without «I want…».
"""
import asyncio
import inspect
import re

import pytest

from pr_lifecycle import pii_guard as pii
from pr_lifecycle.branch import branch_name_for
from pr_lifecycle.commits import build_commit_message, format_trailers
from v2.orchestration import card_plan_steps as cps
from v2.orchestration import pr_title_clean as ptc

PHONE = "905551234567"            # synthetic
TAIL = "@" + PHONE[-6:]
EMAIL = "requester@acme-corp.io"  # synthetic
FLAGS = ()


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    for f in FLAGS:
        monkeypatch.delenv(f, raising=False)


# ── A) trailers + PII scrub ───────────────────────────────────────────────

@pytest.mark.parametrize("who", [TAIL, PHONE, "+" + PHONE, EMAIL, "U07ABCDEF"])
def test_trailer_is_neutral_for_any_approver(who):
    tr = format_trailers(spec_id="spec_1", approved_by=who, approved_via="explicit")
    assert "Approved-by: Squad requester" in tr
    assert not pii.has_pii(tr, [PHONE, EMAIL]) and PHONE[-6:] not in tr and "acme-corp" not in tr


def test_commit_subject_and_body_scrubbed():
    msg = build_commit_message(title=f"call {PHONE} when done", body=f"ping {EMAIL} or {TAIL}", spec_id="s",
                               todo_index=1, todo_total=3, approved_by=TAIL)
    assert not pii.has_pii(msg, [PHONE, EMAIL]) and pii.REDACTED in msg
    assert msg.startswith("feat(squad): [todo-001] call [redacted]")


@pytest.mark.parametrize("keep", ["2026-11-10T09:46:20Z", "version 1.2.3.4567", "port 8080", "id 12345678",
                                  "uuid 8b6145a4-1c2d-4e5f-9a0b-123456789abc", "sha 76bbd6e78e8685d1",
                                  "admin@example.com", "range 1000-2000", "x@users.noreply.github.com"])
def test_scrub_keeps_non_pii(keep):
    assert pii.scrub(keep) == keep


@pytest.mark.parametrize("bad", [PHONE, "+90 555 123 45 67", "(555) 123-4567 x", EMAIL, "+1-555-123-4567"])
def test_scrub_removes_phones_and_emails(bad):
    assert pii.REDACTED in pii.scrub(f"call {bad}") and pii.has_pii(f"call {bad}")


def test_markdown_scrub_skips_code_but_not_requester_ids():
    md = f"See \x60MaxValue = 2147483647\x60 and \x60\x60\x60\nid: 9876543210\n\x60\x60\x60\nCall {PHONE}. Code \x60{TAIL}\x60"
    out = pii.scrub_markdown(md, [PHONE])
    assert "2147483647" in out and "9876543210" in out          # diff facts in code survive
    assert PHONE not in out and PHONE[-6:] not in out           # requester ids gone everywhere


def test_superadmin_attribution_line_is_kept_but_requester_ids_go():
    md = f"> [!WARNING]\n> Added by super-admin request ops@squad.example, review before merge.\nCall {EMAIL} / {PHONE}"
    out = pii.scrub_markdown(md, [PHONE])
    assert "ops@squad.example" in out and EMAIL not in out and PHONE not in out


def test_open_or_update_pr_scrubs_title_and_body(monkeypatch):
    from pr_lifecycle import pr as prm
    sent = {}

    async def find(*a):
        return None

    async def post(url, token, body):
        sent.update(body)
        return 201, {"number": 1, "html_url": "https://github.com/a/b/pull/1"}
    monkeypatch.setattr(prm, "_gh_token", lambda r: "t")
    monkeypatch.setattr(prm, "_find_open_pr", find)
    monkeypatch.setattr(prm, "_gh_post", post)
    asyncio.run(prm.open_or_update_draft_pr(repo_full="a/b", branch="x", base="main", title=f"Fix for {PHONE}",
                                            body=f"Ask {EMAIL}\n\n\x60\x60\x60\n4294967295\n\x60\x60\x60"))
    assert PHONE not in sent["title"] and EMAIL not in sent["body"] and "4294967295" in sent["body"]


def test_guard_every_customer_visible_output_from_a_phone_session():
    """Test-time guard: render title / body / commit / branch the way the PR-open path does for a session whose
    requester is identified only by a phone (the 2026-05-20 + PR #429 shapes) — nothing may carry PII."""
    from pr_lifecycle.pr import human_pr_title, render_pr_body
    known = [PHONE, TAIL, EMAIL]
    title = human_pr_title(f"I want a callback to {PHONE}", "Backend v1")
    body = pii.scrub_markdown(render_pr_body(spec_title=f"I want a callback to {PHONE}", spec_id="spec_1",
                                             change_summary=f"Owner {EMAIL}", requested_by_name=PHONE,
                                             original_task=f"call me {PHONE}", customer_label=PHONE,
                                             triggered_by=TAIL), known)
    commit = build_commit_message(title=f"notify {TAIL}", spec_id="spec_1", approved_by=TAIL)
    branch = branch_name_for("spec_1", f"notify {PHONE}")
    for out in (title, body, commit, branch):
        assert not pii.has_pii(out, known), out


def test_guard_static_every_github_pr_write_goes_through_the_scrub():
    import claude_runner
    from pr_lifecycle import commits, pr
    assert "_pii.approver(approved_by)" in inspect.getsource(commits.format_trailers)
    src = inspect.getsource(pr.open_or_update_draft_pr)
    assert "_pii.scrub(title), _pii.scrub_markdown(body)" in src
    cr = inspect.getsource(claude_runner._create_pr)
    assert '"title": _pii.scrub(_pr_title)' in cr and "_pii.scrub_markdown(" in cr


# ── B) plan card: every step ──────────────────────────────────────────────

SUMS = {
    "m1": "The system now has one shared place that remembers the batch job: range, running or stopped, counts. "
          "Every failed item is recorded. The worker and the controls come in the next steps.",
    "m2": "The system will now have a background job that goes through the chosen range one by one. It records failures.",
    "m3": "You will be able to manage the batch job from the API. Invalid ranges are rejected.",
}


def test_multi_step_card_lists_every_step():
    group = [{"milestone_id": m, "step_no": i} for i, m in ((2, "m2"), (1, "m1"), (3, "m3"))]
    out = cps.summary(group, SUMS.get)
    lines = out.splitlines()
    assert lines == [
        "1. The system now has one shared place that remembers the batch job.",
        "2. The system will now have a background job that goes through the chosen range one by one.",
        "3. You will be able to manage the batch job from the API.",
    ] or (len(lines) == 3 and [ln[:2] for ln in lines] == ["1.", "2.", "3."]), out
    assert "next steps" not in out


def test_identical_step_summaries_keep_the_legacy_text():
    group = [{"milestone_id": "a", "step_no": 1}, {"milestone_id": "b", "step_no": 2}]
    assert cps.summary(group, lambda mid: SUMS["m3"]) == SUMS["m3"]


def test_step_line_cuts_long_sentences_and_skips_forward_refs():
    long = "Adds " + ", ".join(f"field{i}" for i in range(60)) + "."
    assert len(cps.step_line(long)) <= 171
    assert cps.step_line("Step two and three come in the next steps. Adds the worker.") == "Adds the worker."
    ar = "سيقوم النظام بإضافة مهمة خلفية. الباقي في الخطوات التالية."
    assert cps.step_line(ar) == "سيقوم النظام بإضافة مهمة خلفية."


def test_card_is_wired_into_the_final_summary():
    from v2.orchestration import spec_pipeline as sp
    assert "_cps.summary(group, _milestone_customer_summary)" in inspect.getsource(sp._format_final_summary)


# ── C) PR title ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,core", [
    ("I want a backgroundservice to do the following", "Backgroundservice"),
    ("Please add a logout button", "Add a logout button"),
    ("Can you fix the 401 on bundle select?", "Fix the 401 on bundle select"),
    ("We need to make sure the cart total updates as follows:", "Make sure the cart total updates"),
    ("بدي صفحة تسجيل دخول جديدة", "صفحة تسجيل دخول جديدة"),
    ("Fix login", "Fix login"),
])
def test_deterministic_fallback(raw, core):
    assert ptc.clean_core(raw) == core


def _llm(title):
    async def c(system, user):
        c.seen = (system, user)
        return {"title": title}
    return c


def test_model_title_used_when_valid_and_under_72():
    call = _llm("Add batch AI-draft job for course ID ranges")
    t = asyncio.run(ptc.title_for({}, "I want a backgroundservice to do the following", "Backend v1", [],
                                  request="I want a backgroundservice …", call_llm=call))
    assert t == "Squad · Add batch AI-draft job for course ID ranges (Backend v1)" and len(t) <= 72
    assert "at most 51 characters" in call.seen[0] and "I want a backgroundservice" in call.seen[1]


@pytest.mark.parametrize("bad", ["I want a background service", "", "x", f"Call {PHONE} for the job",
                                 "A" * 80, "Line one\nline two", "Please add the job"])
def test_bad_model_title_falls_back(bad):
    t = asyncio.run(ptc.title_for({}, "I want a backgroundservice to do the following", "Backend v1", [],
                                  call_llm=_llm(bad)))
    assert t == "Squad · Backgroundservice (Backend v1)"


def test_title_wired_into_v2_pr_open():
    from v2.orchestration import spec_pipeline as sp
    src = inspect.getsource(sp._open_pr_after_final_approval)
    assert "await _title_for(session, title" in src and "request=_orig_task" in src
