"""test_project_merge_sync — a merged PR moves its project NOW (2026-10-27).

Regression (synthetic data): the owner merged a project PR; GitHub's webhook
stamped specs.merged_at within a second, but the project step stayed
'pr_open' until the next 5-minute tick, the status said "PR waiting for
merge", and the "✅ Merged" card came 8 minutes later. Now: the webhook marks
the step merged + kicks an immediate tick; the tick polls every open PR of
the project; status reads poll (throttled) and never list a merged PR as a
blocker; merged progress lines flush at once.
"""
import asyncio
from datetime import datetime, timezone

from initiatives import execution, merge_sync, plan_store, progress, timeline

T, I = "tenant_x", "ini_x"
U = "https://github.com/Org/Back/pull/{}"


class _DB:
    def __init__(self, rows=(), rowcount=1):
        self.rows = list(rows)
        self.rowcount = rowcount
        self.sql = []

    def fetch_all(self, sql, params=None):
        self.sql.append((sql, params))
        return [dict(r) for r in self.rows]

    def execute(self, sql, params=None):
        self.sql.append((sql, params))
        return self.rowcount


def _env(monkeypatch, db, gh=None):
    """gh: {pr number: merged bool} — the fake GitHub."""
    from v2.epics import merge_watch
    calls = []

    def status(urls, tenant_id="", http=None, token=""):
        calls.append(list(urls))
        ok = [bool((gh or {}).get(merge_watch.parse_pr_url(u)[1])) for u in urls]
        return {"all_merged": bool(ok) and all(ok)}
    monkeypatch.setattr(merge_sync, "_db", lambda: db)
    monkeypatch.setattr(merge_watch, "spec_merge_status", status)
    kicks, events = [], []
    monkeypatch.setattr(execution, "schedule_tick",
                        lambda t, i, **k: kicks.append((t, i, k)) or {"id": "j"})
    monkeypatch.setattr(plan_store, "event", lambda eid, kind, data: events.append((kind, data)))
    from initiatives import timestamps
    monkeypatch.setattr(timestamps, "stamp_merged_for_spec", lambda sid: 1)
    return calls, kicks, events


def _row(es_id, urls, status="pr_open"):
    return {"id": es_id, "epic_id": 23, "spec_id": f"spec_{es_id}", "pr_urls": urls,
            "status": status, "tenant_id": T, "initiative_id": I}


def test_pr_key_is_exact_and_case_insensitive():
    assert merge_sync.pr_key(U.format(3)) == ("org/back", 3)
    assert merge_sync.pr_key("https://github.com/org/BACK/pull/3/files") == ("org/back", 3)
    assert merge_sync.pr_key("nope") is None


def test_webhook_marks_the_step_merged_and_kicks_the_project(monkeypatch):
    # /pull/30 also matches the ILIKE prefilter — must NOT be flipped
    db = _DB([_row(48, [U.format(3)]), _row(60, [U.format(30)])])
    gh_calls, kicks, events = _env(monkeypatch, db)
    out = merge_sync.on_merged("https://github.com/ORG/back/pull/3", source="github_app")
    assert out["steps"] == [48] and out["kicked"] == [I]
    assert gh_calls == []                               # single PR: the webhook is enough
    upd = [p for s, p in db.sql if s.startswith("UPDATE epic_specs")]
    assert upd == [(48, ["pr_open"])]                   # CAS on pr_open only
    assert kicks == [(T, I, {"delay_s": 0, "key": "kick:merge:48", "kick": "merge:48"})]
    assert events and events[0][0] == "merge_synced" and events[0][1]["source"] == "github_app"


def test_redelivered_webhook_is_a_noop(monkeypatch):
    db = _DB([_row(48, [U.format(3)])], rowcount=0)     # already merged by another path
    _, kicks, events = _env(monkeypatch, db)
    assert merge_sync.on_merged(U.format(3))["steps"] == []
    assert kicks == [] and events == []


def test_multi_pr_step_waits_for_every_pr(monkeypatch):
    db = _DB([_row(49, [U.format(5), "https://github.com/Org/Front/pull/4"])])
    calls, kicks, _ = _env(monkeypatch, db, gh={4: False})
    assert merge_sync.on_merged(U.format(5))["steps"] == []
    assert calls == [["https://github.com/Org/Front/pull/4"]] and kicks == []
    calls2, kicks2, _ = _env(monkeypatch, db, gh={4: True})
    assert merge_sync.on_merged(U.format(5))["steps"] == [49] and len(kicks2) == 1


def test_poll_covers_every_milestone_and_is_fail_closed(monkeypatch):
    db = _DB()
    calls, kicks, _ = _env(monkeypatch, db, gh={3: True, 4: None})
    ms = [{"id": 1, "specs": [_row(47, [U.format(3)]), _row(50, [], status="planned")]},
          {"id": 2, "specs": [_row(52, [U.format(4)]), _row(51, [U.format(2)], "merged")]}]
    assert merge_sync.reconcile(T, I, milestones=ms, kick_tick=False) == [47]
    assert calls == [[U.format(3)], [U.format(4)]] and kicks == []
    assert ms[0]["specs"][0]["status"] == "merged" and ms[1]["specs"][0]["status"] == "pr_open"
    assert merge_sync.reconcile(T, I, milestones=[{"specs": [_row(53, [U.format(3)])]}]) == [53]
    assert kicks and kicks[0][2]["key"] == "kick:merge:53"


def test_status_read_poll_is_throttled(monkeypatch):
    seen = []
    monkeypatch.setattr(merge_sync, "reconcile", lambda t, i, **k: seen.append(i) or [])
    merge_sync._last_read_poll.clear()
    merge_sync.reconcile_for_read(T, I, now=1000.0)
    merge_sync.reconcile_for_read(T, I, now=1010.0)
    merge_sync.reconcile_for_read(T, I, now=1000.0 + merge_sync.READ_POLL_MIN_S)
    assert seen == [I, I]


def test_status_never_lists_an_already_merged_pr_as_blocker():
    now = datetime(2026, 10, 27, 10, 37, tzinfo=timezone.utc)
    ms = [{"n": 1, "specs": [
        {"id": 48, "title": "step 2", "status": "pr_open", "spec_id": "s48",
         "pr_urls": [U.format(4)]},
        {"id": 49, "title": "step 3", "status": "pr_open", "spec_id": "s49",
         "pr_urls": [U.format(5)]}]}]
    specs = {"s48": {"merged_at": now, "pr_opened_at": now},      # webhook stamped
             "s49": {"merged_at": None, "pr_opened_at": now}}
    bl = timeline.blockers({"status": "executing"}, ms, specs, [], now=now, names={},
                           merge_owner="u_a", a_owner="u_a", budget=None, spent=0)
    assert [b.get("epic_spec_id") for b in bl if b["kind"] == "unmerged_pr"] == [49]


def test_merged_in_db_only_for_single_pr_steps():
    es = {"status": "pr_open", "pr_urls": [U.format(1), U.format(2)]}
    assert not merge_sync.merged_in_db(es, {"merged_at": "x"})
    assert merge_sync.merged_in_db({**es, "pr_urls": [U.format(1)]}, {"merged_at": "x"})
    assert not merge_sync.merged_in_db({**es, "pr_urls": [U.format(1)]}, {"merged_at": None})


class _Ctx:
    def __init__(self, payload):
        self.payload = payload


def _run_env(monkeypatch, *, lock_ok=True):
    calls = []
    monkeypatch.setattr(execution, "_still_executing", lambda t, i: True)
    monkeypatch.setattr(execution, "_tick_lock", lambda i, h, release=False: lock_ok or release)
    monkeypatch.setattr(execution, "schedule_tick", lambda t, i, **k: calls.append(("sched", k)))
    monkeypatch.setattr(execution, "dispatch_mode", lambda t: "on")
    monkeypatch.setattr(execution, "_orchestrator", lambda: object())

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
    return calls


def test_merge_kick_announces_before_dispatch_and_keeps_one_periodic_chain(monkeypatch):
    calls = _run_env(monkeypatch)
    asyncio.run(execution.run({"id": "j1"}, _Ctx({"tenant_id": T, "initiative_id": I,
                                                   "kick": "merge:48"})))
    assert calls == [("announce",), ("tick",), ("observe",)]   # no periodic re-schedule
    calls = _run_env(monkeypatch)
    asyncio.run(execution.run({"id": "j2"}, _Ctx({"tenant_id": T, "initiative_id": I})))
    assert calls[0][0] == "sched" and ("announce",) not in calls


def test_merge_kick_retries_while_a_long_tick_holds_the_lock(monkeypatch):
    calls = _run_env(monkeypatch, lock_ok=False)
    asyncio.run(execution.run({"id": "j1"}, _Ctx({"tenant_id": T, "initiative_id": I,
                                                   "kick": "merge:48", "retry": 2})))
    assert calls == [("sched", {"delay_s": execution.KICK_RETRY_S, "key": "kick:merge:48:r3",
                                "kick": "merge:48", "retry": 3})]
    calls = _run_env(monkeypatch, lock_ok=False)
    asyncio.run(execution.run({"id": "j1"}, _Ctx({"tenant_id": T, "initiative_id": I,
                                                   "kick": "merge:48",
                                                   "retry": execution.KICK_RETRIES})))
    assert calls == []                                    # bounded


def test_schedule_tick_kick_payload(monkeypatch):
    from job_queue import durable as dq
    got = []
    monkeypatch.setattr(dq, "enqueue", lambda jt, payload, **k: got.append((jt, payload, k)))
    execution.schedule_tick(T, I, key="kick:merge:48", kick="merge:48")
    assert got[0][1] == {"tenant_id": T, "initiative_id": I, "kick": "merge:48", "retry": 0}
    assert got[0][2]["idempotency_key"] == f"initiative.tick:{I}:kick:merge:48"
    got.clear()
    execution.schedule_tick(T, I, delay_s=300)
    assert got[0][1] == {"tenant_id": T, "initiative_id": I}


def _observe_env(monkeypatch, evs):
    flushes, scheduled = [], []
    monkeypatch.setattr(progress, "enabled", lambda: True)
    monkeypatch.setattr(plan_store, "tree", lambda t, i: [{"epic_id": 23, "specs": []}])
    monkeypatch.setattr(plan_store, "open_spec_questions", lambda t, i: set())
    monkeypatch.setattr(progress, "_epic_ids", lambda t, i: [23])
    monkeypatch.setattr(progress, "ledger", lambda eids: {"seeded": True, "known": set()})
    monkeypatch.setattr(progress, "live_prs", lambda ms: {})
    monkeypatch.setattr(progress, "urls_to_check", lambda ms, live: [])
    monkeypatch.setattr(progress, "detect", lambda ms, **k: evs)
    monkeypatch.setattr(progress, "_record", lambda *a: None)
    monkeypatch.setattr(progress, "schedule_flush",
                        lambda t, i, delay_s=0: scheduled.append(delay_s))

    async def flush(t, i, min_age_s=0, now=None):
        flushes.append(min_age_s)
        return {}

    async def digest(t, i, ms=None):
        return None
    monkeypatch.setattr(progress, "flush", flush)
    monkeypatch.setattr(progress, "maybe_digest", digest)
    return flushes, scheduled


def test_merged_progress_line_is_sent_at_once(monkeypatch):
    flushes, scheduled = _observe_env(monkeypatch, [{"key": "merged:48", "kind": "merged",
                                                     "epic_id": 23}])
    asyncio.run(progress.observe(T, I))
    assert flushes == [0] and scheduled == []
    flushes, scheduled = _observe_env(monkeypatch, [{"key": "start:49", "kind": "started",
                                                     "epic_id": 23}])
    asyncio.run(progress.observe(T, I))
    assert flushes == [progress.BATCH_S] and scheduled == [progress.BATCH_S]


def test_github_webhook_merge_reaches_the_project(monkeypatch):
    from initiatives import timestamps
    from webhooks import github as wh
    seen = []
    monkeypatch.setattr(timestamps, "stamp_merged_for_pr_url", lambda url: 1)
    monkeypatch.setattr(merge_sync, "on_merged",
                        lambda url, source="": seen.append((url, source)) or {"steps": [48]})
    monkeypatch.setattr(wh, "_find_project_for_repo", lambda repo: None)
    out = asyncio.run(wh.on_pr_merged("Org/Back", U.format(4), 4, source="github_app"))
    assert seen == [(U.format(4), "github_app")] and out["project_steps"] == [48]


def test_tick_polls_other_milestones_and_announces_merges(monkeypatch):
    import initiatives.flag as fl
    import initiatives.store as st
    from v2.epics import orchestrator as eo
    ms = [{"id": 11, "epic_id": 23, "n": 1, "status": "active", "checkin_state": "confirmed",
           "specs": [_row(47, [U.format(3)])]},
          {"id": 12, "epic_id": 23, "n": 2, "status": "active", "checkin_state": "pending",
           "specs": [_row(52, [U.format(4)])]}]
    monkeypatch.setattr(fl, "is_active", lambda t: True)
    monkeypatch.setattr(st, "get", lambda t, i: {"id": i, "status": "executing", "name": "P"})
    monkeypatch.setattr(execution, "initiator", lambda t, i: "u_a")
    monkeypatch.setattr(execution, "dispatch_mode", lambda t: "on")
    monkeypatch.setattr(execution, "recapture_prs", lambda specs: [])
    for name, fn in {"set_initiator": lambda *a: 0, "tree": lambda t, i: ms,
                     "epics_of": lambda t, i: [], "spent_cents": lambda t, i: 0,
                     "open_spec_questions": lambda t, i: set(),
                     "events_for": lambda ids, kind: [], "event": lambda *a: None}.items():
        monkeypatch.setattr(plan_store, name, fn)
    monkeypatch.setattr(eo, "refresh_pr_merges", lambda specs, tenant_id="": 0)
    polled, announced = [], []
    monkeypatch.setattr(merge_sync, "reconcile",
                        lambda t, i, **k: polled.append([m["id"] for m in k["milestones"]])
                        or [52])

    async def announce(t, i):
        announced.append(i)
        return {}
    monkeypatch.setattr(execution, "announce_merges", announce)
    out = asyncio.run(execution.tick(T, I, orch=None))
    # every milestone through merge_sync (CAS + merge notice), not refresh_pr_merges
    assert polled == [[11, 12]] and announced == [I] and out["merged"] == 1
