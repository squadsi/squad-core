"""Live run #2 chat copy (squadsi/sandbox#2, 2026-12-21): the plan card said «Here's my plan for.», step 1 showed
Squad's own spec wording, and «📝 Got it — one moment…» came right before «✅ On it — started»."""
from v2 import owner_internals as oi
from v2 import step_post_owner as spo
from v2.orchestration import spec_approval_ui as ui
from v2.orchestration import spec_orchestrator as so

REQ = ("Repos: sandbox\n\nAdd a hello.py script that prints Hello from squad-core with a unit test and a short "
       "README section")
HEADER = ("Here's my plan for: Add a hello.py script that prints \"Hello from squad-core\" with a unit test and a "
          "short README section.")
DESC = ("In the sandbox repository, add the hello.py script the requester asked for: when it is run it prints exactly "
        "the line Hello from squad-core. There must be exactly one such script in the repository — if an open change "
        "for it already exists, extend that change rather than adding a second parallel version. It must run with the "
        "plain Python interpreter and no extra packages.")


def test_header_never_label_only_without_context():
    out = oi.sanitize(HEADER)
    assert out.startswith("Here's my plan for: ") and "script that prints" in out
    assert out.strip() != "Here's my plan for."


def test_requester_words_are_kept():
    keep = oi.requester_terms(REQ)
    assert "hello.py" in keep and "squad-core" in keep
    assert oi.sanitize(HEADER, keep) == HEADER


def test_internal_paths_still_cut():
    keep = oi.requester_terms(REQ)
    out = oi.sanitize("Done. I changed src/app/billing.service.ts line 12 for you.", keep)
    assert "billing.service.ts" not in out and "line 12" not in out


def test_session_terms_from_messages():
    sess = {"messages": [{"role": "user", "text": REQ}]}
    assert "hello.py" in oi.session_terms(sess)


def test_plan_title_fallback_to_request_without_repos_line():
    t = ui.plan_title({"user_message": REQ}, {"intent": ""})
    assert t.startswith("Add a hello.py script") and "Repos:" not in t


def test_plan_title_short_and_never_empty():
    assert len(ui.plan_title({"user_message": REQ}, {"intent": "word " * 100})) <= 160
    assert ui.plan_title({"user_message": ""}, {}) == "your request"


def test_owner_card_header_is_the_request():
    spec = {"user_message": REQ, "analysis": {"intent": ""}}
    first = ui._format_owner_card(spec, [], {}).splitlines()[0]
    assert first == ("Here's my plan for: Add a hello.py script that prints Hello from squad-core with a unit test "
                     "and a short README section")


def test_step_post_no_spec_wording():
    keep = oi.requester_terms(REQ)
    title, body = spo.owner_parts("Add hello.py script printing Hello from squad-core", DESC, {}, keep)
    assert title.startswith("Add hello.py script")
    for w in ("requester", "exactly one such", "parallel version", "open change"):
        assert w not in body
    _, body2 = spo.owner_parts("Add hello.py script", DESC,
                               {"acceptance": "Running the hello script prints exactly: Hello from squad-core"}, keep)
    assert body2 == "Running the hello script prints exactly: Hello from squad-core"


def test_bare_decision_reply_gets_no_ack():
    assert so._is_orphan_approval_token("✅")
    assert so._is_orphan_approval_token("❌")
    assert not so._is_orphan_approval_token("📝 make the README shorter please")


def test_ack_skipped_for_bare_approval():
    class _Self:   # no wa_send / throttle: the method must return before touching them
        pass
    assert so.SpecOrchestrator._ack_reply_received(_Self(), {"phone": "p"}, "web", "c", "✅") is None


def test_sanitize_for_finds_the_session_of_the_recipient(monkeypatch):
    """web / CLI sends carry no session (live run #3: «Add a unit test for.»): the recipient's session is looked up."""
    import asyncio
    sess = {"tenant_id": "", "messages": [{"role": "user", "text": "Repos: sandbox\n\nAdd a goodbye.py script"}]}
    monkeypatch.setattr(oi, "_session_of", lambda r, c, i: sess if r == "usr_1" else None)
    t = "  2. 🧪 Add a unit test for goodbye.py"
    assert asyncio.run(oi.sanitize_for(t, None, recipient="usr_1", channel="web")) == t
    assert asyncio.run(oi.sanitize_for(t, None, recipient="other", channel="web")) == "  2. 🧪 Add a unit test."
