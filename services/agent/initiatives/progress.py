"""initiatives/progress.py — project progress updates to the A (+ RACI C/I).

Gap closed (2026-10-26, live project ini_53834d68a0): project specs run in
internal 'epic:' sessions whose pipeline chatter is suppressed, and only the
gates (plan / check-in / done / questions) reached the A — after plan
approval the A heard NOTHING: no "started", no PR link, no merge.

What the A (and C / I per identity.permissions.NOTIFICATION_MATRIX) now gets,
on their LAST-USED channel (chat.actions.last_channel; Slack card / Telegram
/ WhatsApp text), in the user's / project's language, plain wording:

  started    ▶️ Started: <step> (goal 1, step 1/6)       — batched (2 min)
  pr_opened  🔀 PR ready for review: <title> — <link> (repo, goal 1, step 1/6).
             CI: running — a card with [🔀 Open PR] [📊 Project status];
             the Slack card is EDITED when CI finishes (follow-up line on
             Telegram / WhatsApp)
  ci_done    ✅ / ❌ CI line (when no card can be edited)
  merged     ✅ Merged: <step> … + "Goal 1: 2/6 done"
  pr_merged  ✅ Merged: <step> — PR #n (repo) … — ONE per merged PR, sent by
             the merge webhook's durable job (initiatives/merge_sync
             JOB_NOTIFY → announce_pr_merged) within seconds, whatever the
             step's state (in flight / multi-PR / paused project); the step's
             own "merged" line never repeats it (fold_merges). The PR card
             is EDITED to "✅ Merged" (Slack chat.update / Telegram edit).
             Undelivered merge lines are released + retried (bounded), the
             job dead-letters into Ops Attention.
  skipped    ⏭️ Skipped: <step> … + goal progress
  failed     ⚠️ Stopped: <step> — ended without a PR; what the A must do
  blocked    ⏸️ Waiting for merges (PR pile-up) / for your answer

Per project and person: /project notify <project> all|prs|gates|digest|off
(charter_json.progress_notify; default all). Gate cards are NEVER sent from
here (they keep their own path) — no duplicate gate cards.

Durability (no new table — epic_events is the append-only outbox):
  progress_event  one row per detected event; the key is unique per project
                  (checked against every earlier event + the seed) → a
                  restart / a lease-recovered tick never re-announces;
  progress_claim  the keys a flush took — written BEFORE delivery (at most
                  once: a crash mid-send never duplicates a message);
  progress_sent   what reached whom (+ the Slack card ref for the CI edit);
  progress_seed   the first observation of a project that already has history
                  (PRs / merges from before this feature) records its state
                  silently — no flood of old news (the A got one catch-up).
observe() runs inside the project's tick lock; flush() under its own TTL
lock (job_queue.push_lock). Events within BATCH_S (2 min) travel as one
message (durable job initiative.progress, idempotent per time bucket); the
tick flushes anything older as a safety net. Rate limit: RATE_PER_HOUR
messages per person per project (later events fold into the next batch;
"needs you" events are never held back).


initiatives.flag.user_live (same gate as every Projects message).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Optional

import channels as _channels
from initiatives import flag, threads
from observability.logging import get_logger

log = get_logger(__name__)

JOB_FLUSH = "initiative.progress"
EV_EVENT, EV_CLAIM, EV_SENT, EV_SEED = ("progress_event", "progress_claim", "progress_sent",
                                        "progress_seed")
EV_CATCHUP = "progress_catchup"   # a one-off catch-up message (backfill) was sent
BATCH_S = 120
RATE_PER_HOUR = 12
LOCK_TTL_S = 300
DIGEST_HOUR_UTC = 8
MAX_PR_FETCH = 8
MODES = ("all", "prs", "gates", "digest", "off")
CHARTER_KEY = "progress_notify"

IN_FLIGHT = ("dispatched", "executing")
DONE = ("merged", "skipped")
_PRS_KINDS = {"pr_opened", "ci_done", "merged", "pr_merged", "failed", "blocked"}
_NEEDS_YOU = {"failed", "blocked"}
_IMMEDIATE = {"merged", "skipped", "pr_merged"}   # flushed at once (merged card 8 min late)


def _immediate() -> set:
    """+ pr_opened (2026-11-02): the PR card goes out when the PR opens, not
    after the 2-min batch. pr-ready-early off → batched as before."""
    return _IMMEDIATE | {"pr_opened"}
_MERGE_KINDS = {"merged", "pr_merged"}   # the owner's own action: never rate-held, retried
_NOT_HELD = _NEEDS_YOU | _MERGE_KINDS
MAX_RELEASES = 4          # an undelivered merge line is re-sent at most this often
MERGED_PR_PREFIX = "merged_pr:"
# Slack chat.update errors that will never succeed on retry (the card is gone)
_EDIT_PERMANENT = {"message_not_found", "cant_update_message", "channel_not_found",
                   "edit_window_closed", "not_in_channel", "is_archived", "invalid_auth",
                   "account_inactive", "token_revoked", "no_card"}
# C / I: which NOTIFICATION_MATRIX subscriptions (prefix, any scope suffix)
# carry which progress event.
_MATRIX = {"started": ("task_requested",), "pr_opened": ("pr_created",),
           "ci_done": ("pr_created",), "merged": ("pr_merged", "task_completed"),
           "pr_merged": ("pr_merged", "task_completed"),
           "skipped": ("task_completed",), "failed": ("errors", "approval_needed"),
           "blocked": ("errors", "approval_needed"),
           "stacked": ("task_requested",)}
STATUS_OPTIONS = [{"key": "status", "label": "📊 Project status", "style": "",
                   "needs_text": False}]
OPEN_PR_LABEL = "🔀 Open PR"
MERGED_CARD = {"en": "✅ Merged", "ar": "✅ تدمج"}


def merged_card_label(lang: str = "en") -> str:
    """The merged state an edited PR card shows (owner wording, Arabic first)."""
    return MERGED_CARD["ar"] if (lang or "en").startswith("ar") else MERGED_CARD["en"]


def status_options(lang: str = "en") -> list:
    """The 📊 Project status option in the user's language (chat/cards AR table)."""
    from chat.cards import localize_label  # noqa: PLC0415
    return [{**o, "label": localize_label(o["label"], lang)} for o in STATUS_OPTIONS]


def open_pr_label(lang: str = "en") -> str:
    from chat.cards import localize_label  # noqa: PLC0415
    return localize_label(OPEN_PR_LABEL, lang)


def enabled() -> bool:
    return True


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


# ── PURE: what happened ──────────────────────────────────────────────────

def ci_state(check_runs: Optional[list], combined: Optional[dict]) -> str:
    """running | passed | failed | none from GitHub check-runs + the combined
    commit status of the PR head."""
    # Our OWN contexts (squadcode/contract-compliance, the "SquadCode contracts"
    # check run) are not CI: a green contract status must never read as "CI
    # passed" (2026-10-29 Acme Funnels: every card said CI passed, no repo
    # had CI). The combined state is recomputed from the remaining statuses.
    own = re.compile(r"^squadcode([/:]|\s+contracts)", re.I)
    runs = [r for r in (check_runs or []) if isinstance(r, dict)
            and not own.match(str(r.get("name") or ""))]
    combined = combined or {}
    statuses = [x for x in (combined.get("statuses") or []) if isinstance(x, dict)
                and not own.match(str(x.get("context") or ""))]
    if not runs and not statuses:
        return "none"
    bad = {"failure", "timed_out", "cancelled", "action_required", "startup_failure"}
    st = {str(x.get("state") or combined.get("state") or "").lower() for x in statuses}
    if any((r.get("status") or "") != "completed" for r in runs) or "pending" in st:
        return "running"
    if any((r.get("conclusion") or "") in bad for r in runs) or st & {"failure", "error"}:
        return "failed"
    return "passed"


def _pr_num(url: str) -> str:
    tail = (url or "").rstrip("/").rsplit("/", 1)[-1]
    return tail if tail.isdigit() else ""


def _base(m: dict, es: dict, i: int, n: int) -> dict:
    return {"es": int(es.get("id") or 0), "goal": int(m.get("n") or 0), "step": i, "steps": n,
            "title": es.get("title") or "", "repo": es.get("repo") or "",
            "milestone": m.get("id"), "epic_id": m.get("epic_id")}


def spec_urls(es: dict, live: Optional[dict] = None) -> list:
    urls = list(es.get("pr_urls") or [])
    for u in (live or {}).get(int(es.get("id") or 0), []) or []:
        if u and u not in urls:
            urls.append(u)
    return urls


def detect(ms: list, *, live_prs: Optional[dict] = None, prs: Optional[dict] = None,
           reason: str = "", held: Optional[set] = None, quiet: Optional[set] = None,
           infra: Optional[set] = None) -> list:
    """PURE. Every progress event the CURRENT state implies (keys are stable:
    the caller drops the ones already recorded).
    ms = plan_store.tree(); live_prs = {epic_spec_id: [pr urls]} found for
    in-flight specs; prs = {url: {title, sha, ci, merged, closed}} (GitHub);
    reason = this tick's dispatch reason (blocked lines); quiet = failed steps
    being retried automatically (no line); infra = failed steps whose automatic
    infra retries are used up (the 🔁 wording)."""
    prs = prs or {}
    quiet, infra = set(quiet or ()), set(infra or ())
    out: list = []
    for m in ms or []:
        specs = list(m.get("specs") or [])
        n = len(specs)
        done = sum(1 for s in specs if s.get("status") in DONE)
        for i, es in enumerate(specs, start=1):
            st = es.get("status") or ""
            b = _base(m, es, i, n)
            if st in IN_FLIGHT and es.get("spec_id"):
                out.append({**b, "key": f"start:{b['es']}:{es['spec_id']}", "kind": "started"})
            if st in IN_FLIGHT + ("pr_open",):
                for url in spec_urls(es, live_prs):
                    info = prs.get(url) or {}
                    if info.get("merged") or info.get("closed"):
                        continue
                    out.append({**b, "key": f"pr:{url}", "kind": "pr_opened", "url": url,
                                "pr_title": info.get("title") or "", "ci": info.get("ci") or "",
                                "sha": info.get("sha") or "", "spec_id": es.get("spec_id") or ""})
                    if info.get("ci") in ("passed", "failed") and info.get("sha"):
                        out.append({**b, "key": f"ci:{url}:{info['sha']}:{info['ci']}",
                                    "kind": "ci_done", "url": url, "ci": info["ci"],
                                    "pr_title": info.get("title") or "", "spec_id": es.get("spec_id") or ""})
            elif st == "merged":
                out.append({**b, "key": f"merged:{b['es']}", "kind": "merged", "done": done,
                            "urls": list(es.get("pr_urls") or [])})
            elif st == "skipped":
                out.append({**b, "key": f"skipped:{b['es']}", "kind": "skipped", "done": done})
            elif st in ("failed", "blocked"):
                if st == "failed" and int(es.get("id") or 0) in quiet:
                    continue
                from initiatives import bounds_modify as _bm  # noqa: PLC0415 — its card says it
                if _bm.quiet_blocked(es):
                    continue
                ev = {**b, "key": f"failed:{b['es']}:{es.get('spec_id') or ''}", "kind": "failed"}
                if st == "failed" and int(es.get("id") or 0) in infra:
                    ev["infra"] = True
                out.append(ev)
        if m.get("status") == "complete" or not specs:
            continue
        if reason == "prs_piling_up":
            open_ = [s for s in specs if s.get("status") == "pr_open"]
            sig = ",".join(str(s.get("id")) for s in open_)
            urls = [u for s in open_ for u in (s.get("pr_urls") or [])]
            out.append({"key": f"blocked:prs:{m.get('id')}:{sig}", "kind": "blocked",
                        "why": "prs", "goal": int(m.get("n") or 0), "urls": urls,
                        "count": len(open_), "epic_id": m.get("epic_id")})
        elif reason == "waiting_on_answers":
            ids = sorted(int(x) for x in (held or set()))
            out.append({"key": f"blocked:answers:{m.get('id')}:{','.join(map(str, ids))}",
                        "kind": "blocked", "why": "answers", "goal": int(m.get("n") or 0),
                        "count": len(ids), "epic_id": m.get("epic_id")})
        break  # later milestones have not started; blocked lines = the current one
    return out


def has_history(ms: list) -> bool:
    """A project with PRs / merges from before this feature (seeded silently)."""
    return any((s.get("status") in DONE + ("pr_open",)) or s.get("pr_urls")
               for m in ms or [] for s in m.get("specs") or [])


# ── PURE: who gets what ──────────────────────────────────────────────────

def matrix_allows(role: str, kind: str) -> bool:
    from identity.permissions import NOTIFICATION_MATRIX  # noqa: PLC0415
    subs = NOTIFICATION_MATRIX.get(role or "", [])
    return any(s.startswith(p) for s in subs for p in _MATRIX.get(kind, ()))


def wants(mode: str, letter: str, role: str, kind: str) -> bool:
    mode = mode if mode in MODES else "all"
    if mode in ("off", "digest"):
        return False
    if mode == "prs" and kind not in _PRS_KINDS:
        return False
    if mode == "gates" and kind not in _NEEDS_YOU:
        return False
    if letter != "A" and not matrix_allows(role, kind):
        return False
    return True


def mode_for(ini: dict, user_id: str) -> str:
    v = ((ini or {}).get("charter_json") or {}).get(CHARTER_KEY) or {}
    m = str((v if isinstance(v, dict) else {}).get(user_id) or "all")
    return m if m in MODES else "all"


# ── PURE: wording (plain, non-technical) ─────────────────────────────────

_CI_EN = {"running": "running ⏳", "passed": "passed ✅", "failed": "failed ❌",
          "none": "not set up", "": "checking…"}
_CI_AR = {"running": "شغّال ⏳", "passed": "نجح ✅", "failed": "فشل ❌",
          "none": "مش مركّب", "": "عم نتحقق…"}


def ci_label(state: str, lang: str) -> str:
    return (_CI_AR if (lang or "en").startswith("ar") else _CI_EN).get(state or "", state)


def _where(ev: dict, lang: str) -> str:
    return _t(f"goal {ev.get('goal')}, step {ev.get('step')}/{ev.get('steps')}",
              f"الهدف {ev.get('goal')}، الخطوة {ev.get('step')}/{ev.get('steps')}", lang)


def _goal_line(ev: dict, lang: str) -> str:
    return _t(f"Goal {ev.get('goal')}: {ev.get('done')}/{ev.get('steps')} done",
              f"الهدف {ev.get('goal')}: خلص {ev.get('done')}/{ev.get('steps')}", lang)


def pr_card_body(ev: dict, lang: str, ci: Optional[str] = None) -> tuple:
    """(base text, CI line) of a PR card — the CI line is what gets edited."""
    title = ev.get("pr_title") or ev.get("title") or ""
    state = ev.get("ci") if ci is None else ci
    from v2.orchestration.success_gate import keep_draft  # noqa: PLC0415 — B3 (2026-11-02)
    draft = (state != "passed" and keep_draft()) or bool(ev.get("hold"))   # + pr-ready-requires-gate
    base = _t(f"🔀 {'PR opened as a draft — ⚠️ build not verified yet' if draft else 'PR ready for review'}"
              f": {title} — {ev.get('url')} ({ev.get('repo')}, {_where(ev, lang)}).",
              f"🔀 {'انفتح PR كمسودة — ⚠️ البناء ما تجرّب لسا' if draft else 'في PR جاهز للمراجعة'}"
              f": {title} — {ev.get('url')} ({ev.get('repo')}، {_where(ev, lang)}).", lang)
    if ev.get("hold"):   # the gate's own reason, already in the reader's language (gate_hold_line)
        base = base + "\n⚠️ " + str(ev["hold"])
    return base, _t(f"CI: {ci_label(state, lang)}", f"الفحوصات (CI): {ci_label(state, lang)}",
                    lang)


def line(ev: dict, lang: str) -> str:
    k = ev.get("kind")
    title = ev.get("title") or ""
    if k == "started":
        return _t(f"▶️ Started: {title} ({_where(ev, lang)})",
                  f"▶️ بلّشنا: {title} ({_where(ev, lang)})", lang)
    if k == "pr_opened":
        base, ci = pr_card_body(ev, lang)
        return f"{base} {ci}"
    if k == "ci_done":
        what = f"{ev.get('repo')} PR #{_pr_num(ev.get('url') or '')}"
        name = ev.get("pr_title") or title
        if ev.get("ci") == "passed" and ev.get("hold"):   # green CI ≠ ready
            return _t(f"⏳ CI passed: {name} ({what}) — but the PR stays a draft, not ready to merge yet: "
                      f"{ev['hold']} {ev.get('url')}",
                      f"⏳ الفحوصات نجحت: {name} ({what}) — بس الـPR لسا مسودة ومش جاهز للدمج: "
                      f"{ev['hold']} {ev.get('url')}", lang)
        if ev.get("ci") == "passed":
            return _t(f"✅ CI passed: {name} ({what}) — ready for you to review and merge: "
                      f"{ev.get('url')}",
                      f"✅ الفحوصات نجحت: {name} ({what}) — جاهز تراجعه وتدمجه: {ev.get('url')}",
                      lang)
        return _t(f"❌ CI failed: {name} ({what}) — please don't merge yet; open the PR to see "
                  f"which check failed: {ev.get('url')}",
                  f"❌ الفحوصات فشلت: {name} ({what}) — لا تدمجه هلق؛ افتح الـPR لتشوف أي فحص "
                  f"فشل: {ev.get('url')}", lang)
    if k == "merged":
        return _t(f"✅ Merged: {title} ({_where(ev, lang)})",
                  f"✅ اندمج: {title} ({_where(ev, lang)})", lang) + "\n" + _goal_line(ev, lang)
    if k == "pr_merged":
        num = _pr_num(ev.get("url") or "")
        what = f"PR #{num} ({ev.get('repo')})" if num else f"PR ({ev.get('repo')})"
        if not ev.get("step"):        # a project PR no step owns (repair / follow-up)
            return _t(f"✅ Merged: {what}", f"✅ اندمج: {what}", lang)
        out = _t(f"✅ Merged: {title} — {what} ({_where(ev, lang)})",
                 f"✅ اندمج: {title} — {what} ({_where(ev, lang)})", lang)
        if ev.get("step_done"):
            return out + "\n" + _goal_line(ev, lang)
        if ev.get("multi"):
            return out + "\n" + _t("⏳ This step still has another PR to merge.",
                                   "⏳ لسّا في PR تاني لهالخطوة لازم ينْدمج.", lang)
        return out
    if k == "skipped":
        return _t(f"⏭️ Skipped: {title} ({_where(ev, lang)}) — dropped from the goal as you "
                  "answered.",
                  f"⏭️ انتخطّى: {title} ({_where(ev, lang)}) — انشال من الهدف حسب جوابك.",
                  lang) + "\n" + _goal_line(ev, lang)
    if k == "failed" and ev.get("infra"):
        return _t(f"⚠️ Paused: {title} ({_where(ev, lang)}) — it couldn't start because of a "
                  "temporary problem on our side (not your code); automatic retries didn't "
                  "help and our team is on it. What you need to do: press 🔁 Try again on "
                  "the card I sent you.",
                  f"⚠️ موقّفة: {title} ({_where(ev, lang)}) — ما قدرت تبلّش بسبب مشكلة مؤقتة "
                  "عنّا (مش بالكود تبعك)؛ المحاولات التلقائية ما زبطت وفريقنا عم يشتغل عليها. "
                  "المطلوب منك: اكبس «🔁 جرّب مرة تانية» عالبطاقة اللي بعتلك ياها.", lang)
    if k == "failed":
        return _t(f"⚠️ Stopped: {title} ({_where(ev, lang)}) — it ended without a pull request. "
                  "What you need to do: answer the question I sent you — 'skip' to drop this "
                  "step, or tell me what to change and I'll try again.",
                  f"⚠️ وقفت: {title} ({_where(ev, lang)}) — خلصت بدون PR. المطلوب منك: جاوب "
                  "عالسؤال اللي بعتلك ياه — «⏭️ تخطّى» لنشيل هالخطوة، أو قلّي شو نغيّر ومنجرّب كمان "
                  "مرة.", lang)
    if k == "stacked":
        return stacked_line(ev, lang)
    if k == "blocked" and ev.get("why") == "prs":
        links = "\n".join(f"• {u}" for u in ev.get("urls") or [])
        return _t(f"⏸️ Waiting for merges (goal {ev.get('goal')}): {ev.get('count')} pull requests "
                  "are open, so I won't start new steps until some are merged. What you need to "
                  "do: review and merge them.",
                  f"⏸️ ناطرين الدمج (الهدف {ev.get('goal')}): في {ev.get('count')} PR مفتوحين، "
                  "فما رح أبلّش خطوات جديدة لحتى ينْدمج شي منهم. المطلوب منك: راجعهم وادمجهم.",
                  lang) + (f"\n{links}" if links else "")
    if k == "blocked":
        return _t(f"⏸️ Waiting for your answer (goal {ev.get('goal')}): {ev.get('count')} step(s) "
                  "need a decision from you before they can start — see the question card I sent.",
                  f"⏸️ ناطرين جوابك (الهدف {ev.get('goal')}): في {ev.get('count')} خطوة بدها قرار "
                  "منك قبل ما تبلّش — شوف بطاقة السؤال اللي بعتلك ياها.", lang)
    return ""


def stacked_line(ev: dict, lang: str) -> str:
    """2026-11-02 (initiatives/stack.py): a step built on top of an unmerged PR."""
    title, base = ev.get("title") or "", ev.get("base_title") or ""
    num = _pr_num(ev.get("base_url") or "")
    pr = f"PR #{num}" if num else "PR"
    why = ev.get("why")
    if why == "started":
        return _t(f"🧱 Started: {title} ({_where(ev, lang)}) — on top of «{base}» ({pr}), which is "
                  "still waiting for your merge, so nothing waits. Its PR points at that PR's "
                  "branch; when you merge "
                  f"{pr} I move it to the main branch myself. Merge {pr} first.",
                  f"🧱 بلّشنا: {title} ({_where(ev, lang)}) — فوق «{base}» ({pr}) اللي لسّا ناطر "
                  "دمجك، فما في انتظار. الـPR تبعها مبني على فرع هيداك الـPR؛ لما تدمج "
                  f"{pr} بنقله لحالي عالفرع الأساسي. ادمج {pr} أول.", lang)
    if why == "rerun":
        return _t(f"🔁 Redoing: {title} ({_where(ev, lang)}) — it was built on «{base}» ({pr}), "
                  "which was closed or no longer fits, so I'm redoing it on the main branch. "
                  "Nothing needed from you.",
                  f"🔁 عم نعيدها: {title} ({_where(ev, lang)}) — كانت مبنية فوق «{base}» ({pr}) "
                  "اللي تسكّر أو ما عاد يركب، فعم نعيدها عالفرع الأساسي. ما مطلوب منك شي.", lang)
    if why == "changes":
        return _t(f"ℹ️ {pr} («{base}») has change requests. «{title}» is built on top of it — "
                  f"I'll re-check it when {pr} is updated and merged (and redo it if it no longer "
                  "fits). Nothing else needed from you.",
                  f"ℹ️ في طلبات تعديل على {pr} («{base}»). «{title}» مبنية فوقه — بفحصها من جديد "
                  f"لما يتعدّل {pr} وينْدمج (وبعيدها إذا ما عادت تركب). ما مطلوب منك شي تاني.",
                  lang)
    return ""


def pr_attention_kind(ev: dict) -> str:
    """PURE (2026-11-03). A PR card: 'pr_ready' only when it is really ready for
    review (not a draft with an untested build)."""
    from v2.orchestration.success_gate import keep_draft  # noqa: PLC0415
    return "pr_draft" if ev.get("ci") != "passed" and keep_draft() else "pr_ready"


def attention_kind(ev: dict) -> str:
    """PURE (2026-11-03). The live-pointer kind of an attention progress event
    (threads.pointer_role): a CI pass / failed step / goal done may bump it; a
    CI failure or «paused waiting your answer / merges» only updates it."""
    k = ev.get("kind")
    if k == "ci_done":
        return "pr_ready" if ev.get("ci") == "passed" else "ci_failed"
    if k == "failed":
        return "step_failed"
    if k == "blocked":
        return "prs_waiting" if ev.get("why") == "prs" else "paused_waiting"
    if k in ("merged", "skipped", "pr_merged"):
        return "goal_done"
    return "progress"


def pick_attention(att: list) -> Optional[dict]:
    """PURE (2026-11-03). Of a batch's attention events, the one the pointer is
    about: an owner-actionable one first (the last of them), else the last."""
    if not att:
        return None
    from initiatives import threads as _th  # noqa: PLC0415
    post = [e for e in att if _th.pointer_role(attention_kind(e), "", True) == "post"]
    return (post or att)[-1]


def attention_event(ev: dict) -> bool:
    """PURE (2026-11-01). A progress event the owner must SEE outside the
    project thread: CI result, a failed / blocked step, or a merge that
    completes its goal. Started / mid-goal merges stay thread-only."""
    k = ev.get("kind")
    if k in ("ci_done", "failed", "blocked"):
        return True
    if k in ("merged", "skipped") or (k == "pr_merged" and ev.get("step_done")):
        try:
            return bool(ev.get("steps")) and int(ev.get("done") or 0) >= int(ev.get("steps"))
        except (TypeError, ValueError) as e:
            log.debug("project_progress_attention_bad_counts", error=str(e)[:120])
            return False
    return False


def header(ini: dict, lang: str) -> str:
    return f"📁 {(ini or {}).get('name') or (ini or {}).get('id') or ''}"


def batch_text(ini: dict, events: list, lang: str) -> str:
    body = [x for x in (line(e, lang) for e in events) if x]
    return "\n".join([header(ini, lang)] + body) if body else ""


def drop_shadowed(events: list) -> list:
    """A PR announced in the same batch as its final CI: one card showing the
    CI result (no extra CI line)."""
    pr_urls = {e.get("url") for e in events if e.get("kind") == "pr_opened"}
    final = {e.get("url"): e.get("ci") for e in events if e.get("kind") == "ci_done"}
    out = []
    for e in events:
        if e.get("kind") == "ci_done" and e.get("url") in pr_urls:
            continue
        if e.get("kind") == "pr_opened" and final.get(e.get("url")):
            e = {**e, "ci": final[e.get("url")]}
        out.append(e)
    return out


def fold_merges(events: list, sent_keys: set) -> tuple:
    """PURE. One merge = one line: a PR line (pr_merged) and its step's line
    (merged) never both reach the person. Returns (events to send, keys
    done silently).
      * step line + its PR line in the same batch → the step line (it has
        the goal progress);
      * the step line was already sent → the late PR line is silent;
      * every PR of the step was already announced → the step line is silent.
    """
    batch_steps = {e.get("es") for e in events if e.get("kind") == "merged"}
    out, silent = [], []
    for e in events:
        k = e.get("kind")
        if k == "pr_merged" and (e.get("es") in batch_steps
                                 or f"merged:{e.get('es')}" in sent_keys):
            silent.append(e["key"])
            continue
        if k == "merged":
            urls = [u for u in e.get("urls") or [] if u]
            if urls and all(f"{MERGED_PR_PREFIX}{u}" in sent_keys for u in urls):
                silent.append(e["key"])
                continue
        out.append(e)
    return out, silent


def digest_text(ini: dict, ms: list, events: list, lang: str) -> str:
    """Daily digest: where the goals are + the last 24 h + what needs the person."""
    name = (ini or {}).get("name") or (ini or {}).get("id")
    lines = [_t(f"🗞️ Daily update: {name}", f"🗞️ ملخص اليوم: {name}", lang)]
    for m in ms or []:
        specs = m.get("specs") or []
        if not specs:
            continue
        done = sum(1 for s in specs if s.get("status") in DONE)
        lines.append(_t(f"Goal {m.get('n')}: {done}/{len(specs)} done — {m.get('title')}",
                        f"الهدف {m.get('n')}: خلص {done}/{len(specs)} — {m.get('title')}", lang))
        if m.get("status") != "complete":
            break
    c = {k: sum(1 for e in events if e.get("kind") == k)
         for k in ("started", "pr_opened", "merged")}
    lines.append(_t(f"Last 24 h: {c['started']} step(s) started, {c['pr_opened']} PR(s) opened, "
                    f"{c['merged']} merged.",
                    f"آخر 24 ساعة: بلّشت {c['started']} خطوة، انفتح {c['pr_opened']} PR، اندمج "
                    f"{c['merged']}.", lang))
    open_prs = [u for m in ms or [] for s in m.get("specs") or []
                if s.get("status") == "pr_open" for u in s.get("pr_urls") or []]
    if open_prs:
        lines.append(_t("Waiting for your review:", "ناطرين مراجعتك:", lang))
        lines.extend(f"• {u}" for u in open_prs[:10])
    for e in [e for e in events if e.get("kind") in _NEEDS_YOU][-3:]:
        lines.append(line(e, lang))
    return "\n".join(lines)


# ── storage (epic_events outbox) ─────────────────────────────────────────

def _epic_ids(tenant_id: str, iid: str) -> list:
    from initiatives import plan_store  # noqa: PLC0415
    return [e["id"] for e in plan_store.epics_of(tenant_id, iid)]


def _rows(epic_ids: list, kind: str) -> list:
    from initiatives import plan_store  # noqa: PLC0415
    out = []
    for r in plan_store.events_for(epic_ids, kind):
        d = r.get("data_json") or {}
        if isinstance(d, str):
            try:
                d = json.loads(d)
            except ValueError:
                log.debug("project_progress_bad_row", kind=kind)
                continue
        out.append(d if isinstance(d, dict) else {})
    return out


def ledger(epic_ids: list) -> dict:
    events = _rows(epic_ids, EV_EVENT)
    seeds = _rows(epic_ids, EV_SEED)
    claims = _rows(epic_ids, EV_CLAIM)
    sent = _rows(epic_ids, EV_SENT)
    known = {e.get("key") for e in events} | {k for s in seeds for k in s.get("keys") or []}
    # a claim row takes keys; a release row (undelivered merge line) gives them
    # back — claimed = taken more often than released
    taken: dict = {}
    released: dict = {}
    for c in claims:
        for k in c.get("keys") or []:
            taken[k] = taken.get(k, 0) + 1
        for k in c.get("release") or []:
            released[k] = released.get(k, 0) + 1
    claimed = {k for k, n in taken.items() if n > released.get(k, 0)}
    sent_keys = {k for s in sent for k in s.get("keys") or []}
    return {"events": events, "seeded": bool(seeds), "known": known, "claimed": claimed,
            "released": released, "sent": sent, "sent_keys": sent_keys}


def _record(epic_id: int, kind: str, data: dict) -> None:
    from initiatives import plan_store  # noqa: PLC0415
    plan_store.event(int(epic_id), kind, data)


# ── GitHub reads (PR title / head / CI) ──────────────────────────────────

def pr_info(url: str, http: Any = None) -> dict:
    """{title, sha, merged, closed, ci} of one PR; {} when unknown."""
    from v2.epics import merge_watch  # noqa: PLC0415
    parsed = merge_watch.parse_pr_url(url)
    if not parsed:
        return {}
    full, number = parsed
    import httpx  # noqa: PLC0415
    client = http or httpx.Client(timeout=20.0)
    try:
        tok = merge_watch._token_for(full)
        h = {"Accept": "application/vnd.github+json"}
        if tok:
            h["Authorization"] = f"token {tok}"
        r = client.get(f"https://api.github.com/repos/{full}/pulls/{number}", headers=h)
        if r.status_code != 200:
            return {}
        pr = r.json() or {}
        sha = (pr.get("head") or {}).get("sha") or ""
        out = {"title": pr.get("title") or "", "sha": sha, "merged": bool(pr.get("merged")),
               "closed": pr.get("state") == "closed" and not pr.get("merged"), "ci": ""}
        if sha:
            cr = client.get(f"https://api.github.com/repos/{full}/commits/{sha}/check-runs",
                            headers=h)
            st = client.get(f"https://api.github.com/repos/{full}/commits/{sha}/status",
                            headers=h)
            if cr.status_code == 200 and st.status_code == 200:
                out["ci"] = ci_state((cr.json() or {}).get("check_runs"), st.json() or {})
        return out
    except Exception as e:  # noqa: BLE001 — unknown → no CI change reported
        log.warning("project_progress_pr_info_failed", error=str(e)[:200])
        return {}
    finally:
        if http is None:
            client.close()


def live_prs(ms: list) -> dict:
    """PR urls an in-flight spec already opened (the epic-spec row learns them
    only when its session completes — the PR is ready for review earlier)."""
    from v2.epics import driver  # noqa: PLC0415
    out: dict = {}
    for m in ms or []:
        for es in m.get("specs") or []:
            if es.get("status") in IN_FLIGHT and es.get("spec_id"):
                urls = driver.pr_urls_from_spec(es["spec_id"])
                if urls:
                    out[int(es["id"])] = urls
    return out


def urls_to_check(ms: list, live: dict) -> list:
    urls: list = []
    for m in ms or []:
        for es in m.get("specs") or []:
            if es.get("status") in IN_FLIGHT + ("pr_open",):
                urls.extend(u for u in spec_urls(es, live) if u not in urls)
    return urls[:MAX_PR_FETCH]


# ── observe (inside the tick lock) ───────────────────────────────────────

async def observe(tenant_id: str, iid: str, *, tick_out: Optional[dict] = None,
                  send: bool = True) -> dict:
    """Detect new progress events, record them durably, flush what is due.
    Never raises."""
    out: dict = {"new": 0, "seeded": False}
    try:
        from initiatives import plan_store  # noqa: PLC0415
        ms = plan_store.tree(tenant_id, iid)
        if not ms:
            return out
        eids = _epic_ids(tenant_id, iid)
        led = ledger(eids)
        live = await asyncio.to_thread(live_prs, ms)
        prs = {}
        for url in urls_to_check(ms, live):
            prs[url] = await asyncio.to_thread(pr_info, url)
        reason = (tick_out or {}).get("reason") or ""
        held = plan_store.open_spec_questions(tenant_id, iid) \
            if reason == "waiting_on_answers" else set()
        # 2026-10-29: a step retried automatically after a transient infra
        # failure is not "⚠️ Stopped" (initiatives/transient.py)
        try:
            from initiatives import transient  # noqa: PLC0415
            quiet, infra = transient.quiet_ids(ms), transient.infra_ids(ms)
        except Exception as e:  # noqa: BLE001
            log.warning("project_progress_transient_failed", error=str(e)[:200])
            quiet, infra = set(), set()
        evs = detect(ms, live_prs=live, prs=prs, reason=reason, held=held, quiet=quiet,
                     infra=infra)
        anchor = ms[0]["epic_id"]
        if not led["seeded"]:
            if has_history(ms):
                # progress from before this feature: remembered silently
                # (the A got one catch-up message instead of old news). After
                # a catch-up that said "CI: running", the CI result still
                # comes as a follow-up line.
                caught_up = bool(_rows(eids, EV_CATCHUP))
                keys = [e["key"] for e in evs
                        if not (caught_up and e["kind"] == "ci_done")]
                _record(anchor, EV_SEED, {"keys": keys, "t": time.time()})
                out["seeded"] = True
                log.info("project_progress_seeded", tenant_id=tenant_id, initiative_id=iid,
                         keys=len(evs))
                return out
            _record(anchor, EV_SEED, {"keys": [], "t": time.time()})
        now = time.time()
        seen: set = set()
        kinds: set = set()
        for e in evs:
            if e["key"] in led["known"] or e["key"] in seen:
                continue
            seen.add(e["key"])
            kinds.add(e.get("kind"))
            _record(e.get("epic_id") or anchor, EV_EVENT, {**e, "t": now})
        out["new"] = len(seen)
        now_due = bool(kinds & _immediate())
        if seen:
            log.info("project_progress_events", tenant_id=tenant_id, initiative_id=iid,
                     n=len(seen), immediate=now_due)
            if not (now_due and send):
                schedule_flush(tenant_id, iid, delay_s=0 if now_due else BATCH_S)
        if send:
            # a merge is the owner's own action — he hears the result now,
            # not after the 2-minute batch window
            out["flush"] = await flush(tenant_id, iid, min_age_s=0 if now_due else BATCH_S)
            if now_due and (out["flush"] or {}).get("skipped") == "locked":
                # another flush holds the lock: never leave a merge line for
                # the next 5-minute tick
                schedule_flush(tenant_id, iid, delay_s=5, now=True)
            out["digest"] = await maybe_digest(tenant_id, iid, ms=ms)
    except Exception as e:  # noqa: BLE001 — progress never breaks the tick
        log.warning("project_progress_observe_failed", tenant_id=tenant_id, initiative_id=iid,
                    error=str(e)[:300])
        out["error"] = str(e)[:200]
    return out


def schedule_flush(tenant_id: str, iid: str, *, delay_s: float = BATCH_S,
                   now: bool = False) -> Optional[dict]:
    """now=True: flush without the batch window (a merge line waiting behind
    a busy flush lock)."""
    try:
        from job_queue import durable as dq  # noqa: PLC0415
        bucket = int((time.time() + delay_s) // (10 if now else BATCH_S))
        payload = {"tenant_id": tenant_id, "initiative_id": iid}
        if now:
            payload["now"] = True
        return dq.enqueue(JOB_FLUSH, payload,
                          idempotency_key=f"{JOB_FLUSH}:{iid}:{'now:' if now else ''}{bucket}",
                          tenant_id=tenant_id, max_attempts=2, delay_s=delay_s)
    except Exception as e:  # noqa: BLE001 — the next tick flushes anyway
        log.warning("project_progress_enqueue_failed", initiative_id=iid, error=str(e)[:200])
        return None


# ── recipients + delivery ────────────────────────────────────────────────

def recipients(tenant_id: str, iid: str) -> list:
    """[(user, letter)] — the A of plan_approval first, then C, then I."""
    from initiatives import store  # noqa: PLC0415
    cell = store.resolve_cell(tenant_id, "initiative", iid, "plan_approval")
    order = [(cell.get("A"), "A")] + [(u, "C") for u in cell.get("C") or []] + \
        [(u, "I") for u in cell.get("I") or []]
    out, seen = [], set()
    for uid, letter in order:
        if not uid or uid in seen or uid == "squad":
            continue
        seen.add(uid)
        u = store.get_user(uid, tenant_id)
        if u:
            out.append((u, letter))
    return out


def _project_lang(ini: dict) -> str:
    from initiatives import lang as ilang  # noqa: PLC0415
    return ilang.project(ini) or "en"


def _user_lang(tenant_id: str, user: dict, ini: dict) -> str:
    """initiatives/lang.resolve: preferred → project → last-used."""
    from initiatives import lang as ilang  # noqa: PLC0415
    return ilang.resolve(tenant_id, user, ini)


def _pr_card(body: str, url: str, aid: str, lang: str = "en", options: Optional[list] = None):
    """The PR card, channel-neutral: body (+ the PR link) and [📊 Project status]
    (+ the owner's 🔁 / ⛔). Add-ons render the link as a button."""
    from chat.cards import Button, Card  # noqa: PLC0415
    text = body if (not url or url in body) else f"{body}\n🔀 {open_pr_label(lang)}: {url}"
    opts = options or (status_options(lang) if aid else [])
    return Card(kind="progress", text=text, lang=lang,
                actions=[Button(**{k: o[k] for k in ("key", "label", "style", "needs_text", "row") if k in o})
                         for o in opts])


def status_action(tenant_id: str, user: dict, iid: str, body: str, lang: str,
                  extra: Optional[list] = None, ui: Optional[dict] = None) -> str:
    """A reusable personal 📊 Project status button (chat/ui kind 'progress'); extra = the
    owner's 🔁 redo-with-note / ⛔ pause options on a PR card (initiatives/step_redo.py)."""
    try:
        from chat import repo  # noqa: PLC0415
        return repo.create_action(
            tenant_id=tenant_id, actor_user_id=user["id"], kind="progress", initiative_id="",
            decision_id=None, options=status_options(lang) + list(extra or []),
            subject={"body": body[:6000], "lang": lang, "ui": {"iid": iid, **(ui or {})},
                     "origin": {"tenant_id": tenant_id, "user_id": user["id"], "channel": "",
                                "phone": "", "chat_id": "", "lang": lang}})
    except Exception as e:  # noqa: BLE001 — the card still has Open PR
        log.warning("project_progress_status_action_failed", error=str(e)[:200])
        return ""




async def deliver(tenant_id: str, user: dict, text: str, *, url: str = "", aid: str = "",
                  lang: str = "en", options: Optional[list] = None) -> dict:
    """Last-used channel first (an add-on's PR card, else the web outbox).
    Returns {channel, chat_id, ts}; raises ApproverUnreachable."""
    from chat import actions as chat_actions  # noqa: PLC0415
    from initiatives import notify  # noqa: PLC0415
    from v2 import approver_delivery  # noqa: PLC0415
    prefer = chat_actions.last_channel(tenant_id, user["id"])
    card = _pr_card(text, url, aid, lang, options) if url else None
    d = await approver_delivery.deliver(notify._approver(user, tenant_id), text=text if card is None else card.text,
                                        card=card, action_id=aid, prefer=prefer)
    return {"channel": d.channel, "chat_id": d.dm_channel or d.target, "ts": d.ts or ""}


async def _edit_card(tenant_id: str, card: dict, text: str) -> bool:
    """Re-render a delivered PR card through the add-on that delivered it."""
    try:
        import channels as _channels  # noqa: PLC0415
        adapter = _channels.adapter_for(card.get("channel") or "")
        if adapter is None or not _channels.registry.has_hook(card.get("channel") or "", "update_card")                 or not card.get("chat_id") or not card.get("ts"):
            return False
        return bool(await adapter.update_card(
            tenant_id=tenant_id, delivery=card, text=text,
            card=_pr_card(text, card.get("url") or "", card.get("aid") or "", card.get("lang") or "en"),
            action_id=card.get("aid") or ""))
    except Exception as e:  # noqa: BLE001 — fall back to a follow-up line
        log.warning("project_progress_card_edit_failed", error=str(e)[:200])
        return False


def _cards_of(sent: list, user_id: str) -> dict:
    out: dict = {}
    for s in sent:
        if s.get("user_id") == user_id:
            out.update(s.get("cards") or {})
    return out


def sent_last_hour(sent: list, user_id: str, now: float) -> int:
    return sum(int(s.get("messages") or 0) for s in sent
               if s.get("user_id") == user_id and not s.get("digest")
               and now - float(s.get("t") or 0) < 3600)


def _lock(iid: str, holder: str, *, release: bool = False) -> bool:
    try:
        from job_queue import push_lock  # noqa: PLC0415
        name = f"{JOB_FLUSH}:{iid}"
        if release:
            return push_lock.release(name, holder)
        return push_lock.try_acquire(name, holder, LOCK_TTL_S)
    except Exception as e:  # noqa: BLE001 — fail closed (the next flush sends)
        log.warning("project_progress_lock_failed", initiative_id=iid, error=str(e)[:200])
        return False


@threads.scoped(iid_arg="iid")   # 2026-10-30: progress lines + PR cards in the project's thread
async def flush(tenant_id: str, iid: str, *, min_age_s: float = 0,
                now: Optional[float] = None, add: Optional[list] = None) -> dict:
    """Send every pending event (one text message + one card per PR, per
    person). Due when the OLDEST pending event is ≥ min_age_s old (so steps
    started within the window travel together). add = events to record
    first (under the same lock, once per key). Never raises.
    out["undelivered"] = merge-line keys that failed and were released for a
    retry; out["cards_failed"] = PR urls whose card could not be edited."""
    out: dict = {"sent": 0, "pending": 0, "undelivered": [], "cards_failed": []}
    holder = f"flush:{os.getpid()}:{time.time_ns()}"
    if not _lock(iid, holder):
        out["skipped"] = "locked"
        return out
    try:
        return await _flush(tenant_id, iid, min_age_s=min_age_s, now=now, out=out, add=add)
    except Exception as e:  # noqa: BLE001
        log.warning("project_progress_flush_failed", tenant_id=tenant_id, initiative_id=iid,
                    error=str(e)[:300])
        out["error"] = str(e)[:200]
        return out
    finally:
        _lock(iid, holder, release=True)


async def _flush(tenant_id: str, iid: str, *, min_age_s: float, now: Optional[float],
                 out: dict, add: Optional[list] = None) -> dict:
    from initiatives import store  # noqa: PLC0415
    now = time.time() if now is None else now
    eids = _epic_ids(tenant_id, iid)
    if not eids:
        return out
    led = ledger(eids)
    fresh = [e for e in add or [] if e.get("key") and e["key"] not in led["known"]]
    for e in fresh:
        _record(e.get("epic_id") or eids[0], EV_EVENT, {**e, "t": now})
    if fresh:
        led = ledger(eids)
    pending, keys = [], set()
    for e in led["events"]:   # one per key (two observers can record the same key)
        if e.get("key") not in led["claimed"] and e.get("key") not in keys:
            keys.add(e.get("key"))
            pending.append(e)
    out["pending"] = len(pending)
    if not pending:
        return out
    oldest = min(float(e.get("t") or now) for e in pending)
    if min_age_s and now - oldest < min_age_s - 5:
        out["skipped"] = "batching"
        return out
    ini = store.get(tenant_id, iid) or {"id": iid}
    if ini.get("archived_at"):   # archived: hidden, no updates (alembic 101)
        out["skipped"] = "archived"
        return out
    people = recipients(tenant_id, iid)
    urgent = any(e.get("kind") in _NOT_HELD for e in pending)   # a merge is never held
    if people and not urgent and all(
            sent_last_hour(led["sent"], u["id"], now) >= RATE_PER_HOUR for u, _ in people):
        out["skipped"] = "rate_limited"   # folded into the next batch
        return out
    _record(eids[0], EV_CLAIM, {"keys": [e["key"] for e in pending], "t": now})  # at most once
    events, silent = fold_merges(sorted(pending, key=lambda e: float(e.get("t") or 0)),
                                 led["sent_keys"])
    events = drop_shadowed(events)
    if silent:
        out["folded"] = len(silent)
        _record(eids[0], EV_SENT, {"user_id": "", "keys": silent, "t": now, "messages": 0,
                                   "folded": True})
    plang = _project_lang(ini)
    for user, letter in people:
        res = await _send_to(tenant_id, ini, user, letter, events, led, plang, now,
                             anchor=eids[0])
        out["sent"] += res.get("messages", 0)
        out["undelivered"] += [k for k in res.get("undelivered") or []
                               if k not in out["undelivered"]]
        out["cards_failed"] += [u for u in res.get("cards_failed") or []
                                if u not in out["cards_failed"]]
    return out


async def _send_to(tenant_id: str, ini: dict, user: dict, letter: str, events: list,
                   led: dict, plang: str, now: float, *, anchor: int) -> dict:
    res: dict = {"messages": 0, "undelivered": [], "cards_failed": []}
    mode = mode_for(ini, user["id"])
    mine = [e for e in events if wants(mode, letter, user.get("role") or "", e.get("kind"))]
    if not mine:
        return res
    if not flag.user_live(tenant_id, user["id"]):
        log.info("project_progress_suppressed", tenant_id=tenant_id, initiative_id=ini.get("id"),
                 user_id=user["id"], n=len(mine))
        return res
    lang = _user_lang(tenant_id, user, ini)
    cards_before = _cards_of(led["sent"], user["id"])
    text_events, card_events, done_keys, errors = [], [], [], []
    for e in mine:
        if e.get("kind") == "pr_opened":
            card_events.append(e)
            continue
        card = cards_before.get(e.get("url")) or {}
        if e.get("kind") == "ci_done":
            e["hold"] = await gate_hold_line(e, lang)
        if e.get("kind") == "ci_done" and card.get("ts") and _channels.registry.has_hook(card.get("channel") or "", "update_card"):
            _b, ci_line = pr_card_body(e, lang, ci=e.get("ci"))
            if await _edit_card(tenant_id, card,
                                      f"{header(ini, lang)}\n{card.get('base') or _b} {ci_line}"):
                done_keys.append(e["key"])
                continue
        text_events.append(e)
    sent_cards: dict = {}
    for e in card_events:
        e["hold"] = await gate_hold_line(e, lang)
        base, ci_line = pr_card_body(e, lang)
        # 2026-11-03 F4: a guessed external address in a config file → ⚠️ on the PR card
        warn = await _pr_warnings(tenant_id, e.get("url") or "", lang)
        if warn:
            base = base + "\n" + "\n".join(warn)
        body = f"{header(ini, lang)}\n{base} {ci_line}"
        # 2026-11-03 F2: the owner can redo the step with a note / pause the goal from here
        from initiatives import step_redo  # noqa: PLC0415
        extra = step_redo.owner_options(tenant_id, ini.get("id") or "", user["id"], lang) \
            if e.get("es") else []
        # 2026-11-03 (Alex 11:16): «🧹 شيل الـtests» — owner only, a confirm card first
        from initiatives import owner_ask  # noqa: PLC0415
        extra = extra + (owner_ask.pr_option(tenant_id, ini.get("id") or "", user["id"], lang)
                         if e.get("es") else [])
        aid = status_action(tenant_id, user, ini.get("id") or "", body, lang, extra=extra,
                            ui={"es": e.get("es"), "url": e.get("url"), "title": e.get("title"),
                                "goal": e.get("goal"), "project": ini.get("name") or ""})
        try:
            # 2026-11-03: a DRAFT («build not tested») only updates the live pointer
            with threads.attention(kind=pr_attention_kind(e), ref=e.get("url") or ""):
                d = await deliver(tenant_id, user, body, url=e.get("url") or "", aid=aid,
                                  lang=lang, options=status_options(lang) + extra)
            sent_cards[e["url"]] = {**d, "base": base, "url": e.get("url"), "aid": aid,
                                    "lang": lang}
            done_keys.append(e["key"])
            res["messages"] += 1
        except Exception as ex:  # noqa: BLE001 — logged once, never retried (no loop)
            log.warning("project_progress_card_failed", user_id=user["id"], error=str(ex)[:200])
            errors.append(str(ex)[:200])
    text = batch_text(ini, text_events, lang)
    channel = ""
    if text:
        try:
            att = [e for e in text_events if attention_event(e)]
            top = pick_attention(att)
            with (threads.attention(line(top, lang).replace("\n", " · "),
                                    kind=attention_kind(top), ref=top.get("url") or "")
                  if top else contextlib.nullcontext()):
                d = await deliver(tenant_id, user, text)
            channel = (d or {}).get("channel") or ""
            done_keys.extend(e["key"] for e in text_events)
            res["messages"] += 1
        except Exception as ex:  # noqa: BLE001 — merge lines are released + retried
            log.warning("project_progress_text_failed", user_id=user["id"], error=str(ex)[:200])
            errors.append(str(ex)[:200])
            failed = [e["key"] for e in text_events if e.get("kind") in _MERGE_KINDS]
            again = [k for k in failed if led.get("released", {}).get(k, 0) < MAX_RELEASES]
            if again:   # bounded: after MAX_RELEASES the job dead-letters (Ops Attention)
                _record(anchor, EV_CLAIM, {"keys": [], "release": again, "t": now})
            res["undelivered"] = failed
    # the PR card of every merged PR shows "✅ Merged" (edited in place)
    merged_cards: dict = {}
    for e in mine:
        if e.get("kind") not in _MERGE_KINDS:
            continue
        urls = [e.get("url")] if e.get("kind") == "pr_merged" else list(e.get("urls") or [])
        for u in urls:
            card = cards_before.get(u) or {}
            if u and card and u not in merged_cards:
                merged_cards[u] = await edit_card_merged(tenant_id, ini, card, lang)
    res["cards_failed"] = [u for u, r in merged_cards.items() if r == "retry"]
    _record(anchor, EV_SENT, {"user_id": user["id"], "keys": done_keys, "t": now,
                              "messages": res["messages"], "cards": sent_cards,
                              "errors": errors[:3], "mode": mode, "channel": channel,
                              "merged_cards": merged_cards})
    log.info("project_progress_sent", tenant_id=tenant_id, initiative_id=ini.get("id"),
             user_id=user["id"], letter=letter, messages=res["messages"], errors=len(errors),
             channel=channel, merged_cards=len(merged_cards),
             cards_failed=len(res["cards_failed"]))
    return res


_WARN_CACHE: dict = {}


async def gate_hold_line(ev: dict, lang: str, get_spec: Any = None, translate: Any = None) -> str:
    """why this step's PR is still a draft (pr_ready_gate's
    English sentences rendered once in the reader's language); '' when it may be ready
    or unknown. Never raises."""
    try:
        from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
        if not (_prg.enabled() and ev.get("spec_id") and ev.get("url")):
            return ""
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        d = _prg.decide(await asyncio.to_thread(get_spec, ev["spec_id"]) or {}, pr_url=ev["url"])
        if ev.get("kind") == "ci_done" and ev.get("ci") == "passed":   # this event is fresher than the gate's CI view
            d["reasons"] = [r for r in d["reasons"] if r.get("kind") not in (_prg.AWAITING_CI, _prg.CI_RED)]
        en = " ".join(_prg.sentences(ev["url"], d["reasons"]))
        if not en or (lang or "en")[:2] == "en":
            return en
        if translate is None:
            from v2.language_layer import translate_from_english as translate  # noqa: PLC0415
        return await translate(en, lang) or en
    except Exception as e:  # noqa: BLE001
        log.debug("progress.gate_hold_line_failed", error=type(e).__name__)
        return ""


async def _pr_warnings(tenant_id: str, url: str, lang: str) -> list:
    """F3/F4 ⚠️ lines for a PR card (GitHub files, cached 10 min per PR). [] on failure."""
    if not url:
        return []
    import time as _time  # noqa: PLC0415
    k = (tenant_id, url, (lang or "en")[:2])
    hit = _WARN_CACHE.get(k)
    if hit and _time.time() - hit[0] < 600:
        return hit[1]
    from initiatives import pr_hygiene  # noqa: PLC0415
    out = await asyncio.to_thread(pr_hygiene.pr_warnings, tenant_id, url, lang)
    if len(_WARN_CACHE) > 500:
        _WARN_CACHE.clear()
    _WARN_CACHE[k] = (_time.time(), out)
    return out


async def edit_card_merged(tenant_id: str, ini: dict, card: dict, lang: str) -> str:
    """Edit one PR card to its merged state: "<header>\n<PR line> ✅ تدمج" with
    [🔀 Open PR] (+ 📊 status) kept. ok | retry (transient: the job tries
    again) | gone (the card can't be edited any more — permanent). Never
    raises."""
    lang = card.get("lang") or lang
    text = f"{header(ini, lang)}\n{card.get('base') or ''} {merged_card_label(lang)}".strip()
    url = card.get("url") or ""
    try:
        import channels as _channels  # noqa: PLC0415
        adapter = _channels.adapter_for(card.get("channel") or "")
        if adapter is None or not _channels.registry.has_hook(card.get("channel") or "", "update_card"):
            return "gone"           # a text channel: nothing to edit (the line says it)
        if not card.get("chat_id") or not card.get("ts"):
            return "gone"
        ok = await adapter.update_card(tenant_id=tenant_id, delivery=card, text=text,
                                       card=_pr_card(text, url, card.get("aid") or "", lang),
                                       action_id=card.get("aid") or "")
        if not ok:
            log.warning("project_progress_card_merged_failed", channel=card.get("channel") or "",
                        error="edit_failed")
        return "ok" if ok else "retry"
    except Exception as e:  # noqa: BLE001 — transient (network): retried by the job
        log.warning("project_progress_card_merged_failed", channel=card.get("channel") or "",
                    error=type(e).__name__)
        return "retry"


# ── one merged PR → the owner hears it now (initiatives/merge_sync JOB_NOTIFY)

class MergeUndelivered(RuntimeError):
    """The merge line / PR card did not reach the person — the durable job
    retries (backoff), then dead-letters into Ops Attention. Message = codes
    only (never content)."""


def _locate(ms: list, es_id: int) -> Optional[tuple]:
    for m in ms or []:
        specs = list(m.get("specs") or [])
        for i, es in enumerate(specs, start=1):
            if int(es.get("id") or 0) == int(es_id):
                return m, es, i, len(specs)
    return None


def unmapped_merge_event(url: str, epic_id: Optional[int]) -> dict:
    """PURE: a merged project PR no step owns."""
    from v2.epics import merge_watch  # noqa: PLC0415
    p = merge_watch.parse_pr_url(url) or ("", "")
    return {"key": f"{MERGED_PR_PREFIX}{url}", "kind": "pr_merged", "url": url, "es": 0,
            "repo": str(p[0]).rsplit("/", 1)[-1], "title": "", "step": 0, "epic_id": epic_id}


def merge_event(m: dict, es: dict, i: int, n: int, url: str) -> dict:
    """PURE: the pr_merged progress event of one merged PR."""
    urls = [u for u in es.get("pr_urls") or [] if u]
    done = sum(1 for s in m.get("specs") or [] if s.get("status") in DONE)
    return {**_base(m, es, i, n), "key": f"{MERGED_PR_PREFIX}{url}", "kind": "pr_merged",
            "url": url, "done": done, "step_done": es.get("status") in DONE,
            "multi": len(set(urls) | {url}) > 1}


def _cards_to_retry(sent: list, url: str) -> list:
    """[(user_id, card)] whose LAST merged-edit attempt for url was 'retry'."""
    last: dict = {}
    cards: dict = {}
    for s in sent:
        uid = s.get("user_id") or ""
        if url in (s.get("cards") or {}):
            cards[uid] = s["cards"][url]
        r = (s.get("merged_cards") or {}).get(url)
        if r:
            last[uid] = r
    return [(u, cards[u]) for u, r in last.items() if r == "retry" and u in cards]


@threads.scoped(iid_arg="iid")
async def retry_cards(tenant_id: str, iid: str, url: str) -> list:
    """Re-edit PR cards whose merged edit failed transiently. Returns the
    user ids still failing."""
    from initiatives import store  # noqa: PLC0415
    eids = _epic_ids(tenant_id, iid)
    if not eids:
        return []
    led = ledger(eids)
    todo = _cards_to_retry(led["sent"], url)
    if not todo:
        return []
    ini = store.get(tenant_id, iid) or {"id": iid}
    failing = []
    for uid, card in todo:
        r = await edit_card_merged(tenant_id, ini, card, card.get("lang") or "en")
        _record(eids[0], EV_SENT, {"user_id": uid, "keys": [], "t": time.time(), "messages": 0,
                                   "merged_cards": {url: r}})
        if r == "retry":
            failing.append(uid)
    return failing


@threads.scoped(iid_arg="iid")
async def announce_pr_merged(tenant_id: str, iid: str, es_id: int, url: str, *,
                             at: float = 0.0, lock_waits: int = 5) -> dict:
    """The owner's "✅ Merged" line + the PR card edited to merged for ONE merged
    PR, now — whatever the step's state (in flight: captured here when its
    spec has finished; pr_open: flipped when every PR is merged; multi-PR:
    "another PR to merge") and whatever the project's state (paused too).
    Raises MergeUndelivered when the line or a card did not make it (the
    durable job retries, then Ops Attention)."""
    out: dict = {"epic_spec": int(es_id), "notified": False}
    from initiatives import merge_sync, plan_store, store  # noqa: PLC0415
    ini = store.get(tenant_id, iid) or {}
    if not ini or ini.get("archived_at"):
        out["skipped"] = "archived" if ini else "no_project"
        return out
    if ini.get("status") in merge_sync.ENDED:
        out["skipped"] = "ended"
        return out
    ms = plan_store.tree(tenant_id, iid)
    if not es_id:   # a project PR no step owns
        eids = _epic_ids(tenant_id, iid)
        return await _announce(tenant_id, iid, unmapped_merge_event(url, eids[0] if eids
                                                                    else None),
                               url, at=at, lock_waits=lock_waits, out=out, es_status="")
    loc = _locate(ms, es_id)
    if not loc:
        out["skipped"] = "no_step"
        return out
    m, es, i, n = loc
    flipped = False
    try:
        if es.get("status") in merge_sync.IN_FLIGHT:
            flipped = await asyncio.to_thread(merge_sync.capture_inflight, es,
                                              tenant_id=tenant_id)
        elif es.get("status") in merge_sync.OPEN_PR:
            flipped = await asyncio.to_thread(merge_sync.mark_merged, es, source="merge_notify",
                                              merged_urls=(url,), tenant_id=tenant_id)
    except Exception as e:  # noqa: BLE001 — the notice still goes; the tick flips later
        log.warning("project_merge_notify_flip_failed", epic_spec=int(es_id), error=str(e)[:200])
    if flipped:
        out["flipped"] = True
        merge_sync.kick(tenant_id, iid, why=f"merge:{es_id}")
    return await _announce(tenant_id, iid, merge_event(m, es, i, n, url), url, at=at,
                           lock_waits=lock_waits, out=out, es_status=es.get("status") or "")


async def _announce(tenant_id: str, iid: str, ev: dict, url: str, *, at: float,
                    lock_waits: int, out: dict, es_status: str) -> dict:
    res: dict = {}
    for attempt in range(max(1, lock_waits)):
        res = await flush(tenant_id, iid, min_age_s=0, add=[ev])
        if res.get("skipped") != "locked":
            break
        await asyncio.sleep(2)
    out["flush"] = {k: res.get(k) for k in ("sent", "pending", "skipped", "folded")}
    if res.get("skipped") == "locked":
        raise MergeUndelivered("merge_notify: flush_locked")
    if res.get("error"):
        raise MergeUndelivered(f"merge_notify: flush_error {str(res['error'])[:80]}")
    failing = await retry_cards(tenant_id, iid, url)
    led = ledger(_epic_ids(tenant_id, iid))
    if ev["key"] not in led["sent_keys"] and led["released"].get(ev["key"], 0) >= MAX_RELEASES:
        # every retry of the line failed: claimed for good, never delivered
        res.setdefault("undelivered", []).append(ev["key"])
    if res.get("undelivered") or failing or res.get("cards_failed"):
        raise MergeUndelivered(
            f"merge_notify: undelivered={len(res.get('undelivered') or [])} "
            f"cards_failed={len(set(failing) | set(res.get('cards_failed') or []))}")
    out["notified"] = True
    log.info("project_merge_notified", tenant_id=tenant_id, initiative_id=iid,
             epic_spec=int(ev.get("es") or 0), pr=_pr_num(url), step_status=es_status,
             sent=res.get("sent"), folded=res.get("folded") or 0,
             latency_s=round(time.time() - float(at), 1) if at else None)
    return out


async def run_merge_notify(job: dict, ctx) -> None:
    """durable_runner entry for initiative.merge_notify (one merged PR)."""
    p = dict(getattr(ctx, "payload", None) or job.get("payload") or {})
    tenant_id, iid = (p.get("tenant_id") or "").strip(), (p.get("initiative_id") or "").strip()
    url, es_id = (p.get("pr_url") or "").strip(), int(p.get("epic_spec") or 0)
    if not tenant_id or not iid or not url or not es_id or not flag.is_active(tenant_id):
        return
    res = await announce_pr_merged(tenant_id, iid, es_id, url, at=float(p.get("at") or 0))
    log.info("project_merge_notify_job_done", job=job.get("id"), initiative_id=iid,
             epic_spec=es_id, notified=res.get("notified"), skipped=res.get("skipped"))


# ── daily digest ─────────────────────────────────────────────────────────

@threads.scoped(iid_arg="iid")
async def maybe_digest(tenant_id: str, iid: str, *, ms: Optional[list] = None,
                       now: Optional[datetime] = None) -> int:
    """Once a day (from DIGEST_HOUR_UTC) to everyone on mode 'digest'. Never raises."""
    n = 0
    try:
        from initiatives import plan_store, store  # noqa: PLC0415
        now = now or datetime.now(timezone.utc)
        if now.hour < DIGEST_HOUR_UTC:
            return 0
        ini = store.get(tenant_id, iid) or {}
        if ini.get("archived_at"):   # archived: no digest (alembic 101)
            return 0
        modes = (ini.get("charter_json") or {}).get(CHARTER_KEY) or {}
        if "digest" not in set((modes if isinstance(modes, dict) else {}).values()):
            return 0
        ms = ms if ms is not None else plan_store.tree(tenant_id, iid)
        eids = _epic_ids(tenant_id, iid)
        if not eids:
            return 0
        led = ledger(eids)
        day = now.strftime("%Y-%m-%d")
        cutoff = now.timestamp() - 86400
        recent = [e for e in led["events"] if float(e.get("t") or 0) >= cutoff]
        for user, _letter in recipients(tenant_id, iid):
            if mode_for(ini, user["id"]) != "digest":
                continue
            key = f"digest:{day}:{user['id']}"
            if any(key in (s.get("keys") or []) for s in led["sent"]):
                continue
            if not flag.user_live(tenant_id, user["id"]):
                continue
            lang = _user_lang(tenant_id, user, ini)
            _record(eids[0], EV_SENT, {"user_id": user["id"], "keys": [key],
                                       "t": now.timestamp(), "messages": 1, "digest": True})
            try:
                await deliver(tenant_id, user, digest_text(ini, ms, recent, lang))
                n += 1
            except Exception as ex:  # noqa: BLE001
                log.warning("project_progress_digest_failed", user_id=user["id"],
                            error=str(ex)[:200])
    except Exception as e:  # noqa: BLE001
        log.warning("project_progress_digest_error", initiative_id=iid, error=str(e)[:300])
    return n


# ── settings: /project notify ────────────────────────────────────────────

def set_mode(tenant_id: str, ini: dict, user_id: str, mode: str) -> dict:
    from initiatives import store  # noqa: PLC0415
    if mode not in MODES:
        raise ValueError(mode)
    cur = dict(((ini.get("charter_json") or {}).get(CHARTER_KEY) or {}))
    cur[user_id] = mode
    store.save_charter_key(tenant_id, ini["id"], CHARTER_KEY, cur)
    return cur


# ── durable job entry ────────────────────────────────────────────────────

async def run(job: dict, ctx) -> None:
    """durable_runner entry for initiative.progress — flush one project."""
    p = dict(getattr(ctx, "payload", None) or job.get("payload") or {})
    tenant_id, iid = (p.get("tenant_id") or "").strip(), (p.get("initiative_id") or "").strip()
    if not tenant_id or not iid or not flag.is_active(tenant_id):
        return
    res = await flush(tenant_id, iid, min_age_s=0 if p.get("now") else BATCH_S)
    if res.get("skipped") == "batching":
        schedule_flush(tenant_id, iid, delay_s=BATCH_S / 2)
    log.info("project_progress_job_done", job=job.get("id"), initiative_id=iid,
             sent=res.get("sent"), skipped=res.get("skipped"))
