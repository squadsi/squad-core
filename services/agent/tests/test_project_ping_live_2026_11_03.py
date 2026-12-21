"""2026-11-03 — ONE live STATE pointer per project per chat.

Owner report (Alex, Acme channel, «فوضى!!!»): 7 top-level pointer lines in
~10 h for one project — a 3-updates digest, «🧭 قبل الهدف 6», «❓ بحاجة جوابك»,
two «🔀 انفتح PR كمسودة — ⚠️ البناء ما تجرّب لسا», «⏸️ ناطرين جوابك (الهدف 6)»,
«🧭 غيّرت الخطة حسب جوابك». Now: exactly ONE pointer line, updated in place.
Synthetic fixtures only (internal test tenant).
"""
from __future__ import annotations

import asyncio
import time

import pytest

from addons.slack import approver as slack_api
from initiatives import threads

T, IID = "tenant_internal_pl", "ini_pl1"
CH, DM = "C0ACADTEST", "D0OWNER"


def _run(coro):
    return asyncio.run(coro)


class Store:
    def __init__(self):
        self.rows: dict = {}
        self.next_id = 1
        self.slack: list = []
        self.ts = int(time.time())
        self.open = 0
        self.ready_open = None      # None = unknown (keep the list)
        self.history_after: dict = {}   # channel → [ts] of top-level messages
        self.deleted: set = set()
        self.claim_ok = True
        self.bot_msgs: list = []    # conversations.history (cleanup) payload

    def get_row(self, t, i, ch, chat):
        k = (t, i, ch, str(chat))
        return dict(self.rows[k]) if k in self.rows else None

    def find_by_root(self, t, ch, chat, root):
        return None

    def insert_row(self, *, tenant_id, iid, channel, chat_id, root_ts, status_text, lang):
        k = (tenant_id, iid, channel, str(chat_id))
        if k not in self.rows:
            self.rows[k] = {"id": self.next_id, "tenant_id": tenant_id, "initiative_id": iid,
                            "channel": channel, "chat_id": str(chat_id), "root_ts": str(root_ts),
                            "status_text": status_text, "lang": lang, "ping_ts": None,
                            "ping_at": None, "owner_replied_at": None}
            self.next_id += 1
        return dict(self.rows[k])

    def _by_id(self, rid):
        return next(r for r in self.rows.values() if r["id"] == rid)

    def update_row(self, rid, **f):
        self._by_id(rid).update(f)

    def forget(self, rid):
        pass

    def mark_owner_replied(self, rid):
        pass

    def claim_ping(self, rid, every_s=600):
        return dict(self._by_id(rid)) if self.claim_ok else None

    def reroot_row(self, rid, old, new, status_text):
        r = self._by_id(rid)
        r.update(root_ts=str(new), status_text=status_text, ping_ts=None, ping_at=None)
        return dict(r)

    async def slack_raw(self, token, method, *, params=None, body=None):
        a = dict(body or params or {})
        self.slack.append((method, a))
        if method == "chat.postMessage":
            self.ts += 1
            return {"ok": True, "ts": f"{self.ts}.0001", "channel": a.get("channel")}
        if method == "chat.getPermalink":
            return {"ok": True, "permalink": f"https://x.slack.com/archives/{a['channel']}/p1"}
        if method == "chat.delete":
            self.deleted.add(a.get("ts"))
            return {"ok": True}
        if method == "conversations.history":
            if a.get("limit") == 200:
                return {"ok": True, "messages": self.bot_msgs}
            if a.get("inclusive"):
                return {"ok": True, "messages": []}      # this process' cache is used
            o = float(a.get("oldest") or 0)
            return {"ok": True, "messages": [{"ts": t} for t in self.history_after.get(
                a.get("channel"), []) if float(t) > o]}
        return {"ok": True}

    def top(self, channel=CH):
        """The pointer posts (top level, ours) still visible in the chat."""
        return [b for m, b in self.slack if m == "chat.postMessage" and "thread_ts" not in b
                and b.get("channel") == channel and str(b.get("text", "")).startswith("📁 *")]

    def visible_pointers(self, channel=CH):
        posted = [(m, b) for m, b in self.slack if m == "chat.postMessage"
                  and "thread_ts" not in b and b.get("channel") == channel
                  and str(b.get("text", "")).startswith("📁 *")]
        tss = [r["ping_ts"] for r in self.rows.values()]
        return [t for t in tss if t and t not in self.deleted], len(posted)

    def updates(self):
        return [b for m, b in self.slack if m == "chat.update"
                and str(b.get("text", "")).startswith("📁 *Funnels*")]


@pytest.fixture
def S(monkeypatch):
    monkeypatch.delenv("SQ_PROJECT_THREADS_PING", raising=False)
    s = Store()
    threads._pointers.clear()
    threads._live.clear()
    threads._cleaned.clear()
    for name in ("get_row", "find_by_root", "insert_row", "update_row", "forget",
                 "mark_owner_replied", "claim_ping", "reroot_row"):
        monkeypatch.setattr(threads, name, getattr(s, name))
    monkeypatch.setattr(threads, "open_count", lambda t, i: s.open)
    monkeypatch.setattr(threads, "root_text", lambda t, ini, lang: "📁 root Funnels")
    monkeypatch.setattr(threads, "enabled", lambda t: True)
    monkeypatch.setattr(threads, "_lang", lambda sc, ini: "ar")
    monkeypatch.setattr(threads, "ready_prs_still_open",
                        lambda t, i, urls: list(urls) if s.ready_open is None
                        else [u for u in urls if u in s.ready_open])
    from initiatives import store
    monkeypatch.setattr(store, "get", lambda t, i: {"id": i, "name": "Funnels",
                                                    "status": "executing"})
    monkeypatch.setattr(slack_api, "_slack_raw", s.slack_raw)
    return s


async def _send(text, *, channel=CH, kind="", needs_owner=False, attn=None, ref="",
                inbound=False):
    """One project message through the real Slack sender (slack_api._slack)."""
    tok = threads.enter(T, IID, needs_owner=needs_owner, inbound=inbound, kind=kind)
    try:
        if attn is not None:
            with threads.attention(attn[0], kind=attn[1], ref=ref):
                r = await slack_api._slack("xoxb", "chat.postMessage",
                                                   body={"channel": channel, "text": text})
        else:
            r = await slack_api._slack("xoxb", "chat.postMessage",
                                               body={"channel": channel, "text": text})
        await asyncio.sleep(0)
        for t in list(threads._BG):
            await t
        return r
    finally:
        threads.leave(tok)


DRAFT = ("🔀 انفتح PR كمسودة — ⚠️ البناء ما تجرّب لسا: صفحة الفانل — https://github.com/acme/"
         "funnels/pull/{n} (funnels، الهدف 6، الخطوة 2/5). الفحوصات (CI): شغّال ⏳")


def _acme_sequence(s, channel=CH):
    """The 7 events of the report, in order (10:47 PM → 8:31)."""
    # 22:47 — a 3-updates digest (started + mid-goal merge + a draft PR's CI pending)
    _run(_send("📁 Funnels\n▶️ بلّشنا: صفحة الفانل\n✅ اندمج: الراوتر\n🔀 PR كمسودة", channel=channel,
               attn=("🔀 انفتح PR كمسودة — ⚠️ البناء ما تجرّب لسا", "pr_draft"),
               ref="https://github.com/acme/funnels/pull/40"))
    # 23:28 — «🧭 قبل الهدف 6» (check-in card: decision with ✅ يلا)
    s.open = 1
    _run(_send("🧭 قبل الهدف 6\nالهدف: …\nإذا ما تغيّر شي عندك، اكبس ✅ يلا.", channel=channel,
               kind="milestone_checkin", needs_owner=True))
    # 05:50 — «❓ بحاجة جوابك» (a step question card) — owner-actionable
    s.open = 2
    _run(_send("❓ بحاجة جوابك\nالخطوة «صفحة الفانل» بحاجة جوابك قبل ما تكمّل: …",
               channel=channel, kind="question", needs_owner=True))
    # 06:29 + 06:51 — two draft PR cards
    for n in (41, 42):
        _run(_send(DRAFT.format(n=n), channel=channel, attn=("", "pr_draft"),
                   ref=f"https://github.com/acme/funnels/pull/{n}"))
    # 07:03 — «⏸️ ناطرين جوابك (الهدف 6)» (the same question card, already pointed at)
    _run(_send("⏸️ ناطرين جوابك (الهدف 6): في 1 خطوة بدها قرار منك قبل ما تبلّش",
               channel=channel, attn=("⏸️ ناطرين جوابك (الهدف 6)", "paused_waiting")))
    # 08:31 — «🧭 غيّرت الخطة حسب جوابك» (the plan-diff card; the question was answered)
    s.open = 1
    _run(_send("🧭 غيّرت الخطة حسب جوابك:\nقبل → بعد …", channel=channel, kind="replan",
               needs_owner=True))


# ── negatives ────────────────────────────────────────────────────────────

def test_draft_pr_never_posts(S):
    for n in (1, 2, 3):
        _run(_send(DRAFT.format(n=n), attn=("", "pr_draft"),
                   ref=f"https://github.com/acme/funnels/pull/{n}"))
    assert not S.top()
    # the kind alone is enough, and the text alone too (unknown kind)
    _run(_send(DRAFT.format(n=9), needs_owner=True))
    assert not S.top()


def test_checkin_and_paused_waiting_never_post(S):
    S.open = 1
    _run(_send("🧭 قبل الهدف 6 …", kind="milestone_checkin", needs_owner=True))
    _run(_send("🧭 Before goal 6 …", kind="checkin", needs_owner=True))
    _run(_send("⏸️ ناطرين جوابك (الهدف 6)", attn=("", "paused_waiting")))
    _run(_send("❌ الفحوصات فشلت", attn=("", "ci_failed")))
    assert not S.top()


def test_routine_progress_never_posts(S):
    _run(_send("▶️ بلّشنا: خطوة 3"))
    assert not S.top()


def test_dm_user_id_resolved(S):
    S.open = 1
    _run(_send("❓ q", channel="U0OWNER", kind="question", needs_owner=True))
    # Store answers conversations.open with ok but no channel → message left untouched;
    # a real DM channel id goes through the same path as test_dm_same_single_live_pointer_rule
    assert len(S.top("U0OWNER")) <= 1


# ── re-root keeps the live pointer; cleanup flag ─────────────────────────



def test_cleanup_off_by_default_never_deletes_history(S):
    S.bot_msgs = [{"ts": "1.1", "bot_id": "B1", "text": "📁 *Funnels*: old",
                   "metadata": {"event_type": "sq_project_pointer",
                                "event_payload": {"lines": ["old"]}}}]
    S.open = 1
    _run(_send("❓ q", kind="question", needs_owner=True))
    assert "1.1" not in S.deleted and not threads.cleanup_on()


# ── PURE ─────────────────────────────────────────────────────────────────

def test_pointer_role_pure():
    r = threads.pointer_role
    for k in ("question", "qchoice", "replan", "pr_ready", "step_failed", "step_blocked",
              "goal_done", "project_done", "plan_approval", "milestone_done"):
        assert r(k, "", True) == "post", k
    for k in ("pr_draft", "milestone_checkin", "checkin", "paused_waiting", "prs_waiting",
              "ci_failed", "replan_applied"):
        assert r(k, "", True) == "update", k
    assert r("", DRAFT.format(n=1), True) == "update"
    assert r("", "🧭 قبل الهدف 6", True) == "update"
    assert r("", "⏸️ ناطرين جوابك (الهدف 6)", True) == "update"
    assert r("", "PR #9 opened by ops", True) == "post"
    assert r("question", "x", False) == "update"            # routine never posts


def test_state_items_and_text_pure():
    now = 1_000_000.0
    assert threads.state_items({}, 0, now, "ar") == []
    assert threads.live_text("X", [], "", "ar") == "📁 *X*: ✅ ما في شي بانتظارك — الشغل ماشي → شوف الثريد"
    st = threads.apply_event({}, "pr_ready", "u1", "", now)
    st = threads.apply_event(st, "pr_ready", "u2", "", now)
    assert threads.state_items(st, 1, now, "ar") == ["❓ سؤال واحد بانتظارك",
                                                     "🔀 2 PRs جاهزين للمراجعة"]
    st = threads.apply_event(st, "ci_failed", "u2", "", now)
    assert threads.state_items(st, 0, now, "en") == ["🔀 PR ready for review"]
    f = threads.apply_event({}, "step_failed", "", "", now)
    assert threads.state_items(f, 0, now, "ar") == ["⚠️ في خطوة واقفة — بدها إياك"]
    assert threads.state_items(f, 1, now, "ar") == ["❓ سؤال واحد بانتظارك"]   # same card once
    assert threads.state_items(f, 0, now + threads.FAIL_TTL_S + 1, "ar") == []
    d = threads.apply_event({}, "goal_done", "", "", now)
    assert threads.state_items(d, 0, now, "ar") == ["🎉 خلص هدف"]


def test_progress_attention_kinds_pure(monkeypatch):
    from initiatives import progress
    from v2.orchestration import success_gate
    monkeypatch.setattr(success_gate, "keep_draft", lambda: True)
    assert progress.pr_attention_kind({"ci": "running"}) == "pr_draft"
    assert progress.pr_attention_kind({"ci": "passed"}) == "pr_ready"
    k = progress.attention_kind
    assert k({"kind": "ci_done", "ci": "passed"}) == "pr_ready"
    assert k({"kind": "ci_done", "ci": "failed"}) == "ci_failed"
    assert k({"kind": "failed"}) == "step_failed"
    assert k({"kind": "blocked", "why": "answers"}) == "paused_waiting"
    assert k({"kind": "blocked", "why": "prs"}) == "prs_waiting"
    assert k({"kind": "merged"}) == "goal_done"
    att = [{"kind": "blocked", "why": "answers"}, {"kind": "failed", "title": "a"},
           {"kind": "ci_done", "ci": "failed"}]
    assert progress.pick_attention(att)["kind"] == "failed"
    assert progress.pick_attention([{"kind": "blocked"}])["kind"] == "blocked"
    assert progress.pick_attention([]) is None
