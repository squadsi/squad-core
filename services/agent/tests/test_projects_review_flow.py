"""test_projects_review_flow — Phase 2b: corrections become decisions (R4.6),
the review chat / commands / API, the code map (R1.6/R4.7) and the
cross-project touch alerts (R1.7). DB access is faked at the SQL boundary."""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import pathlib
import sys
import types

import pytest

from commands.context import CommandContext
from commands.errors import UnknownCommand
from commands.handlers import project as P
from initiatives import code_map, corrections, inventory_store, review, store, touch_alerts
from initiatives import review_state as rs

T = "tenant_aca"


class FakeDB:
    """Records every statement; answers via a handler(sql, params) -> rows."""

    def __init__(self, handler=None):
        self.sql: list = []
        self.handler = handler or (lambda sql, params: [])

    class _Cur:
        def __init__(self, db):
            self.db, self._rows, self.rowcount = db, [], 0

        def execute(self, sql, params=None):
            self.db.sql.append((" ".join(sql.split()), params))
            self._rows = list(self.db.handler(sql, params) or [])
            self.rowcount = len(self._rows) if self._rows else 1

        def fetchone(self):
            return self._rows[0] if self._rows else None

        def fetchall(self):
            return self._rows

    @contextlib.contextmanager
    def get_cursor(self):
        yield FakeDB._Cur(self)

    def fetch_all(self, sql, params=None):
        self.sql.append((" ".join(sql.split()), params))
        return list(self.handler(sql, params) or [])

    def fetch_one(self, sql, params=None):
        r = self.fetch_all(sql, params)
        return r[0] if r else None

    def execute(self, sql, params=None):
        self.sql.append((" ".join(sql.split()), params))
        return 1


def _ids_handler(extra=None):
    counter = {"n": 100}

    def h(sql, params):
        if extra:
            r = extra(sql, params)
            if r is not None:
                return r
        if "INSERT INTO decision_log" in sql:
            counter["n"] += 1
            return [{"id": counter["n"]}]
        if "FROM initiatives WHERE id" in sql:
            return [{"id": "ini_1", "tenant_id": T, "status": "inventory_review"}]
        if "RETURNING atlas_key" in sql:
            return [{"atlas_key": k} for k in params[-1]]
        return []
    return h


@pytest.fixture
def snap(monkeypatch):
    monkeypatch.setattr(corrections, "snapshot", lambda t, i: {"A": "u_a", "C": [], "I": [],
                                                               "decision_type":
                                                               "inventory_correction"})


# ── corrections → decisions ──────────────────────────────────────────────

def test_record_active_by_a_writes_decision_subject_and_link(monkeypatch, snap):
    db = FakeDB(_ids_handler())
    monkeypatch.setattr(corrections, "_db", lambda: db)
    monkeypatch.setattr(store, "_db", lambda: db)
    c = rs.make("exclude", ["k1", "k2"], label_en="PayPal is not ours", label_ar="x", note="n")
    ids = corrections.record(tenant_id=T, initiative_id="ini_1", corrections=[c], actor_id="u_a",
                             source="review:command", active=True)
    assert ids == [101]
    stmts = [s for s, _ in db.sql]
    ins = next(p for s, p in db.sql if s.startswith("INSERT INTO decision_log"))
    assert ins[0] == T and ins[1] == "inventory_correction" and "active" in ins
    assert any("SET subject_kind" in s for s in stmts)
    upd = next(p for s, p in db.sql if s.startswith("UPDATE initiative_code_links SET status"))
    assert upd[0] == "rejected" and upd[-1] == ["k1", "k2"] and upd[5] == T
    assert all("tenant_id" in s for s in stmts if "initiative_code_links" in s or "decision_log" in s)


def test_record_active_refused_for_non_a(monkeypatch, snap):
    monkeypatch.setattr(corrections, "_db", lambda: FakeDB())
    with pytest.raises(store.StoreError):
        corrections.record(tenant_id=T, initiative_id="ini_1", actor_id="u_c", source="x",
                           active=True, corrections=[rs.make("note", [], label_en="n",
                                                             label_ar="n")])


def test_include_below_threshold_creates_manual_link(monkeypatch, snap):
    def extra(sql, params):
        if "RETURNING atlas_key" in sql:
            return []
        return None
    db = FakeDB(_ids_handler(extra))
    monkeypatch.setattr(corrections, "_db", lambda: db)
    monkeypatch.setattr(store, "_db", lambda: db)
    report = {"items": [{"key": "k9", "project_id": "p1", "repo": "r", "file": "Pay.cs",
                         "relevance": 0.4, "level": "file", "health": "working"}]}
    corrections.record(tenant_id=T, initiative_id="ini_1", actor_id="u_a", source="x", active=True,
                       report=report, corrections=[rs.make("include", ["k9"], label_en="i",
                                                           label_ar="i")])
    new = next(p for s, p in db.sql if s.startswith("INSERT INTO initiative_code_links"))
    assert new[0] == "ini_1" and new[1] == T and new[2] == "k9" and new[8] == "confirmed"


def test_conflict_primary_marks_old_as_superseded(monkeypatch, snap):
    db = FakeDB(_ids_handler())
    monkeypatch.setattr(corrections, "_db", lambda: db)
    monkeypatch.setattr(store, "_db", lambda: db)
    topic = {"kind": "conflict", "ckey": "cf_x", "rule": "multiple_webhook_receivers",
             "places": [{"n": 1, "place": "a", "keys": ["ka"]}, {"n": 2, "place": "b",
                                                                   "keys": ["kb"]}]}
    c = rs.conflict_correction(topic, "primary", primary=2, note="b is new")
    corrections.record(tenant_id=T, initiative_id="ini_1", actor_id="u_a", source="x",
                       active=True, corrections=[c])
    sets = [p for s, p in db.sql if s.startswith("UPDATE initiative_code_links SET status")]
    assert (sets[0][1], sets[0][-1]) == ("working", ["kb"])
    assert (sets[1][1], sets[1][-1]) == ("partial", ["ka"]) and "superseded" in sets[1][2]
    assert any("SET status = 'superseded'" in s and "subject_key" in s for s, _ in db.sql)
    subj = next(p for s, p in db.sql if "SET subject_kind" in s)
    assert subj[:2] == ("conflict", "cf_x")


def test_decide_confirms_only_for_the_a(monkeypatch):
    body = json.dumps(rs.make("health", ["k1"], health="dead", label_en="d", label_ar="d"))

    def extra(sql, params):
        if "status = 'proposed' ORDER BY id FOR UPDATE" in sql:
            return [{"id": 5, "body": body, "raci_snapshot": {"A": "u_a"}, "status": "proposed"}]
        return None
    db = FakeDB(_ids_handler(extra))
    monkeypatch.setattr(corrections, "_db", lambda: db)
    monkeypatch.setattr(store, "_db", lambda: db)
    with pytest.raises(store.StoreError):
        corrections.decide(tenant_id=T, initiative_id="ini_1", user_id="u_x", approve=True)
    db.sql.clear()
    res = corrections.decide(tenant_id=T, initiative_id="ini_1", user_id="u_a", approve=True)
    assert res["decided"] == [5]
    assert any("SET status = 'active'" in s for s, _ in db.sql)
    upd = next(p for s, p in db.sql if s.startswith("UPDATE initiative_code_links SET status"))
    assert upd[:2] == ("confirmed", "dead")


def test_finish_refuses_pending_and_moves_to_planning(monkeypatch, snap):
    pending = {"n": 1}

    def extra(sql, params):
        if "COUNT(*) AS n FROM decision_log" in sql:
            return [{"n": pending["n"]}]
        if "GROUP BY status" in sql:
            return [{"status": "confirmed", "n": 7}, {"status": "rejected", "n": 2}]
        return None
    db = FakeDB(_ids_handler(extra))
    monkeypatch.setattr(corrections, "_db", lambda: db)
    monkeypatch.setattr(store, "_db", lambda: db)
    # 2026-10-29: no key items in this report → no per-item focus gate (inventory_focus)
    monkeypatch.setattr(corrections, "overlaid_report", lambda t, i, v=None: (None, {"items": []}))
    with pytest.raises(store.StoreError, match="pending_corrections"):
        corrections.finish(tenant_id=T, initiative_id="ini_1", user_id="u_a", threshold=0.5)
    with pytest.raises(store.StoreError, match="not_accountable"):
        corrections.finish(tenant_id=T, initiative_id="ini_1", user_id="u_x", threshold=0.5)
    pending["n"] = 0
    res = corrections.finish(tenant_id=T, initiative_id="ini_1", user_id="u_a", threshold=0.5)
    assert res["next_status"] == "planning" and res["links"] == {"confirmed": 7, "rejected": 2}
    acc = next(p for s, p in db.sql if "SET status = 'confirmed', human_set = true" in s)
    assert acc[2] == T and acc[-1] == 0.5
    assert any("SET status = 'planning'" in s for s, _ in db.sql)


class _J:
    def __init__(self, verdict, conf=0.9, outcome="confident"):
        self.calls, self.v, self.c, self.o = [], verdict, conf, outcome

    def decide(self, dtype, state, evidence, **kw):
        self.calls.append((dtype, state, evidence, kw))
        return {"verdict": self.v, "confidence": self.c, "outcome": self.o, "mode": "shadow",
                "evidence": evidence}


def _topic_and_items():
    items = [{"key": "k1", "level": "file", "repo": "r", "file": "A.cs", "relevance": 0.6,
              "health": "dead", "providers": []},
             {"key": "k2", "level": "file", "repo": "r", "file": "B.cs", "relevance": 0.6,
              "health": "dead", "providers": []}]
    o = rs.overlay({"items": items, "conflicts": [], "summary": {"threshold": 0.5}}, [], {})
    return next(t for t in rs.build_topics(o) if t["kind"] == "dead"), o["items"]


def test_interpret_rules_then_jev_then_unclear(monkeypatch):
    import initiatives.flag as fl
    monkeypatch.setattr(fl, "is_active", lambda t: True)
    topic, items = _topic_and_items()
    j = _J("a2")
    got = corrections.interpret(tenant_id=T, initiative_id="ini_1", topic=topic, question_text="q",
                                text="1 is still used", report_items=items, threshold=0.5, jev=j)
    assert got["source"] == "rules" and got["corrections"][0]["keys"] == ["k1"]
    assert j.calls[0][0] == "inventory_correction" and j.calls[0][3]["kind"] == "choice"
    assert "unclear" in j.calls[0][3]["criteria"] and j.calls[0][2]  # evidence never empty
    got = corrections.interpret(tenant_id=T, initiative_id="ini_1", topic=topic, question_text="q",
                                text="the billing one still runs every night", report_items=items,
                                threshold=0.5, jev=_J("a2"))
    assert got["source"] == "jev" and got["corrections"][0]["keys"] == ["k2"]
    assert got["corrections"][0]["health"] == "working"
    got = corrections.interpret(tenant_id=T, initiative_id="ini_1", topic=topic, question_text="q",
                                text="hmm", report_items=items, threshold=0.5, jev=_J("unclear"))
    assert got["corrections"] == []
    got = corrections.interpret(tenant_id=T, initiative_id="ini_1", topic=topic, question_text="q",
                                text="hmm", report_items=items, threshold=0.5,
                                jev=_J(None, None, "unavailable"))
    assert got["corrections"] == []           # Jev down → ask the human again (R7.7)


def test_interpret_flag_off_never_calls_jev(monkeypatch):
    import initiatives.flag as fl
    monkeypatch.setattr(fl, "is_active", lambda t: False)
    topic, items = _topic_and_items()
    j = _J("a2")
    got = corrections.interpret(tenant_id=T, initiative_id="ini_1", topic=topic, question_text="q",
                                text="free text", report_items=items, threshold=0.5, jev=j)
    assert not j.calls and got["corrections"] == []


# ── the walk ─────────────────────────────────────────────────────────────

@pytest.fixture
def walk(monkeypatch):
    items = [{"key": "k1", "level": "file", "repo": "r", "file": "A.cs", "relevance": 0.9,
              "health": "dead", "providers": [], "project_id": "p"},
             {"key": "k2", "level": "file", "repo": "r", "file": "B.cs", "relevance": 0.6,
              "health": "working", "providers": [], "project_id": "p"}]
    report = rs.overlay({"initiative_id": "ini_1", "version": 3, "items": items, "conflicts": [],
                         "summary": {"threshold": 0.5}, "repos": []}, [], {})
    st = {"ini": {"id": "ini_1", "tenant_id": T, "name": "Payments", "status": "inventory_review",
                  "charter_json": {}}, "recorded": [], "decided": []}
    monkeypatch.setattr(corrections, "overlaid_report", lambda t, i, v=None: ({"id": 1}, report))
    monkeypatch.setattr(corrections, "is_accountable", lambda t, i, u: u == "u_a")
    monkeypatch.setattr(store, "save_charter_key",
                        lambda t, i, k, v: st["ini"]["charter_json"].__setitem__(k, v))
    monkeypatch.setattr(store, "get", lambda t, i: st["ini"])

    def rec(**kw):
        st["recorded"].append(kw)
        return [500 + len(st["recorded"])]
    monkeypatch.setattr(corrections, "record", rec)
    monkeypatch.setattr(corrections, "decide", lambda **kw: st["decided"].append(kw) or {
        "decided": kw["decision_ids"], "skipped": []})
    monkeypatch.setattr(corrections, "interpret", lambda **kw: {
        "corrections": rs.rules_parse(kw["text"], kw["topic"], kw["report_items"], 0.5),
        "source": "rules", "jev": {"verdict": "a1", "confidence": 0.9, "outcome": "confident"}})
    return st


def _u(uid="u_a", role="owner"):
    return {"id": uid, "tenant_id": T, "role": role}


def test_walk_propose_confirm_advance(walk):
    msgs = review.start(tenant_id=T, user=_u(), ini=walk["ini"], lang="en")
    assert msgs[0].startswith("[1/") and "Anything wrong" in msgs[0]
    run = lambda text: asyncio.run(review.handle(tenant_id=T, user=_u(), ini=walk["ini"],  # noqa
                                                 text=text, lang="en"))
    assert "[2/" in run("next")[0]                           # 🎯 the key items (2026-10-29)
    assert "Noted" in run("1 ok, 2 reuse")[0]                # 2026-10-31: groups; the card again
    assert "[3/" in run("next")[0]                           # the rest = Squad's rec → dead topic
    out = run("1 is still used")
    assert "I understood" in out[0] and "yes" in out[0]
    assert walk["recorded"][0]["active"] is False and walk["recorded"][0]["source"] == "review:rules"
    assert walk["ini"]["charter_json"]["review"]["pending"] == [501]
    out = run("yes")
    assert "Saved" in out[0] and walk["decided"][0]["decision_ids"] == [501]
    assert walk["decided"][0]["approve"] is True and "[4/" in out[1]
    assert walk["ini"]["charter_json"]["review"]["pending"] == []


def test_walk_non_a_proposes_and_asks_the_a(walk, monkeypatch):
    sent = []

    async def fake_send(*a, **k):
        sent.append((a, k))
        return {"sent": False, "suppressed": True}
    import initiatives.notify as nt
    monkeypatch.setattr(nt, "send", fake_send)
    monkeypatch.setattr(corrections, "snapshot", lambda t, i: {"A": "u_a"})
    monkeypatch.setattr(store, "get_user", lambda uid, t: _u(uid))
    review.start(tenant_id=T, user=_u("u_c", "developer"), ini=walk["ini"], lang="en")
    for _ in range(2):   # summary → 🎯 key items (the A decides those) → dead topic
        out = asyncio.run(review.handle(tenant_id=T, user=_u("u_c", "developer"),
                                        ini=walk["ini"], text="next", lang="en"))
    out = asyncio.run(review.handle(tenant_id=T, user=_u("u_c", "developer"), ini=walk["ini"],
                                    text="1 is still used", lang="en"))
    assert "proposal" in out[0] and sent and sent[0][1]["kind"] == "correction_confirm"
    assert "yes" not in out[0].split("\n")[-1]


def test_walk_unclear_reply_asks_again(walk, monkeypatch):
    monkeypatch.setattr(corrections, "interpret", lambda **kw: {"corrections": [], "source": "none",
                                                                "jev": None})
    review.start(tenant_id=T, user=_u(), ini=walk["ini"], lang="ar")
    out = asyncio.run(review.handle(tenant_id=T, user=_u(), ini=walk["ini"], text="امم", lang="ar"))
    assert "ما فهمت" in out[0] and "/project correct" in out[0]


def test_walk_not_in_review_status(walk):
    walk["ini"]["status"] = "planning"
    assert "isn't waiting" in review.start(tenant_id=T, user=_u(), ini=walk["ini"], lang="en")[0]


def test_review_reply_flag_off_closes(monkeypatch):
    import initiatives.flag as fl
    from initiatives import kickoff
    closed = []
    monkeypatch.setattr(fl, "user_live", lambda t, u: False)
    monkeypatch.setattr(kickoff, "_close", lambda sid, r: closed.append(r))
    sent = []

    async def ws(*a):
        sent.append(a)
    asyncio.run(review.review_reply({"id": "s", "tenant_id": T, "data": {"initiative_id": "i",
                                     "initiative_user_id": "u"}}, "yes", channel="slack",
                                    chat_id="c", wa_send=ws))
    assert closed == ["projects_off"] and not sent


# ── commands ─────────────────────────────────────────────────────────────

@pytest.fixture
def on(monkeypatch, walk):
    import flags.service as fs
    monkeypatch.setattr(fs, "get", lambda key, tenant_id=None, user_id=None, default=None, **k:
                        "on" if key == "projects_mode" and tenant_id == T else default)
    monkeypatch.setattr(store, "get_user", lambda uid, t: _u(uid, "owner" if uid == "u_a"
                                                              else "developer"))
    return walk


def _ctx(uid="u_a", channel="slack"):
    return CommandContext(tenant_id=T, user_id=uid, channel=channel, channel_user_id=uid,
                          channel_chat_id="c")


def test_parse_new_subs():
    assert P.parse("review ini_1") == ("review", "ini_1")
    assert P.parse("done_review ini_1") == ("done-review", "ini_1")
    assert P.parse("done-review ini_1") == ("done-review", "ini_1")
    assert P.parse("صحح ini_1 #2 exclude") == ("correct", "ini_1 #2 exclude")
    assert P.parse("touches acmev1/A.cs") == ("touches", "acmev1/A.cs")


def test_cmd_correct_by_a_is_active(on):
    review.start(tenant_id=T, user=_u(), ini=on["ini"], lang="en")
    on["ini"]["charter_json"]["review"]["idx"] = 2     # 1 = 🎯 the key items (2026-10-29)
    out = asyncio.run(P.cmd_project(_ctx(), "correct ini_1 #1 alive still billing")).text
    assert "Saved as decision #501" in out
    r = on["recorded"][0]
    assert r["active"] is True and r["corrections"][0]["health"] == "working"
    assert r["corrections"][0]["note"] == "still billing"
    out = asyncio.run(P.cmd_project(_ctx(), "correct ini_1 nothing-like-this exclude")).text
    assert "couldn't find" in out
    out = asyncio.run(P.cmd_project(_ctx(), "correct ini_1 B.cs bogus")).text
    assert "/project correct ini_1" in out


def test_cmd_done_review_and_code(on, monkeypatch):
    monkeypatch.setattr(corrections, "finish", lambda **kw: {"decision_id": 9, "accepted": 3,
                                                             "links": {"confirmed": 5,
                                                                       "rejected": 1},
                                                             "next_status": "planning"})
    out = asyncio.run(P.cmd_project(_ctx(), "done-review ini_1")).text
    assert "Review closed (decision #9)" in out and "5 part(s)" in out
    monkeypatch.setattr(code_map, "code_list", lambda t, i: [
        {"repo_name": "r", "status": "confirmed", "file_path": "A.cs", "item_name": "A.cs",
         "atlas_state": "stale", "health": "working"},
        {"repo_name": "r", "status": "proposed", "file_path": "B.cs", "item_name": "B.cs",
         "atlas_state": "live", "health": "dead"}])
    out = asyncio.run(P.cmd_project(_ctx(), "code ini_1")).text
    assert "2 part(s) — 1 confirmed, 1 still proposed, 1 gone" in out and "stale: r/A.cs" in out


# ── code map freshness ───────────────────────────────────────────────────

def test_resolve_live_stale_moved():
    links = [{"id": 1, "repo_name": "r", "item_kind": "file", "item_name": "A.cs",
              "file_path": "A.cs"},
             {"id": 2, "repo_name": "r", "item_kind": "function", "item_name": "Pay",
              "file_path": "A.cs"},
             {"id": 3, "repo_name": "r", "item_kind": "function", "item_name": "Refund",
              "file_path": "A.cs"},
             {"id": 4, "repo_name": "r", "item_kind": "file", "item_name": "Gone.cs",
              "file_path": "Gone.cs"}]
    nodes = [{"repo_name": "r", "kind": "file", "name": "A.cs", "file_path": "A.cs"},
             {"repo_name": "r", "kind": "function", "name": "Pay", "file_path": "A.cs"}]
    res = code_map.resolve(links, nodes, {("function", "Refund"): ["B.cs"]})
    assert res["live"] == [1, 2] and res["stale"] == [4]
    assert res["repoint"][0][0]["id"] == 3 and res["repoint"][0][1] == "B.cs"
    res = code_map.resolve(links, nodes, {("function", "Refund"): ["B.cs", "C.cs"]})
    assert 3 in res["stale"]   # ambiguous move → stale, never guessed


def test_refresh_after_reindex_gated_and_never_deletes(monkeypatch):
    import initiatives.flag as fl
    monkeypatch.setattr(fl, "is_active", lambda t: False)
    assert code_map.refresh_after_reindex(tenant_id=T, project_id="p")["links"] == 0
    monkeypatch.setattr(fl, "is_active", lambda t: True)
    db = FakeDB(lambda sql, p: [{"id": 4, "atlas_key": "k", "project_id": "p", "repo_name": "r",
                                 "item_kind": "file", "item_name": "Gone.cs",
                                 "file_path": "Gone.cs", "initiative_id": "i"}]
                if "FROM initiative_code_links" in sql else [])
    monkeypatch.setattr(code_map, "_db", lambda: db)
    import atlas.db as adb
    monkeypatch.setattr(adb, "tenant_cursor", lambda t: db.get_cursor())
    out = code_map.refresh_after_reindex(tenant_id=T, project_id="p", repo_name="r")
    assert out["stale"] == 1
    assert not any(s.startswith("DELETE") for s, _ in db.sql)
    assert any("atlas_state = 'stale'" in s for s, _ in db.sql)
    assert all(p and p[0] == T for s, p in db.sql)


def test_persist_links_never_deletes_human_rows():
    assert "human_set IS NOT TRUE" in inventory_store.persist_links.__code__.co_consts.__repr__() \
        or "human_set IS NOT TRUE" in pathlib.Path(inventory_store.__file__).read_text()
    assert "atlas_state = 'live'" in inventory_store._UPSERT
    for col in ("status", "health_override", "note", "human_set"):
        assert f"{col} = EXCLUDED" not in inventory_store._UPSERT


def test_pr_files_paginates_and_parses():
    class R:
        def __init__(self, data, code=200):
            self.status_code, self._d = code, data

        def json(self):
            return self._d
    pages = {1: [{"filename": f"f{i}.cs"} for i in range(100)],
             2: [{"filename": "x.cs", "previous_filename": "old.cs"}]}
    got = touch_alerts.pr_files(T, "https://github.com/acme/api/pull/12", token="t",
                                getter=lambda url, tok, p: R(pages.get(p["page"], [])))
    assert len(got) == 102 and "old.cs" in got
    assert touch_alerts.pr_files(T, "not a pr", token="t", getter=None) is None


def test_alert_matches_dedupes_and_notifies_a_and_i(monkeypatch):
    inserted = set()

    def h(sql, params):
        if "FROM initiative_code_links l JOIN initiatives" in sql:
            assert params[0] == T and params[1] == "p1"
            return [{"initiative_id": "ini_q", "atlas_key": "k1", "project_id": "p1",
                     "repo_name": "api", "file_path": "Pay.cs", "item_kind": "file",
                     "item_name": "Pay.cs", "initiative_name": "Payments",
                     "initiative_status": "planning"},
                    {"initiative_id": "ini_self", "atlas_key": "k2", "project_id": "p1",
                     "repo_name": "api", "file_path": "Pay.cs", "item_kind": "file",
                     "item_name": "Pay.cs", "initiative_name": "Own", "initiative_status":
                     "executing"}]
        if sql.startswith("INSERT INTO initiative_touch_alerts"):
            key = (params[1], params[2], params[3])
            if key in inserted:
                return []
            inserted.add(key)
            return [{"id": len(inserted)}]
        return []
    db = FakeDB(h)
    monkeypatch.setattr(touch_alerts, "_db", lambda: db)
    monkeypatch.setattr(touch_alerts, "_json", lambda v: v)
    monkeypatch.setattr(store, "resolve_cell", lambda t, l, s, d: {"A": "u_a", "I": ["u_i", "u_a"],
                                                                   "C": []})
    monkeypatch.setattr(store, "get_user", lambda uid, t: _u(uid))
    sent = []

    async def fake_send(tenant, user, en, ar, **k):
        sent.append((user["id"], en, k))
        return {"user_id": user["id"], "sent": user["id"] == "u_a", "suppressed": user["id"] != "u_a"}
    import initiatives.notify as nt
    monkeypatch.setattr(nt, "send", fake_send)
    spec = {"id": "spec_1", "initiative_id": "ini_self"}
    out = asyncio.run(touch_alerts.alert(tenant_id=T, spec=spec, project_id="p1",
                                         files=["Pay.cs", "./Other.cs"], ref="https://pr/1"))
    assert out["matched"] == 1 and out["new"] == 1 and out["projects"] == ["ini_q"]
    assert [s[0] for s in sent] == ["u_a", "u_i"] and sent[0][2]["kind"] == "touch_alert"
    assert "Payments" in sent[0][1] and "Pay.cs" in sent[0][2]["tech_suffix"]
    again = asyncio.run(touch_alerts.alert(tenant_id=T, spec=spec, project_id="p1",
                                           files=["Pay.cs"], ref="https://pr/2"))
    assert again["new"] == 0 and len(sent) == 2          # deduped per (project, spec, item)


def test_alert_matching_only_active_projects_sql(monkeypatch):
    db = FakeDB()
    monkeypatch.setattr(touch_alerts, "_db", lambda: db)
    touch_alerts.matches(T, "p1", ["a.cs"])
    sql, params = db.sql[0]
    assert "l.status <> 'rejected'" in sql and "i.status = ANY" in sql
    assert params[-1] == ["inventory_review", "planning", "executing"]
    assert touch_alerts.matches(T, "", ["a.cs"]) == [] and touch_alerts.matches(T, "p", []) == []


# ── wiring ───────────────────────────────────────────────────────────────

def test_review_state_routed_like_kickoff():
    from v2.epics.driver import HUMAN_PARK_STATES
    from v2.interactive_routes import refine_handler
    from v2.orchestration.spec_orchestrator import SPEC_FLOW_STATES
    assert refine_handler("project_review") is review.review_reply
    assert "project_review" in SPEC_FLOW_STATES and "project_review" in HUMAN_PARK_STATES
    import inspect

    from initiatives.kickoff import kickoff_reply
    assert list(inspect.signature(review.review_reply).parameters) == list(
        inspect.signature(kickoff_reply).parameters)


def test_touch_check_job_registered():
    from job_queue import durable_handlers  # noqa: F401
    from job_queue.durable_runner import handlers
    assert "initiative.touch_check" in handlers()


def test_jev_types_registered():
    from v2 import jev_decisions as jd
    assert jd.type_config("inventory_correction")["kind"] == "choice"
    assert jd.type_config("inventory_role")["kind"] == "choice"
    assert not jd.type_config("inventory_correction")["irreversible"]


_MIG = (pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions"
        / "092_projects_review.py")


def _load_mig():
    stub = types.ModuleType("alembic")
    stub.op = types.SimpleNamespace()
    saved = sys.modules.get("alembic")
    sys.modules["alembic"] = stub
    try:
        spec = importlib.util.spec_from_file_location("mig092", _MIG)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        if saved is not None:
            sys.modules["alembic"] = saved
        else:
            sys.modules.pop("alembic", None)


def test_migration_092_additive_idempotent():
    m = _load_mig()
    assert m.revision == "092" and m.down_revision == "091"
    for _n, ddl in m.NEW_TABLES:
        assert "CREATE TABLE IF NOT EXISTS" in ddl and "UNIQUE (initiative_id, spec_id, atlas_key)" in ddl
    for t, ddl in m.ALTERS:
        assert t in ("initiative_code_links", "decision_log")
        assert all("ADD COLUMN IF NOT EXISTS" in p for p in ddl.split(","))
        assert "NOT NULL" not in ddl.upper() and "DEFAULT" not in ddl.upper()
    for ddl in m.SMALL_TABLE_INDEXES + m.NEW_TABLE_INDEXES:
        assert "IF NOT EXISTS" in ddl
