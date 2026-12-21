"""test_project_merge_notify — EVERY merged project PR reaches the owner (2026-10-27).

Live gap (synthetic data here): after the merge-sync fix the owner still
"sometimes" heard nothing after merging. funnelsback#8 was merged 20:28:53
while its project step was still 'executing' (the PR card goes out as soon as
the PR exists; the spec session was still wrapping up). The webhook arrived
2 s later but only 'pr_open' steps were matched → no flip, no notice, until
a status read flipped it 3.5 min later. Also: a paused project's merge kick
returned at once (never announced), a failed Slack post was claimed and lost
(no retry, no Ops item), the PR card never showed the merge, and a busy hour
(rate limit) or a busy flush lock held the merged line back.

Now: one durable merge-notice job per merged PR (in flight / multi-PR /
pr_open / paused) → the merged line + the PR card edited to "✅ تدمج"
within seconds; undelivered → released + retried → dead-letter (Ops
Attention); the step's own merged line never repeats it.
"""
from __future__ import annotations

import asyncio
import time

import pytest

from addons.slack import approver as slack_api
from initiatives import execution, merge_sync, plan_store, progress
from tests.test_projects_progress import World, _spec, _tree

T, I = "tenant_x", "ini_p1"
U8 = "https://github.com/Acme/funnelsback/pull/8"
U9 = "https://github.com/Acme/funnelsfront/pull/9"


def run(coro):
    return asyncio.run(coro)


# ── webhook → which steps + one notify job per PR ─────────────────────────

class _DB:
    """fetch_all answers the pr_open query (pr_urls ILIKE) and the in-flight
    query (milestones join) from two row sets."""

    def __init__(self, open_rows=(), inflight_rows=(), rowcount=1):
        self.open_rows, self.inflight_rows = list(open_rows), list(inflight_rows)
        self.rowcount, self.sql = rowcount, []

    def fetch_all(self, sql, params=None):
        self.sql.append((sql, params))
        rows = self.inflight_rows if "JOIN milestones" in sql else self.open_rows
        return [dict(r) for r in rows]

    def execute(self, sql, params=None):
        self.sql.append((sql, params))
        return self.rowcount


def _hook_env(monkeypatch, db, gh=None):
    from initiatives import timestamps
    from job_queue import durable as dq
    from v2.epics import merge_watch
    monkeypatch.setattr(merge_sync, "_db", lambda: db)
    monkeypatch.setattr(merge_watch, "spec_merge_status", lambda urls, **k: {
        "all_merged": all((gh or {}).get(merge_watch.parse_pr_url(u)[1]) for u in urls)})
    monkeypatch.setattr(timestamps, "stamp_merged_for_spec", lambda sid: 1)
    monkeypatch.setattr(plan_store, "event", lambda *a: None)
    kicks, jobs = [], []
    monkeypatch.setattr(execution, "schedule_tick",
                        lambda t, i, **k: kicks.append(k.get("kick")) or {"id": "k"})
    monkeypatch.setattr(dq, "enqueue", lambda jt, payload, **k: jobs.append((jt, payload, k))
                        or {"id": "j"})
    return kicks, jobs


def _row(es_id, urls, status="pr_open", **kw):
    return {"id": es_id, "epic_id": 27, "spec_id": f"spec_{es_id}", "pr_urls": urls,
            "status": status, "tenant_id": T, "initiative_id": I, **kw}


def test_pr_merged_while_its_step_is_still_executing_is_notified(monkeypatch):
    """The 20:28 funnelsback#8 case: step 55 'executing', pr_urls empty."""
    db = _DB(inflight_rows=[_row(55, [], "executing", hit=U8),
                            _row(56, [], "executing", hit=U8 + "0")])   # #80: not ours
    kicks, jobs = _hook_env(monkeypatch, db)
    out = merge_sync.on_merged(U8, source="github_app")
    assert out["steps"] == [] and out["notify"] == [55]
    assert kicks == ["inflight:55"]                   # the tick captures + flips it
    assert [p["epic_spec"] for _, p, _ in jobs] == [55]
    jt, p, k = jobs[0]
    assert jt == merge_sync.JOB_NOTIFY and p["pr_url"] == U8 and p["at"] > 0
    assert k["idempotency_key"] == "initiative.merge_notify:acme/funnelsback#8:55"
    assert k["max_attempts"] == merge_sync.NOTIFY_ATTEMPTS and k["delay_s"] == 0
    assert not [s for s, _ in db.sql if s.startswith("UPDATE")]   # no flip while running


def test_pr_open_step_flips_and_is_notified_once_per_pr(monkeypatch):
    db = _DB(open_rows=[_row(54, ["https://github.com/Acme/funnelsback/pull/7"])])
    kicks, jobs = _hook_env(monkeypatch, db)
    out = merge_sync.on_merged("https://github.com/acme/FUNNELSBACK/pull/7")
    assert out["steps"] == [54] and kicks == ["merge:54"] and len(jobs) == 1
    # the repo webhook AND the App webhook (or a redelivery) → the same job key
    merge_sync.on_merged("https://github.com/Acme/funnelsback/pull/7")
    assert jobs[0][2]["idempotency_key"] == jobs[-1][2]["idempotency_key"]


def test_multi_pr_step_waiting_for_its_sibling_still_notifies_this_pr(monkeypatch):
    db = _DB(open_rows=[_row(49, [U8, U9])])
    kicks, jobs = _hook_env(monkeypatch, db, gh={9: False})
    out = merge_sync.on_merged(U8)
    assert out["steps"] == [] and kicks == [] and out["notify"] == [49]


def test_a_project_pr_no_step_owns_is_still_notified(monkeypatch):
    """A repair / follow-up spec attached to the project opened the PR."""
    class _DB2(_DB):
        def fetch_all(self, sql, params=None):
            self.sql.append((sql, params))
            if "FROM specs sp" in sql:
                return [{"tenant_id": T, "initiative_id": I, "hit": U8},
                        {"tenant_id": T, "initiative_id": I, "hit": U8}]
            return []
    db = _DB2()
    kicks, jobs = _hook_env(monkeypatch, db)
    out = merge_sync.on_merged(U8)
    assert out["notify"] == [] and out["notify_unmapped"] == [I] and kicks == []
    assert [(p["initiative_id"], p["epic_spec"]) for _, p, _ in jobs] == [(I, 0)]


def test_unmapped_merge_line(monkeypatch):
    w = NotifyWorld(monkeypatch, _tree(_spec(55, "merged", pr=[U9], spec_id="s55")), lang="ar")
    assert _announce(w, 0, U8)["notified"]
    assert w.sent[0]["text"].endswith("✅ اندمج: PR #8 (funnelsback)")


def test_inflight_lookup_never_duplicates_a_pr_open_match(monkeypatch):
    db = _DB(open_rows=[_row(54, [U8])], inflight_rows=[_row(54, [U8], "executing", hit=U8)])
    _hook_env(monkeypatch, db)
    assert [r["id"] for r in merge_sync.specs_for_pr(U8)] == [54]


def test_capture_inflight_only_when_the_spec_has_finished(monkeypatch):
    from v2 import spec as v2spec
    from v2.epics import driver
    db = _DB()
    _hook_env(monkeypatch, db, gh={8: True})
    monkeypatch.setattr(driver, "pr_urls_from_spec", lambda sid: [U8])
    from initiatives import step_bounds  # phase 5: its bounds were checked (merge gate)
    monkeypatch.setattr(step_bounds, "merge_allowed", lambda es: True)
    state = {"s": "executing"}
    monkeypatch.setattr(v2spec, "get_spec", lambda sid: {"state": state["s"]})
    es = _row(55, [], "executing")
    assert merge_sync.capture_inflight(es) is False and db.sql == []
    state["s"] = "completed"
    assert merge_sync.capture_inflight(es) is True
    ups = [p for s, p in db.sql if s.startswith("UPDATE epic_specs SET status = 'pr_open'")]
    assert ups and ups[0][1:] == (55, ["dispatched", "executing"])     # CAS from in flight
    assert es["status"] == "merged" and es["pr_urls"] == [U8]


def test_a_merged_step_never_moves_back_to_pr_open(monkeypatch):
    import db as real_db
    from v2.epics import orchestrator as eo
    seen = []

    class _Cur:
        def execute(self, sql, vals):
            seen.append(sql)

    class _Ctx:
        def __enter__(self):
            return _Cur()

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(real_db, "get_cursor", lambda *a, **k: _Ctx())
    eo._update_spec(55, status="pr_open", pr_urls=[U8])
    eo._update_spec(55, status="merged")
    assert "status NOT IN ('merged', 'skipped')" in seen[0]
    assert "NOT IN" not in seen[1]


# ── the job: the line + the card, now, with retries ──────────────────────

class NotifyWorld(World):
    def __init__(self, monkeypatch, ms, **kw):
        super().__init__(monkeypatch, ms, **kw)
        self.card_edits, self.edit_result, self.fail_sends = [], "ok", 0
        self.flips = []

        async def _edit_merged(t, ini, card, lang):
            self.card_edits.append({"card": card, "lang": lang})
            return self.edit_result
        monkeypatch.setattr(progress, "edit_card_merged", _edit_merged)
        orig = progress.deliver

        async def _deliver(t, user, text, *, url="", aid="", lang="en"):
            if self.fail_sends:
                self.fail_sends -= 1
                raise RuntimeError("approver unreachable: slack: ratelimited")
            return await orig(t, user, text, url=url, aid=aid, lang=lang)
        monkeypatch.setattr(progress, "deliver", _deliver)

        def _capture(es, tenant_id="", http=None):
            es.update(status="merged", pr_urls=[U8])
            self.flips.append(("capture", es["id"]))
            return True

        def _mark(es, source="", merged_urls=(), tenant_id="", http=None):
            if len(es.get("pr_urls") or []) > 1:
                return False                       # the sibling is still open
            es["status"] = "merged"
            self.flips.append(("mark", es["id"]))
            return True
        monkeypatch.setattr(merge_sync, "capture_inflight", _capture)
        monkeypatch.setattr(merge_sync, "mark_merged", _mark)
        monkeypatch.setattr(merge_sync, "kick", lambda t, i, why="": self.flips.append(why))

    def card_for(self, url, ts="ts_card", channel="slack"):
        self.events.append({"epic_id": 18, "kind": progress.EV_SENT, "data_json": {
            "user_id": "user_a", "keys": [f"pr:{url}"], "t": time.time() - 600, "messages": 1,
            "cards": {url: {"channel": channel, "chat_id": "D1", "ts": ts, "url": url,
                            "aid": "act1", "lang": "ar",
                            "base": "🔀 في PR جاهز للمراجعة: Step 55"}}}})


def _announce(w, es_id, url, **kw):
    return run(progress.announce_pr_merged(T, I, es_id, url, at=time.time() - 3, **kw))


def test_inflight_merge_line_in_arabic_and_card_edited_at_once(monkeypatch):
    w = NotifyWorld(monkeypatch, _tree(_spec(54, "merged", pr=[U9]),
                                       _spec(55, "executing", spec_id="s55"),
                                       _spec(56, "planned")), lang="ar")
    w.card_for(U8)
    t0 = time.time()
    out = _announce(w, 55, U8)
    assert out["notified"] and out["flipped"] and time.time() - t0 < 5
    assert w.flips == [("capture", 55), "merge:55"]
    assert len(w.sent) == 1
    text = w.sent[0]["text"]
    assert "✅ اندمج: Step 55 — PR #8 (FunnelsBack) (الهدف 1، الخطوة 2/3)" in text
    assert "الهدف 1: خلص 2/3" in text
    assert [e["card"]["ts"] for e in w.card_edits] == ["ts_card"]
    sent = w.kinds(progress.EV_SENT)[-1]
    assert sent["keys"] == [f"merged_pr:{U8}"] and sent["merged_cards"] == {U8: "ok"}
    assert sent["channel"] == "slack"


def test_a_paused_project_still_hears_the_merge(monkeypatch):
    w = NotifyWorld(monkeypatch, _tree(_spec(55, "pr_open", pr=[U8], spec_id="s55")))
    w.ini["status"] = "paused"
    out = _announce(w, 55, U8)
    assert out["notified"] and "✅ Merged: Step 55 — PR #8" in w.sent[0]["text"]


def test_multi_pr_step_says_another_pr_is_left(monkeypatch):
    w = NotifyWorld(monkeypatch, _tree(_spec(49, "pr_open", pr=[U8, U9], spec_id="s49")))
    _announce(w, 49, U8)
    assert "This step still has another PR to merge." in w.sent[0]["text"]
    assert "Goal 1" not in w.sent[0]["text"]


def test_the_step_line_never_repeats_the_pr_line(monkeypatch):
    w = NotifyWorld(monkeypatch, _tree(_spec(55, "pr_open", pr=[U8], spec_id="s55"),
                                       _spec(56, "planned")))
    _announce(w, 55, U8)
    assert len(w.sent) == 1
    # the tick sees the merged step a moment later → recorded, folded, silent
    run(progress.observe(T, I))
    run(progress.flush(T, I, min_age_s=0))
    assert len(w.sent) == 1
    assert any(s.get("folded") and s["keys"] == ["merged:55"]
               for s in w.kinds(progress.EV_SENT))


def test_step_line_and_pr_line_in_one_batch_send_one_line():
    evs = [{"key": "merged:55", "kind": "merged", "es": 55, "urls": [U8]},
           {"key": f"merged_pr:{U8}", "kind": "pr_merged", "es": 55, "url": U8}]
    out, silent = progress.fold_merges(evs, set())
    assert [e["key"] for e in out] == ["merged:55"] and silent == [f"merged_pr:{U8}"]
    out, silent = progress.fold_merges(evs[1:], {"merged:55"})
    assert out == [] and silent == [f"merged_pr:{U8}"]
    out, silent = progress.fold_merges(evs[:1], {f"merged_pr:{U8}"})
    assert out == [] and silent == ["merged:55"]


def test_undelivered_merge_line_is_retried_then_dead_letters(monkeypatch):
    w = NotifyWorld(monkeypatch, _tree(_spec(55, "pr_open", pr=[U8], spec_id="s55")))
    w.fail_sends = 1
    with pytest.raises(progress.MergeUndelivered):
        _announce(w, 55, U8)
    assert w.sent == []
    rel = [c for c in w.kinds(progress.EV_CLAIM) if c.get("release")]
    assert rel and rel[0]["release"] == [f"merged_pr:{U8}"]
    _announce(w, 55, U8)                               # the durable retry
    assert len(w.sent) == 1 and "✅ Merged: Step 55" in w.sent[0]["text"]
    # Slack down for good: bounded releases, every attempt still raises (→ dead → Ops)
    w2 = NotifyWorld(monkeypatch, _tree(_spec(55, "pr_open", pr=[U8], spec_id="s55")))
    w2.fail_sends = 99
    for _ in range(progress.MAX_RELEASES + 1):
        with pytest.raises(progress.MergeUndelivered):
            _announce(w2, 55, U8)
    rels = [c for c in w2.kinds(progress.EV_CLAIM) if c.get("release")]
    assert len(rels) == progress.MAX_RELEASES
    with pytest.raises(progress.MergeUndelivered):   # claimed for good: still not "notified"
        _announce(w2, 55, U8)


def test_failed_card_edit_is_retried_by_the_job(monkeypatch):
    w = NotifyWorld(monkeypatch, _tree(_spec(55, "pr_open", pr=[U8], spec_id="s55")))
    w.card_for(U8)
    w.edit_result = "retry"
    with pytest.raises(progress.MergeUndelivered):
        _announce(w, 55, U8)
    assert len(w.sent) == 1                            # the line went out
    w.edit_result = "ok"
    out = _announce(w, 55, U8)                         # retry: only the card again
    assert out["notified"] and len(w.sent) == 1 and len(w.card_edits) == 3
    w3 = NotifyWorld(monkeypatch, _tree(_spec(55, "pr_open", pr=[U8], spec_id="s55")))
    w3.card_for(U8)
    w3.edit_result = "gone"                            # a deleted card is not retried
    assert _announce(w3, 55, U8)["notified"]


def test_a_busy_hour_never_holds_a_merge_back(monkeypatch):
    w = NotifyWorld(monkeypatch, _tree(_spec(55, "pr_open", pr=[U8], spec_id="s55")))
    w.events.append({"epic_id": 18, "kind": progress.EV_SENT, "data_json": {
        "user_id": "user_a", "messages": progress.RATE_PER_HOUR, "t": time.time(), "keys": []}})
    assert _announce(w, 55, U8)["notified"] and len(w.sent) == 1


def test_a_busy_flush_lock_is_waited_for_then_retried(monkeypatch):
    w = NotifyWorld(monkeypatch, _tree(_spec(55, "pr_open", pr=[U8], spec_id="s55")))
    state = {"n": 0}

    def _lock(i, h, release=False):
        if release:
            return True
        state["n"] += 1
        return state["n"] > 2
    monkeypatch.setattr(progress, "_lock", _lock)

    async def _nosleep(s):
        return None
    monkeypatch.setattr(progress.asyncio, "sleep", _nosleep)
    assert _announce(w, 55, U8)["notified"] and len(w.sent) == 1
    monkeypatch.setattr(progress, "_lock", lambda i, h, release=False: release)
    with pytest.raises(progress.MergeUndelivered):
        _announce(w, 55, U8, lock_waits=2)


def test_muted_archived_or_ended_projects_are_respected(monkeypatch):
    w = NotifyWorld(monkeypatch, _tree(_spec(55, "pr_open", pr=[U8], spec_id="s55")),
                    charter={progress.CHARTER_KEY: {"user_a": "off"}})
    assert _announce(w, 55, U8)["notified"] and w.sent == []
    w2 = NotifyWorld(monkeypatch, _tree(_spec(55, "pr_open", pr=[U8], spec_id="s55")))
    w2.ini["archived_at"] = "2026-10-27"
    assert _announce(w2, 55, U8)["skipped"] == "archived" and w2.sent == []
    w3 = NotifyWorld(monkeypatch, _tree(_spec(55, "pr_open", pr=[U8], spec_id="s55")))
    w3.ini["status"] = "cancelled"
    assert _announce(w3, 0, U8)["skipped"] == "ended" and w3.sent == []


def test_observe_reschedules_a_merge_flush_that_hit_the_lock(monkeypatch):
    w = World(monkeypatch, _tree(_spec(55, "merged", pr=[U8], spec_id="s55")))
    got = []
    monkeypatch.setattr(progress, "_lock", lambda i, h, release=False: release)
    monkeypatch.setattr(progress, "schedule_flush",
                        lambda t, i, delay_s=0, now=False: got.append((delay_s, now)))
    run(progress.observe(T, I))
    assert got == [(5, True)] and w.sent == []


def test_flush_job_with_now_skips_the_batch_window(monkeypatch):
    seen = []

    async def flush(t, i, min_age_s=0, now=None, add=None):
        seen.append(min_age_s)
        return {}
    monkeypatch.setattr(progress, "flush", flush)
    monkeypatch.setattr(progress.flag, "is_active", lambda t: True)

    class _C:
        payload = {"tenant_id": T, "initiative_id": I, "now": True}
    run(progress.run({"id": "j"}, _C()))
    assert seen == [0]


def test_merge_notify_job_entry_and_registration(monkeypatch):
    from job_queue import durable_handlers
    assert callable(durable_handlers.initiative_merge_notify)
    got = []

    async def announce(t, i, es, url, at=0.0):
        got.append((t, i, es, url))
        return {"notified": True}
    monkeypatch.setattr(progress, "announce_pr_merged", announce)
    monkeypatch.setattr(progress.flag, "is_active", lambda t: True)

    class _C:
        payload = {"tenant_id": T, "initiative_id": I, "epic_spec": 55, "pr_url": U8, "at": 1}
    run(durable_handlers.initiative_merge_notify({"id": "j"}, _C()))
    assert got == [(T, I, 55, U8)]


# ── the PR card edit itself (Slack / Telegram) ───────────────────────────

def _slack(monkeypatch, answers):
    from v2 import approver_delivery
    calls = []

    async def tok(t):
        return "xoxb-test"

    async def slack(token, method, body=None, params=None):
        calls.append((method, dict(body or {})))
        return answers.pop(0)
    monkeypatch.setattr(slack_api, "tenant_slack_token", tok)
    monkeypatch.setattr(slack_api, "_slack", slack)
    return calls


CARD = {"channel": "slack", "chat_id": "D1", "ts": "1.2", "url": U8, "aid": "act1",
        "lang": "ar", "base": "🔀 في PR جاهز للمراجعة: Step 55"}
INI = {"id": I, "name": "Funnels"}








def test_merged_wording_ar_and_en():
    ev = {"kind": "pr_merged", "title": "Funnel type", "url": U8, "repo": "FunnelsBack",
          "goal": 1, "step": 2, "steps": 4, "done": 2, "step_done": True}
    ar = progress.line(ev, "ar")
    assert ar.startswith("✅ اندمج: Funnel type — PR #8 (FunnelsBack)")
    assert "الهدف 1: خلص 2/4" in ar
    assert progress.line(ev, "en").startswith("✅ Merged: Funnel type — PR #8")
    assert progress.merged_card_label("ar") == "✅ تدمج"
    assert progress.merged_card_label("en") == "✅ Merged"


# ── the kicked tick flips a step its spec just finished ──────────────────

class _JobCtx:
    def __init__(self, payload):
        self.payload = payload


def test_inflight_kick_announces_and_flips_after_the_tick(monkeypatch):
    calls = []
    monkeypatch.setattr(execution, "_still_executing", lambda t, i: True)
    monkeypatch.setattr(execution, "_tick_lock", lambda i, h, release=False: True)
    monkeypatch.setattr(execution, "dispatch_mode", lambda t: "off")
    monkeypatch.setattr(execution, "schedule_tick",
                        lambda t, i, **k: calls.append(("sched", k.get("key"))))

    async def announce(t, i):
        calls.append(("announce",))
        return {}

    async def tick(t, i, orch=None):
        calls.append(("tick",))
        return {"action": "advanced"}

    async def observe(t, i, tick_out=None):
        calls.append(("observe",))
        return {}
    monkeypatch.setattr(execution, "announce_merges", announce)
    monkeypatch.setattr(execution, "tick", tick)
    monkeypatch.setattr(progress, "observe", observe)
    monkeypatch.setattr(merge_sync, "reconcile",
                        lambda t, i, **k: calls.append(("reconcile", k["source"])) or [55])
    run(execution.run({"id": "j"}, _JobCtx({"tenant_id": T, "initiative_id": I,
                                            "kick": "inflight:55"})))
    assert calls == [("announce",), ("tick",), ("reconcile", "kick"),
                     ("sched", "kick:merge:55:after"), ("observe",)]


# ── merges the webhook never reported (deploy restart) ───────────────────

def test_a_polled_merge_is_notified_like_a_webhook_merge(monkeypatch):
    """funnelsback#9 merged 20:55:22 during a deploy restart: no webhook, the
    poll flipped the step — the owner's notice + card edit still go out."""
    db = _DB()
    kicks, jobs = _hook_env(monkeypatch, db, gh={9: True})
    ms = [{"id": 1, "specs": [_row(56, ["https://github.com/Acme/funnelsback/pull/9"])]}]
    assert merge_sync.reconcile(T, I, milestones=ms, source="tick", kick_tick=False) == [56]
    assert [(p["epic_spec"], p["source"]) for _, p, _ in jobs] == [(56, "tick")]
    assert jobs[0][2]["idempotency_key"] == "initiative.merge_notify:acme/funnelsback#9:56"


def test_boot_sweep_covers_executing_and_paused_projects(monkeypatch):
    from initiatives import flag, store
    monkeypatch.setattr(store, "list_with_open_steps", lambda: [
        {"id": "ini_a", "tenant_id": T, "status": "executing"},
        {"id": "ini_b", "tenant_id": T, "status": "paused"},
        {"id": "ini_c", "tenant_id": "tenant_off", "status": "executing"}])
    monkeypatch.setattr(flag, "is_active", lambda t: t == T)
    seen = []
    monkeypatch.setattr(merge_sync, "reconcile",
                        lambda t, i, **k: seen.append((i, k["source"], k["kick_tick"])) or [1])
    out = merge_sync.sweep()
    assert out == {"projects": 2, "flipped": 2}
    assert seen == [("ini_a", "sweep", True), ("ini_b", "sweep", False)]


def test_worker_boot_schedules_one_sweep(monkeypatch):
    from job_queue import durable as dq
    from job_queue import durable_runner
    got = []
    monkeypatch.setattr(dq, "enqueue", lambda jt, payload, **k: got.append((jt, k)) or {})
    merge_sync.schedule_sweep()
    assert got[0][0] == "initiative.merge_sweep" and got[0][1]["delay_s"] == 15
    assert got[0][1]["idempotency_key"].startswith("initiative.merge_sweep:")
    calls = []
    monkeypatch.setattr(durable_runner, "start_runner", lambda: object())
    monkeypatch.setattr(dq, "executes", lambda: True)
    monkeypatch.setattr(merge_sync, "schedule_sweep", lambda **k: calls.append(1))
    durable_runner.start_runner_safely()
    assert calls == [1]
    monkeypatch.setattr(durable_runner, "start_runner", lambda: None)
    durable_runner.start_runner_safely()
    assert calls == [1]
    from job_queue import durable_handlers
    assert callable(durable_handlers.initiative_merge_sweep)
