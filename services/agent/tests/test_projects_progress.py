"""Projects: progress updates to the A (initiatives/progress.py).

Live gap 2026-10-26 (ini_53834d68a0): after plan approval the A got nothing —
no "started", no PR link. Covered here:
* each event (started / PR opened with CI / CI done / merged + goal progress /
  skipped / failed / blocked) and its plain wording (en + ar);
* batching: steps started within 2 min travel in ONE message; the PR card is
  separate (Open PR + Project status); CI finishing edits the Slack card;
* dedupe: the same state never re-announces (restart / second tick / second
  flush), the claim is written before sending (at most once);
* first observation of a project with history is seeded silently;
* modes all|prs|gates|digest|off, C/I through the notification matrix,
  rate limit, flag gate; /project notify; the reusable status button.
"""
from __future__ import annotations

import asyncio
import types
from datetime import datetime, timezone

import pytest

from initiatives import progress

T, I = "tenant_x", "ini_p1"
A = {"id": "user_a", "name": "Alex", "role": "owner", "lang": "en", "tenant_id": T}


def _spec(i, status, *, spec_id=None, pr=None, title=None, repo="FunnelsBack"):
    return {"id": i, "status": status, "spec_id": spec_id, "pr_urls": pr or [],
            "title": title or f"Step {i}", "repo": repo}


def _tree(*specs, status="active"):
    return [{"id": 34, "epic_id": 18, "n": 1, "title": "Empty project runs", "status": status,
             "specs": list(specs)},
            {"id": 35, "epic_id": 18, "n": 2, "title": "Next", "status": "planned",
             "specs": [_spec(90, "planned")]}]


class World:
    """In-memory epic_events + the project, the people and the channels."""

    def __init__(self, monkeypatch, ms, *, people=None, charter=None, live=None, prs=None,
                 user_live=True, lang="en", seeded=True):
        self.ms, self.events, self.sent, self.edits = ms, [], [], []
        if seeded:   # a project observed since before these events (no history seed)
            self.events.append({"epic_id": 18, "kind": progress.EV_SEED,
                                "data_json": {"keys": []}})
        self.live, self.prs = live or {}, prs or {}
        self.ini = {"id": I, "name": "The funnels", "status": "executing",
                    "charter_json": {"kickoff": {"lang": lang}, **(charter or {})}}
        self.people = people or [(A, "A")]
        self.enqueued = []
        from initiatives import plan_store, store
        monkeypatch.setattr(plan_store, "tree", lambda t, i: self.ms)
        monkeypatch.setattr(plan_store, "epics_of", lambda t, i: [{"id": 18}])
        monkeypatch.setattr(plan_store, "event", lambda e, k, d: self.events.append(
            {"epic_id": e, "kind": k, "data_json": dict(d)}))
        monkeypatch.setattr(plan_store, "events_for", lambda ids, k: [
            e for e in self.events if e["kind"] == k and e["epic_id"] in set(ids)])
        monkeypatch.setattr(plan_store, "open_spec_questions", lambda t, i: {43})
        monkeypatch.setattr(store, "get", lambda t, i: self.ini)
        monkeypatch.setattr(progress, "recipients", lambda t, i: self.people)
        monkeypatch.setattr(progress, "live_prs", lambda ms: self.live)
        monkeypatch.setattr(progress, "pr_info", lambda url, http=None: self.prs.get(url, {}))
        monkeypatch.setattr(progress, "_lock", lambda i, h, release=False: True)
        monkeypatch.setattr(progress, "status_action", lambda *a, **k: "act123")
        monkeypatch.setattr(progress, "schedule_flush",
                            lambda t, i, delay_s=0: self.enqueued.append(delay_s))
        monkeypatch.setattr(progress.flag, "user_live", lambda t, u: user_live)

        async def _deliver(t, user, text, *, url="", aid="", lang="en", options=None):
            self.sent.append({"user": user["id"], "text": text, "url": url, "aid": aid,
                              "lang": lang})
            return {"channel": "slack", "chat_id": "D1", "ts": f"ts{len(self.sent)}"}
        monkeypatch.setattr(progress, "deliver", _deliver)

        async def _edit(t, card, text):
            self.edits.append({"card": card, "text": text})
            return True
        monkeypatch.setattr(progress, "_edit_card", _edit)

    def kinds(self, k):
        return [e["data_json"] for e in self.events if e["kind"] == k]

    def age_events(self, s):
        for e in self.events:
            if e["kind"] == progress.EV_EVENT:
                e["data_json"]["t"] -= s


def run(coro):
    return asyncio.run(coro)


def _observe(w, **kw):
    return run(progress.observe(T, I, **kw))


def _flush_now(w):
    w.age_events(progress.BATCH_S + 1)
    return run(progress.flush(T, I, min_age_s=progress.BATCH_S))


# ── detection (pure) ─────────────────────────────────────────────────────

def test_detect_started_needs_spec_id_and_numbers_steps():
    ms = _tree(_spec(41, "dispatched", spec_id="s41"), _spec(42, "dispatched"),
               _spec(43, "planned"))
    evs = progress.detect(ms)
    assert [e["key"] for e in evs] == ["start:41:s41"]
    assert (evs[0]["goal"], evs[0]["step"], evs[0]["steps"]) == (1, 1, 3)


def test_detect_pr_from_live_session_with_ci_and_final_ci_event():
    url = "https://github.com/Acme/funnelsfront/pull/1"
    ms = _tree(_spec(45, "dispatched", spec_id="s45"))
    evs = progress.detect(ms, live_prs={45: [url]},
                          prs={url: {"title": "Squad · skeleton", "sha": "abc", "ci": "passed"}})
    keys = [e["key"] for e in evs]
    assert keys == ["start:45:s45", f"pr:{url}", f"ci:{url}:abc:passed"]


def test_detect_skips_merged_or_closed_prs_and_merge_has_goal_progress():
    u1 = "https://github.com/o/r/pull/1"
    ms = _tree(_spec(41, "merged", pr=[u1]), _spec(42, "skipped"), _spec(43, "pr_open", pr=[u1]),
               _spec(44, "failed", spec_id="s44"))
    evs = progress.detect(ms, prs={u1: {"merged": True}})
    by = {e["kind"]: e for e in evs}
    assert by["merged"]["done"] == 2 and by["merged"]["steps"] == 4
    assert "pr_opened" not in by
    assert by["failed"]["key"] == "failed:44:s44"
    assert by["skipped"]["key"] == "skipped:42"


def test_detect_blocked_lines_only_for_the_current_goal():
    u = ["https://github.com/o/r/pull/%d" % i for i in (1, 2, 3)]
    ms = _tree(*[_spec(40 + i, "pr_open", pr=[u[i]]) for i in range(3)])
    evs = [e for e in progress.detect(ms, reason="prs_piling_up") if e["kind"] == "blocked"]
    assert len(evs) == 1 and evs[0]["count"] == 3 and evs[0]["key"] == "blocked:prs:34:40,41,42"
    ans = progress.detect(_tree(_spec(43, "planned")), reason="waiting_on_answers", held={43})
    assert ans[-1]["key"] == "blocked:answers:34:43"


@pytest.mark.parametrize("runs,combined,state", [
    ([], {}, "none"),
    ([{"status": "in_progress"}], {}, "running"),
    ([], {"state": "pending", "statuses": [{}]}, "running"),
    ([{"status": "completed", "conclusion": "success"}], {"state": "pending", "statuses": []},
     "passed"),
    ([{"status": "completed", "conclusion": "failure"}], {}, "failed"),
    ([], {"state": "failure", "statuses": [{}]}, "failed"),
    ([], {"state": "success", "statuses": [{}]}, "passed"),
])
def test_ci_state(runs, combined, state):
    assert progress.ci_state(runs, combined) == state


# ── wording ──────────────────────────────────────────────────────────────

def test_lines_are_plain_and_localized():
    ev = {"kind": "started", "title": "FunnelsBack project structure", "goal": 1, "step": 1,
          "steps": 6}
    assert progress.line(ev, "en") == \
        "▶️ Started: FunnelsBack project structure (goal 1, step 1/6)"
    assert "بلّشنا" in progress.line(ev, "ar")
    m = {**ev, "kind": "merged", "done": 2}
    assert progress.line(m, "en").endswith("Goal 1: 2/6 done")
    pr = {**ev, "kind": "pr_opened", "url": "https://github.com/o/r/pull/1", "repo": "FunnelsBack",
          "pr_title": "Squad · skeleton", "ci": "running"}
    # 2026-11-02 B3: never "ready for review" before CI passed
    assert progress.line(pr, "en") == ("🔀 PR opened as a draft — ⚠️ build not verified yet: "
                                       "Squad · skeleton — https://github.com/o/r/pull/1 "
                                       "(FunnelsBack, goal 1, step 1/6). CI: running ⏳")
    assert progress.line({**pr, "ci": "passed"}, "en").startswith("🔀 PR ready for review: ")
    f = progress.line({**ev, "kind": "failed"}, "en")
    assert "What you need to do" in f and "skip" in f
    b = progress.line({"kind": "blocked", "why": "prs", "goal": 1, "count": 3,
                       "urls": ["u1", "u2"]}, "en")
    assert "review and merge" in b and "• u1" in b


# ── observe + flush: batching, cards, dedupe ─────────────────────────────

def test_started_within_window_batch_into_one_message(monkeypatch):
    w = World(monkeypatch, _tree(_spec(41, "dispatched", spec_id="s41"),
                                 _spec(42, "planned"), _spec(45, "planned", repo="Front")))
    _observe(w)
    assert w.sent == [] and w.enqueued == [progress.BATCH_S]       # waits for the window
    w.ms[0]["specs"][2].update(status="dispatched", spec_id="s45")  # 1 min later
    _observe(w)
    assert w.sent == []
    res = _flush_now(w)
    assert res["sent"] == 1 and len(w.sent) == 1
    text = w.sent[0]["text"]
    assert text.splitlines()[0] == "📁 The funnels"
    assert "Started: Step 41 (goal 1, step 1/3)" in text and "Step 45 (goal 1, step 3/3)" in text


def test_no_duplicates_across_ticks_restarts_and_flushes(monkeypatch):
    w = World(monkeypatch, _tree(_spec(41, "dispatched", spec_id="s41")))
    _observe(w)
    _flush_now(w)
    for _ in range(3):           # later ticks, a restarted worker, a second job
        _observe(w)
        run(progress.flush(T, I))
    assert len(w.sent) == 1
    assert len(w.kinds(progress.EV_EVENT)) == 1
    assert len(w.kinds(progress.EV_CLAIM)) == 1


def test_claim_is_written_before_delivery(monkeypatch):
    w = World(monkeypatch, _tree(_spec(41, "dispatched", spec_id="s41")))
    _observe(w)
    order = []

    async def _boom(t, user, text, *, url="", aid="", lang="en"):
        order.append([e["kind"] for e in w.events].count(progress.EV_CLAIM))
        raise RuntimeError("slack down")
    monkeypatch.setattr(progress, "deliver", _boom)
    _flush_now(w)
    assert order == [1]                           # claimed first
    run(progress.flush(T, I))                     # never re-sent (no loop)
    assert order == [1]
    assert w.kinds(progress.EV_SENT)[0]["errors"]




def test_ci_result_is_a_follow_up_line_when_no_slack_card(monkeypatch):
    url = "https://github.com/o/r/pull/7"
    w = World(monkeypatch, _tree(_spec(41, "pr_open", pr=[url], spec_id="s41")),
              prs={url: {"title": "T", "sha": "z", "ci": "running"}})
    _observe(w)
    _flush_now(w)
    for c in w.kinds(progress.EV_SENT):
        for v in c["cards"].values():
            v["channel"] = "sms"   # a chat whose add-on cannot edit a posted card
    w.prs[url] = {"title": "T", "sha": "z", "ci": "failed"}
    _observe(w)
    _flush_now(w)
    assert w.edits == []
    assert "❌ CI failed: T (FunnelsBack PR #7)" in w.sent[-1]["text"]


def test_pr_and_final_ci_in_one_batch_is_one_card(monkeypatch):
    url = "https://github.com/o/r/pull/2"
    w = World(monkeypatch, _tree(_spec(41, "pr_open", pr=[url])),
              prs={url: {"title": "T", "sha": "s", "ci": "passed"}})
    _observe(w)
    _flush_now(w)
    assert len(w.sent) == 1 and "CI: passed" in w.sent[0]["text"]


def test_merge_sends_goal_progress(monkeypatch):
    w = World(monkeypatch, _tree(_spec(41, "pr_open", pr=["https://github.com/o/r/pull/1"]),
                                 _spec(42, "planned")),
              prs={"https://github.com/o/r/pull/1": {"title": "T", "sha": "s", "ci": "running"}})
    _observe(w)
    _flush_now(w)
    w.ms[0]["specs"][0]["status"] = "merged"
    _observe(w)
    _flush_now(w)
    assert "✅ Merged: Step 41 (goal 1, step 1/2)\nGoal 1: 1/2 done" in w.sent[-1]["text"]


def test_failed_and_blocked_tell_the_a_what_to_do(monkeypatch):
    w = World(monkeypatch, _tree(_spec(41, "failed", spec_id="s41"), _spec(43, "planned")))
    _observe(w, tick_out={"reason": "waiting_on_answers"})
    _flush_now(w)
    t = w.sent[0]["text"]
    assert "⚠️ Stopped: Step 41" in t and "⏸️ Waiting for your answer (goal 1): 1 step(s)" in t


def test_history_is_seeded_silently_once(monkeypatch):
    url = "https://github.com/o/r/pull/1"
    w = World(monkeypatch, _tree(_spec(41, "merged", pr=[url]),
                                 _spec(42, "dispatched", spec_id="s42")), seeded=False)
    out = _observe(w)
    assert out["seeded"] and w.sent == [] and w.kinds(progress.EV_EVENT) == []
    w.ms[0]["specs"].append(_spec(43, "dispatched", spec_id="s43"))
    _observe(w)
    _flush_now(w)
    assert len(w.sent) == 1 and "Step 43" in w.sent[0]["text"] and "Step 42" not in \
        w.sent[0]["text"]


def test_catch_up_leaves_ci_result_to_follow(monkeypatch):
    url = "https://github.com/o/r/pull/1"
    w = World(monkeypatch, _tree(_spec(45, "dispatched", spec_id="s45")), live={45: [url]},
              prs={url: {"title": "T", "sha": "s", "ci": "passed"}}, seeded=False)
    w.events.append({"epic_id": 18, "kind": progress.EV_CATCHUP, "data_json": {"t": 1}})
    w.ms[0]["specs"].insert(0, _spec(41, "merged", pr=["https://github.com/o/r/pull/9"]))
    _observe(w)                                       # seed (history)
    _observe(w)
    _flush_now(w)
    assert len(w.sent) == 1 and "CI passed" in w.sent[0]["text"]


def test_fresh_project_is_not_seeded(monkeypatch):
    w = World(monkeypatch, _tree(_spec(41, "dispatched", spec_id="s41")), seeded=False)
    out = _observe(w)
    assert not out["seeded"] and len(w.kinds(progress.EV_EVENT)) == 1


# ── modes, matrix, rate limit, flag ──────────────────────────────────────

@pytest.mark.parametrize("mode,kind,ok", [
    ("all", "started", True), ("prs", "started", False), ("prs", "pr_opened", True),
    ("prs", "merged", True), ("gates", "merged", False), ("gates", "failed", True),
    ("digest", "failed", False), ("off", "blocked", False), ("weird", "started", True),
])
def test_wants_modes_for_the_a(mode, kind, ok):
    assert progress.wants(mode, "A", "owner", kind) is ok


def test_c_and_i_follow_the_notification_matrix():
    assert progress.wants("all", "I", "reviewer", "pr_opened")
    assert not progress.wants("all", "I", "reviewer", "started")
    assert progress.wants("all", "I", "tech_support", "merged")
    assert not progress.wants("all", "I", "tech_support", "pr_opened")
    assert progress.wants("all", "C", "super_admin", "started")


def test_mute_and_prs_mode_per_person(monkeypatch):
    b = {"id": "user_b", "name": "B", "role": "super_admin", "lang": "en"}
    w = World(monkeypatch, _tree(_spec(41, "dispatched", spec_id="s41")),
              people=[(A, "A"), (b, "C")],
              charter={"progress_notify": {"user_a": "off", "user_b": "all"}})
    _observe(w)
    _flush_now(w)
    assert [s["user"] for s in w.sent] == ["user_b"]


def test_rate_limit_folds_into_next_batch(monkeypatch):
    w = World(monkeypatch, _tree(_spec(41, "dispatched", spec_id="s41")))
    import time as _time
    w.events.append({"epic_id": 18, "kind": progress.EV_SENT, "data_json": {
        "user_id": "user_a", "messages": progress.RATE_PER_HOUR, "t": _time.time(), "keys": []}})
    _observe(w)
    res = _flush_now(w)
    assert res.get("skipped") == "rate_limited" and w.sent == []
    assert w.kinds(progress.EV_CLAIM) == []          # still pending


def test_not_live_user_gets_nothing(monkeypatch):
    w = World(monkeypatch, _tree(_spec(41, "dispatched", spec_id="s41")), user_live=False)
    _observe(w)
    _flush_now(w)
    assert w.sent == []


def test_arabic_project_language(monkeypatch):
    a = {**A, "lang": "en"}
    w = World(monkeypatch, _tree(_spec(41, "dispatched", spec_id="s41")), people=[(a, "A")],
              lang="ar")
    _observe(w)
    _flush_now(w)
    assert "بلّشنا" in w.sent[0]["text"]


def test_daily_digest_once_per_day(monkeypatch):
    w = World(monkeypatch, _tree(_spec(41, "pr_open", pr=["https://github.com/o/r/pull/1"])),
              charter={"progress_notify": {"user_a": "digest"}})
    now = datetime(2026, 10, 27, 9, 0, tzinfo=timezone.utc)
    assert run(progress.maybe_digest(T, I, now=now)) == 1
    assert run(progress.maybe_digest(T, I, now=now)) == 0
    assert w.sent[0]["text"].startswith("🗞️ Daily update: The funnels")
    assert "Waiting for your review" in w.sent[0]["text"]
    early = datetime(2026, 10, 28, 7, 0, tzinfo=timezone.utc)
    assert run(progress.maybe_digest(T, I, now=early)) == 0


def test_digest_mode_gets_no_live_lines(monkeypatch):
    w = World(monkeypatch, _tree(_spec(41, "dispatched", spec_id="s41")),
              charter={"progress_notify": {"user_a": "digest"}})
    _observe(w, send=False)
    _flush_now(w)
    assert w.sent == []


# ── job, cards, command ──────────────────────────────────────────────────

def test_job_reschedules_while_batching(monkeypatch):
    w = World(monkeypatch, _tree(_spec(41, "dispatched", spec_id="s41")))
    monkeypatch.setattr(progress.flag, "is_active", lambda t: True)
    _observe(w, send=False)
    w.enqueued.clear()
    run(progress.run({"id": "j", "payload": {"tenant_id": T, "initiative_id": I}},
                     types.SimpleNamespace(payload=None)))
    assert w.sent == [] and w.enqueued == [progress.BATCH_S / 2]
    w.age_events(progress.BATCH_S)
    run(progress.run({"id": "j", "payload": {"tenant_id": T, "initiative_id": I}},
                     types.SimpleNamespace(payload=None)))
    assert len(w.sent) == 1




def test_execution_run_calls_observe_under_the_lock(monkeypatch):
    from initiatives import execution
    order = []
    monkeypatch.setattr(execution, "_still_executing", lambda t, i: True)
    monkeypatch.setattr(execution, "schedule_tick", lambda *a, **k: None)
    monkeypatch.setattr(execution, "_tick_lock", lambda i, h, release=False: order.append(
        "release" if release else "lock") or True)
    monkeypatch.setattr(execution, "dispatch_mode", lambda t: "dry_run")

    async def _tick(t, i, orch=None):
        order.append("tick")
        return {"action": "advanced", "reason": "ok"}
    monkeypatch.setattr(execution, "tick", _tick)

    async def _obs(t, i, tick_out=None, send=True):
        order.append(("observe", tick_out.get("reason")))
        return {}
    monkeypatch.setattr(progress, "observe", _obs)
    run(execution.run({"id": "j", "payload": {"tenant_id": T, "initiative_id": I}},
                      types.SimpleNamespace(payload=None)))
    assert order == ["lock", "tick", ("observe", "ok"), "release"]


def test_notify_command_sets_own_mode(monkeypatch):
    from commands.handlers import project as P
    from commands.handlers import project_notify as PN
    saved = {}
    ini = {"id": I, "name": "The funnels", "charter_json": {}}
    monkeypatch.setattr(P, "_ini_or_404", lambda ctx, ref: ini)
    from initiatives import store
    monkeypatch.setattr(store, "save_charter_key",
                        lambda t, i, k, v: saved.update({k: v}))
    ctx = types.SimpleNamespace(tenant_id=T)
    r = run(PN.notify_cmd(ctx, A, f"{I} prs", "en"))
    assert saved == {"progress_notify": {"user_a": "prs"}} and "prs" in r.text
    r = run(PN.notify_cmd(ctx, A, f"{I} loud", "en"))
    assert "Choose one" in r.text
    r = run(PN.notify_cmd(ctx, A, I, "en"))
    assert "Updates for 'The funnels': all" in r.text
    assert PN.parse_mode("mute") == "off" and PN.parse_mode("daily") == "digest"
    assert "notify" in P._HANDLERS and "notify" in P._REF_SUBS
    assert "/project notify" in P.USAGE_EN and "/project notify" in P.USAGE_AR


def test_charter_key_allowed():
    import inspect

    from initiatives import store
    assert "progress_notify" in inspect.getsource(store.save_charter_key)


def test_progress_ui_card_is_reusable(monkeypatch):
    from chat import repo, ui
    from initiatives import flag, store
    a = {"id": "act1", "tenant_id": T, "kind": "progress", "actor_user_id": "user_a",
         "state": "open", "options_json": progress.STATUS_OPTIONS,
         "subject_json": {"lang": "en", "ui": {"iid": I}, "origin": {}}}
    monkeypatch.setattr(store, "get_user", lambda u, t: A)
    monkeypatch.setattr(store, "get", lambda t, i: {"id": I, "name": "The funnels"})
    monkeypatch.setattr(flag, "user_live", lambda t, u: True)
    claimed = []
    monkeypatch.setattr(repo, "claim", lambda *a, **k: claimed.append(1))

    async def _op(here, user, ini, op, rest="", verb=""):
        return f"status of {ini['id']}"
    monkeypatch.setattr(ui, "run_op", _op)
    for _ in range(2):
        r = run(ui.click(tenant_id=T, user_id="user_a", a=a, key="status", channel="slack",
                         chat_id="D1"))
        assert r.ok and r.reply == f"status of {I}"
    assert claimed == []
    other = run(ui.click(tenant_id=T, user_id="user_z", a=a, key="status", channel="slack"))
    assert not other.ok
