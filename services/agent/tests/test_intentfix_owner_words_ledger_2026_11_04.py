"""intentfix 2026-11-04 — F1 owner words whole + first, F2 requirement ledger.
Synthetic fixtures only (made-up shop / made-up services)."""
from datetime import datetime, timedelta, timezone

import pytest

from v2 import owner_words as ow
from v2 import requirement_ledger as rl

FEEDBACK = 'Wrong! the real checkout has NO generic "Next" button — each step moves by its own action'
ORIGINAL = "Steps of the shop wizard must be linked. " * 30
DRAFT = "CURRENT DRAFT SPEC — keep every todo the feedback does not mention\n" + "\n".join(
    f"{i}. [Web] add a default Next button to step {i} " + "x" * 200 for i in range(1, 6))


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k in ("SQ_OWNER_WORDS_PROMPT_CAP",):
        monkeypatch.delenv(k, raising=False)


def test_revise_prompt_puts_correction_first_and_whole():
    p = ow.revise_prompt(ORIGINAL, DRAFT, FEEDBACK)
    assert p.startswith(ow.CORRECTION_HEAD)
    assert FEEDBACK in p[:800]
    assert len(ORIGINAL + DRAFT) > 2000
    assert FEEDBACK in ow.fit(p)                         # never truncated on the way to spec_gen
    assert ow.present_at_top("role: owner\nmessage: " + ow.fit(p), FEEDBACK)


def test_fit_shortens_draft_never_owner_words(monkeypatch):
    monkeypatch.setenv("SQ_OWNER_WORDS_PROMPT_CAP", "3000")
    long_fb = "keep my prompt verbatim " * 150                  # 3600 chars of owner words
    p = ow.revise_prompt(ORIGINAL * 3, DRAFT * 3, long_fb)
    out = ow.fit(p)
    assert long_fb.strip() in out
    assert "shortened by Squad" in out
    assert len(out) < len(p)


def test_plain_owner_message_not_cut_below_hard_cap():
    msg = "the report is wrong " * 1000                         # 20k chars, no spans
    assert ow.fit(msg) == msg


def test_keep_and_scoped():
    assert ow.keep("z" * 5000, 800) == "z" * 5000
    s = ow.scoped_revise_prompt("orig", "todo one", FEEDBACK, legacy="L")
    assert s.startswith(ow.CORRECTION_HEAD) and "todo one" in s


def test_hoist_moves_block_to_top():
    prompt = "PRIOR_ATTEMPTS …\n\nrole: owner\nprojects: …\nmessage: " + ow.revise_prompt("o", "d", FEEDBACK)
    h = ow.hoist(prompt)
    assert h.startswith(ow.CORRECTION_HEAD) and FEEDBACK in h[:600]
    assert h.count(FEEDBACK) == 1 and "see the very top" in h


# ── F2 ledger ────────────────────────────────────────────────────────────
NOW = datetime(2026, 6, 10, 12, tzinfo=timezone.utc)


def _row(i, msg, *, pids=("p_ai",), state="completed", ac=None, days=3, sess=None, rf=None):
    return {"id": f"spec_{i}", "ref_code": f"S-{i:06d}", "session_id": sess or f"sess{i}",
            "user_message": msg, "reopen_feedback": rf, "acceptance_criteria": ac or [],
            "state": state, "created_at": (NOW - timedelta(days=days)).isoformat(), "project_ids": list(pids)}


ROWS = [
    _row(1, "Replace the AI prompt in the generator service with the text in my file. Keep it verbatim, "
            "in Spanish, exactly as written.\n## Files attached by the user\nSECRET FILE BODY",
         ac=["The generator prompt equals the attached file word for word, in Spanish"]),
    _row(2, "The generator service must be the only place that calls the AI; other apps call it.", days=12),
    _row(3, "Login must only allow admins of group 6", pids=("p_ai",)),            # other topic (auth)
    _row(4, "Make the deploy use 443 only", pids=("p_ai",)),                      # other topic (deploy)
    _row(5, "Use the AI only from the billing app", pids=("p_billing",)),         # other component
    _row(6, "draft shape", state="pending_approval", ac=["DRAFT AC with a Next button"], sess="cur",
         rf="no Next button please"),
]
MSG = "I don't want any structured response!! give me the same response coming from the AI call"


def test_ledger_selects_constraints_by_component_and_topic():
    ents = rl.select(MSG, ROWS, project_ids={"p_ai"}, linked_sessions={"cur"}, now=NOW)
    refs = [e["ref"] for e in ents]
    assert "S-000001" in refs and "S-000002" in refs
    assert "S-000003" not in refs and "S-000004" not in refs and "S-000005" not in refs
    linked = [e for e in ents if e["why"] == "linked"]
    assert linked and linked[0]["acs"] == [] and "no Next button" in linked[0]["correction"]
    block = rl.render(ents)
    assert block.startswith(ow.REQ_OPEN) and "verbatim" in block and "SECRET FILE BODY" not in block
    assert "word for word" in block                       # the approved AC is carried


def test_ledger_block_survives_fit(monkeypatch):
    monkeypatch.setenv("SQ_OWNER_WORDS_PROMPT_CAP", "1500")
    block = rl.render(rl.select(MSG, ROWS, project_ids={"p_ai"}, now=NOW))
    out = ow.fit(block + "\n" + "old history " * 400)
    assert block in out


def test_ledger_flag_off(monkeypatch):
    assert rl.block_for_spec_gen(tenant_id="t", session_id="s", message=MSG, discovery={}, projects=[],
                                 fetch=lambda *a, **k: ROWS, session={"id": "s"}) == ""


def test_block_for_spec_gen_and_memory_wiring_inject():
    from v2 import memory_wiring as mw
    blk = rl.block_for_spec_gen(tenant_id="t", session_id="s", message=MSG,
                                discovery={"discovery_affected_project_ids": ["p_ai"]}, projects=[],
                                fetch=lambda *a, **k: ROWS, session={"id": "s"}, as_of=NOW.isoformat())
    assert "S-000001" in blk
    out = mw.apply_spec_gen_hints("role: owner\nmessage: hi", {rl.SESSION_KEY: blk})
    assert out.startswith(ow.REQ_OPEN)


def test_followup_text_reply_first_and_parsable():
    from v2 import prior_attempts as pa
    from v2 import thread_followup as tf
    fu = {"parent_task_number": "12", "parent_spec_id": "spec_p",
          "prs": {"p": {"pr_url": "https://github.com/acme/api/pull/4", "branch": "b", "mode": tf.SAME_PR}}}
    txt = rl.followup_text("put it in the generator service, not the api", {}, fu, how=tf._HOW, mark=tf.MARK,
                           parent_text="old ask", fetch_one=lambda q, a: {"acceptance_criteria": ["AC one"]})
    assert txt.index("put it in the generator") < txt.index("old ask")
    assert "AC one" in txt and "WHERE TO WORK" in txt
    assert pa.own_words(txt) == "put it in the generator service, not the api"


def test_prior_attempts_carry_acs_and_linked():
    from v2 import prior_attempts as pa
    p = dict(ROWS[0], analysis={}, phone="x")
    r = pa.decide("same request", [p], now=NOW)
    assert r.attempts[0].acs
    r.linked = ["S-000002"]
    assert "acceptance it promised" in pa.render_prompt_block(r) and "S-000002" in pa.render_prompt_block(r)
    ln = pa._linked_refs(MSG, [], tenant_id="t", as_of=NOW.isoformat(), fetch=lambda *a, **k: ROWS)
    assert "S-000001" in ln
