"""initiatives/no_merge.py — «⏭️ اعتبرها خلصت بلا merge» (2026-11-02, owner 18:17 + 18:21,
acmev1 PR #78 — step «Rehearse the migration …»: he ran it himself and does not want to
merge its artifact PR; Squad kept asking him to merge).

The decision-maker (the project's A for plan_approval — nobody else) can mark a step whose PR
is open DONE WITHOUT A MERGE, from:
  * the merge-batch card (initiatives/merge_batch_card.py) — one «⏭️ #N بلا merge» per PR;
  * the "what about this PR?" card Squad sends ONCE after an env-run step was confirmed
    (initiatives/env_run.py ✅): «🔀 بدمجه / ⏭️ اعتبرها خلصت بلا merge (سكّر الـPR) / 📌 خلّيه
    مفتوح وكمّل» — ⏭️ recommended for env-run artifact PRs;
  * chat text «اعتبر الخطوة خلصت بلا merge» / "done without merge" / "/step done-no-merge 78"
    (chat/router typed hook → the person's open card);
  * Project page v2 (POST …/steps/{id}/accept-no-merge).
Always a 2nd tap on the same card to confirm («✅ أكيد — سكّر الـPR» / «📌 أكيد — خلّيه مفتوح»);
the confirm line warns when later steps use files that exist only in that PR.

Effect (NO migration — epic_specs_status_check untouched, rollback-safe): status 'merged' (DONE:
dependants unblock, goal progress counts it) + event 'accepted_without_merge' {by, close_pr,
prs, reason} (what makes it distinct from a real merge: timeline / portal / hygiene read it) +
audit_log project.step_accepted_without_merge (actor = the clicking owner). The PR is closed by
Squad with «سكّرها صاحب المشروع: الخطوة اعتُبرت خالصة بلا merge» (branch kept), or left open
(📌) — goal hygiene / the janitor never count it as a zombie. Billing: unchanged (the PR unit
was counted when the PR was created; nothing is refunded or re-counted).
(feature_flags tenant > global > env, default on). Never raises
from the hooks.
"""
from __future__ import annotations

import asyncio
import json
import re
from dataclasses import asdict
from typing import Optional

from observability.logging import get_logger

log = get_logger(__name__)

EV = "accepted_without_merge"
EV_ASKED = "no_merge_asked"
KIND_ONE = "no_merge"          # chat/ui kinds (personal, reusable until handled)
KIND_BATCH = "merge_batch"
COMMENT = ("سكّرها صاحب المشروع: الخطوة اعتُبرت خالصة بلا merge.\n\n"
           "Closed by the project owner: the step was accepted as done without merging "
           "(branch kept).")
_PR_RX = re.compile(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)")
_TYPED_RX = re.compile(r"(بلا|بدون|من غير)\s*(ال)?(merge|ميرج|دمج)|done[ -]?no[ -]?merge|"
                       r"without merg(e|ing)|no[- ]merge", re.I)


def enabled(tenant_id: str = "") -> bool:
    raw = ""
    try:
        raw = ""
    except Exception as e:  # noqa: BLE001 — flag store down → env
        log.debug("no_merge_flag_read_failed", error=str(e)[:120])
    raw = (raw or "on" or "on").strip().lower()
    return raw not in ("off", "false", "0", "no")


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def pr_ref(url: str) -> dict:
    m = _PR_RX.search(url or "")
    if not m:
        return {}
    return {"url": url, "repo": m.group(1), "number": int(m.group(2)),
            "short": f"{m.group(1).split('/')[-1]}#{m.group(2)}"}


# ── state ─────────────────────────────────────────────────────────────────

def _events(eids, kind: str) -> list:
    from initiatives import step_bounds  # noqa: PLC0415
    return step_bounds._events(eids, kind)


def accepted(es: dict) -> Optional[dict]:
    """The accepted_without_merge record of a step (None = not accepted that way)."""
    evs = [e for e in _events([es.get("epic_id")], EV)
           if int(e.get("epic_spec") or 0) == int(es.get("id") or 0)]
    return evs[-1] if evs else None


def kept_open(steps: list) -> set:
    """PR urls the owner kept OPEN after accepting their step without a merge — never a
    zombie (goal hygiene, janitor)."""
    return {u for e in _events({s.get("epic_id") for s in steps or []}, EV)
            if not e.get("close_pr") for u in e.get("prs") or []}


def display(es: dict, lang: str = "ar") -> str:
    """The step's state label when it was accepted without a merge ('' otherwise)."""
    try:
        if es.get("status") == "merged" and accepted(es):
            return _t("✅ Done without merge", "✅ خلصت بلا merge", lang)
    except Exception as e:  # noqa: BLE001
        log.debug("no_merge_display_failed", error=str(e)[:120])
    return ""


def may_decide(tenant_id: str, iid: str, user_id: str) -> bool:
    """Owner-only: the project's decision-maker (A of plan_approval)."""
    try:
        from initiatives import execution  # noqa: PLC0415
        return bool(user_id) and execution.initiator(tenant_id, iid) == user_id
    except Exception as e:  # noqa: BLE001 — unknown → refuse
        log.warning("no_merge_may_decide_failed", error=str(e)[:160])
        return False


def waiting_on(es: dict, steps: list) -> list:
    """Not-done steps that wait for this step (its merge) — [] for an env-run step the owner
    already confirmed (its PR is artifacts only: nothing downstream builds on it)."""
    try:
        from initiatives import env_run, step_bounds  # noqa: PLC0415
        if env_run.confirmed(es):
            return []
        return [d for d in step_bounds.dependants(es, steps)
                if d.get("why") in ("explicit", "transitive", "consumer")]
    except Exception as e:  # noqa: BLE001
        log.debug("no_merge_waiting_failed", error=str(e)[:160])
        return []


def needs_files(es: dict, steps: list, changed: list) -> list:
    """PURE. Titles of not-done steps that use files existing only in this PR (added files
    named in their brief / file scopes)."""
    added = [str(c.get("filename") or "") for c in changed or []
             if str(c.get("status") or "") == "added"]
    names = {f.rsplit("/", 1)[-1].lower() for f in added if f}
    if not names:
        return []
    out = []
    for s in steps or []:
        if int(s.get("id") or 0) == int(es.get("id") or 0) or s.get("status") in ("merged",
                                                                                   "skipped"):
            continue
        hay = (" ".join(s.get("file_scopes") or []) + " " + str(s.get("brief") or "")).lower()
        scopes = {str(p).lower() for p in s.get("file_scopes") or []}
        if any(n in hay for n in names) or any(f.lower() in scopes for f in added):
            out.append(str(s.get("title") or s.get("id")))
    return out


# ── the action ────────────────────────────────────────────────────────────

def accept(tenant_id: str, iid: str, es_id: int, user: dict, *, close_pr: bool,
           channel: str = "", reason: str = "owner") -> dict:
    """Mark the step DONE without a merge. {ok, why?, closed:[urls]}. Never raises."""
    out: dict = {"ok": False, "closed": []}
    try:
        if not enabled(tenant_id):
            out["why"] = "disabled"
            return out
        uid = str((user or {}).get("id") or "")
        if not may_decide(tenant_id, iid, uid):
            out["why"] = "not_owner"
            return out
        from initiatives import execution, plan_store, step_bounds  # noqa: PLC0415
        es = plan_store.epic_spec(tenant_id, int(es_id)) or {}
        if not es or es.get("initiative_id") != iid:
            out["why"] = "no_step"
            return out
        if es.get("status") not in ("pr_open", "blocked") or not es.get("pr_urls"):
            out["why"] = "not_open"
            return out
        n = plan_store._db().execute(
            "UPDATE epic_specs SET status = 'merged', updated_at = now() WHERE id = %s AND "
            "status IN ('pr_open', 'blocked')", (int(es_id),))
        if not n:
            out["why"] = "not_open"
            return out
        prs = list(es.get("pr_urls") or [])
        plan_store.event(es["epic_id"], EV, {"epic_spec": int(es_id), "prs": prs, "by": uid,
                                             "close_pr": bool(close_pr), "reason": reason,
                                             "channel": channel})
        import json  # noqa: PLC0415

        import db  # noqa: PLC0415
        db.execute("INSERT INTO audit_log (project_id, actor, actor_name, action, target, details, "
                   "channel, status) VALUES (%s, %s, %s, 'project.step_accepted_without_merge', "
                   "%s, %s, %s, 'ok')",
                   (iid, uid, str(user.get("name") or uid)[:120], str(es_id),
                    json.dumps({"tenant_id": tenant_id, "prs": prs, "close_pr": bool(close_pr),
                                "reason": reason}), channel or "chat"))
        if close_pr:
            for u in prs:
                ref = pr_ref(u)
                if ref and step_bounds._close_pr(tenant_id, ref, COMMENT):
                    out["closed"].append(u)
        execution.schedule_tick(tenant_id, iid, key=f"no_merge:{es_id}")
        out.update(ok=True, step=str(es.get("title") or ""), prs=prs)
        log.warning("project_step_accepted_without_merge", tenant_id=tenant_id, initiative_id=iid,
                    epic_spec=int(es_id), close_pr=bool(close_pr), closed=len(out["closed"]))
    except Exception as e:  # noqa: BLE001
        log.warning("no_merge_accept_failed", epic_spec=es_id, error=str(e)[:300])
        out["why"] = "error"
    return out


# ── cards (chat/ui kinds) ─────────────────────────────────────────────────

def item_of(es: dict, url: str) -> dict:
    ref = pr_ref(url)
    return {**ref, "repo": str(ref.get("repo") or "").split("/")[-1], "full": ref.get("repo") or "",
            "es": int(es.get("id") or 0), "title": str(es.get("title") or "")[:120]}


def one_card(project: str, goal, es: dict, item: dict, lang: str, *, env_run: bool,
             confirm: str = "", warn: Optional[list] = None) -> tuple:
    """(text, buttons) — the "what about this PR?" card (after an env-run ✅, or any step)."""
    from chat import card_layout as cl  # noqa: PLC0415
    from chat.cards import Button  # noqa: PLC0415
    num = item.get("number")
    what = [_t(f"PR #{num} holds the scripts and the runbook — you already ran it.",
               f"الـPR #{num} فيه السكربت والـrunbook — وانتو شغّلتوها.", lang) if env_run else
            _t(f"PR #{num} is open; the step can count as done without merging it.",
               f"الـPR #{num} مفتوح؛ الخطوة فيها تنحسب خالصة بلا ما ينّدمج.", lang)]
    what += _warn_lines(warn, lang)
    if confirm:
        what.append(_confirm_line(num, confirm, lang))
        buttons = _confirm_buttons(confirm, "1", lang)
    else:
        buttons = [Button("merge", _t("🔀 I'll merge it", "🔀 بدمجه", lang)),
                   Button("nm1", _t("⏭️ Done without merge (close the PR)",
                                    "⏭️ اعتبرها خلصت بلا merge (سكّر الـPR)", lang), "primary"),
                   Button("open1", _t("📌 Keep it open and continue", "📌 خلّيه مفتوح وكمّل", lang))]
        from initiatives import step_redo  # noqa: PLC0415 — 2026-11-03: 🔁 with my note / ⛔
        if step_redo.enabled():
            buttons += step_redo.buttons("1", lang)
    text = cl.compose(cl.Layout(
        emoji="🔀", lang=lang, project=project, goal=goal, step=str(es.get("title") or ""),
        title=_t(f"PR #{num} — merge it or not?", f"الـPR #{num} — بدك تدمجه ولا لأ؟", lang),
        what=what,
        rec=(_t("⏭️ Mark it done without merging — no step needs its files.",
                "⏭️ اعتبرها خلصت بلا merge — ما في خطوة بتحتاج ملفاته.", lang)
             if not warn else _t("🔀 Merge it — later steps use its files.",
                                 "🔀 ادمجه — في خطوات جاية بتستعمل ملفاته.", lang))))
    return text, buttons


def _warn_lines(warn: Optional[list], lang: str) -> list:
    if not warn:
        return []
    names = "، ".join(f"«{w}»" for w in warn[:3]) if lang.startswith("ar") else \
        ", ".join(f"«{w}»" for w in warn[:3])
    return [_t(f"⚠️ Note: steps {names} use files that are only in this PR, not on the base "
               "branch.", f"⚠️ تنبيه: الخطوات {names} بتعتمد على ملفات بهالـPR، وهي مش بالفرع "
               "الأساسي.", lang)]


def _confirm_line(num, mode: str, lang: str) -> str:
    if mode == "open":
        return _t(f"Sure? The step counts as done; PR #{num} stays open.",
                  f"أكيد؟ الخطوة بتنحسب خالصة، والـPR #{num} بيضل مفتوح.", lang)
    return _t(f"Sure? I close PR #{num} (branch kept) and the step counts as done.",
              f"أكيد؟ بسكّر الـPR #{num} (الفرع بيضل) والخطوة بتنحسب خالصة.", lang)


def _confirm_buttons(mode: str, n: str, lang: str) -> list:
    from chat.cards import Button  # noqa: PLC0415
    yes = (Button(f"k{n}", _t("📌 Yes — keep the PR open", "📌 أكيد — خلّي الـPR مفتوح", lang),
                  "primary") if mode == "open" else
           Button(f"y{n}", _t("✅ Yes — close the PR", "✅ أكيد — سكّر الـPR", lang), "primary"))
    alt = (Button(f"y{n}", _t("✅ Close the PR instead", "✅ لا، سكّر الـPR", lang))
           if mode == "open" else
           Button(f"k{n}", _t("📌 Keep the PR open instead", "📌 خلّي الـPR مفتوح", lang)))
    return [yes, alt, Button("back", _t("↩️ No, go back", "↩️ لا، رجّعني", lang))]


def batch_buttons(prs: list, lang: str, *, confirm: Optional[dict] = None) -> list:
    """The merge-batch card's buttons: one «⏭️ #N بلا merge» per PR (or the confirm row)."""
    from chat.cards import Button  # noqa: PLC0415
    if confirm:
        return _confirm_buttons(confirm.get("mode") or "close", str(confirm["n"]), lang)
    out = [Button(f"nm{i}", _t(f"⏭️ #{p['number']} without merge", f"⏭️ #{p['number']} بلا merge",
                              lang), "", False, i) for i, p in enumerate(prs[:6], start=1)]
    from initiatives import step_redo  # noqa: PLC0415 — 2026-11-03: 🔁 with my note / ⛔
    if step_redo.enabled() and prs:
        out += [Button(f"rd{i}", _t(f"🔁 #{p['number']} redo with my note",
                                    f"🔁 #{p['number']} أعدها مع ملاحظتي", lang), "", True, i)
                for i, p in enumerate(prs[:6], start=1)]
        out.append(Button("pz", _t("⛔ Pause the goal", "⛔ وقّف الهدف", lang), "danger", False,
                          min(len(prs), 6) + 1))
    return out


# ── clicks ────────────────────────────────────────────────────────────────

def _changed(tenant_id: str, url: str) -> list:
    try:
        from initiatives import constraints  # noqa: PLC0415
        return constraints.pr_changes(tenant_id, url) or []
    except Exception as e:  # noqa: BLE001
        log.debug("no_merge_changes_failed", error=str(e)[:120])
        return []


def warn_for(tenant_id: str, iid: str, es_id: int, url: str) -> list:
    from initiatives import plan_store  # noqa: PLC0415
    steps = [s for m in plan_store.tree(tenant_id, iid) or [] for s in m.get("specs") or []]
    es = next((s for s in steps if int(s.get("id") or 0) == int(es_id)), {"id": es_id})
    return needs_files(es, steps, _changed(tenant_id, url))


async def click(here, user: dict, a: dict, key: str, data: dict) -> str:
    """A button on a no_merge / merge_batch card (personal ui card — only its person)."""
    lang = here.lang
    if a.get("kind") == "step_redo":   # 2026-11-03: ✅ / ↩️ on the 🔁 redo / ⛔ pause confirm card
        from initiatives import step_redo  # noqa: PLC0415
        return await step_redo.click(here, user, a, key, data)
    prs = data.get("prs") or []
    iid = data.get("iid") or ""
    if not may_decide(here.tenant_id, iid, user.get("id") or ""):
        return _t("Only the project's decision-maker can do this.",
                  "بس صاحب القرار بالمشروع بيقدر يعمل هيك.", lang)
    if key == "merge":
        await _close(here, a, user, _t("🔀 OK — I'll wait for your merge.", "🔀 تمام — بستنى دمجك.",
                                       lang))
        return _t("🔀 OK — I continue after the merge.", "🔀 تمام — بكمّل بعد الدمج.", lang)
    if key == "back":
        await rerender(here.tenant_id, a, data, lang, confirm=None)
        return _t("↩️ OK — nothing changed.", "↩️ تمام — ما تغيّر شي.", lang)
    if key == "pz":   # 2026-11-03: ⛔ pause the goal (confirm card first)
        from initiatives import step_redo  # noqa: PLC0415
        return await step_redo.entry_pause(here, user, a, data)
    m = re.match(r"^(nm|open|y|k)(\d+)$", key or "")
    if not m or not (1 <= int(m.group(2)) <= len(prs)):
        return _t("That one is already handled.", "هيدا انعمل قبل.", lang)
    op, n = m.group(1), int(m.group(2))
    item = prs[n - 1]
    if op in ("nm", "open"):
        warn = await asyncio.to_thread(warn_for, here.tenant_id, iid, item["es"], item["url"])
        await rerender(here.tenant_id, a, data, lang,
                       confirm={"n": n, "mode": "open" if op == "open" else "close", "warn": warn})
        return _t("⚠️ Sure? Confirm on the card.", "⚠️ أكيد؟ أكّد عالبطاقة.", lang)
    res = await asyncio.to_thread(accept, here.tenant_id, iid, item["es"], user,
                                  close_pr=op == "y", channel=here.channel)
    if not res.get("ok"):
        return {"not_owner": _t("Only the project's decision-maker can do this.",
                                "بس صاحب القرار بالمشروع بيقدر يعمل هيك.", lang),
                "not_open": _t("That step is not waiting for a merge any more.",
                               "هالخطوة ما عادت ناطرة دمج.", lang)}.get(
            res.get("why"), _t("I couldn't do it — try again.", "ما زبطت — جرّب كمان مرة.", lang))
    done = (_t(f"⏭️ Done without merge — PR #{item['number']} closed (branch kept).",
               f"⏭️ خلصت بلا merge — سكّرت الـPR #{item['number']} (الفرع بيضل).", lang)
            if op == "y" else
            _t(f"⏭️ Done without merge — PR #{item['number']} stays open.",
               f"⏭️ خلصت بلا merge — الـPR #{item['number']} بيضل مفتوح.", lang))
    if a.get("kind") == KIND_BATCH:
        await _refresh_batch(here.tenant_id, iid)
    else:
        await _close(here, a, user, done)
    return done + _t(" The steps after it continue.", " والخطوات اللي بعدها بتكمّل.", lang)


async def rerender(tenant_id: str, a: dict, data: dict, lang: str, *,
                   confirm: Optional[dict]) -> None:
    """Re-write the SAME card (confirm row / back)."""
    from chat import actions, repo  # noqa: PLC0415
    try:
        if a.get("kind") == KIND_BATCH:
            from initiatives import merge_batch_card as mbc  # noqa: PLC0415
            text = mbc.card_text(data.get("ini") or {"id": data.get("iid")}, data.get("prs") or [],
                                 lang, waiting=data.get("waiting") or {},
                                 confirm=confirm)
            opts = batch_buttons(data.get("prs") or [], lang, confirm=confirm)
        else:
            item = (data.get("prs") or [{}])[0]
            text, opts = one_card(data.get("project") or "", data.get("goal"),
                                  {"title": item.get("title")}, item, lang,
                                  env_run=bool(data.get("env_run")),
                                  confirm=(confirm or {}).get("mode") or "",
                                  warn=(confirm or {}).get("warn") or data.get("warn"))
        from chat.cards import localize_buttons  # noqa: PLC0415
        if repo.refresh_card(a["id"], body=text,
                             options=[asdict(b) for b in localize_buttons(opts, lang)]):
            await actions.update_copies(tenant_id, [repo.get_action(a["id"]) or a], status="")
    except Exception as e:  # noqa: BLE001 — the choice still works by text
        log.warning("no_merge_rerender_failed", action_id=a.get("id"), error=str(e)[:200])


async def _close(here, a: dict, user: dict, line: str) -> None:
    from chat import actions, repo  # noqa: PLC0415
    try:
        await actions.update_copies(here.tenant_id, [a], outcome=lambda _x: line)
        repo.claim(a["id"], user_id=user["id"], option="done", channel=here.channel or "web")
    except Exception as e:  # noqa: BLE001
        log.warning("no_merge_close_failed", action_id=a.get("id"), error=str(e)[:200])


async def _refresh_batch(tenant_id: str, iid: str) -> None:
    try:
        from initiatives import merge_batch_card  # noqa: PLC0415
        await merge_batch_card.refresh(tenant_id, iid)
    except Exception as e:  # noqa: BLE001
        log.warning("no_merge_batch_refresh_failed", error=str(e)[:200])


# ── after an env-run ✅: ask ONCE about its PR (the tick) ──────────────────

def asked(es: dict) -> bool:
    return any(int(e.get("epic_spec") or 0) == int(es.get("id") or 0)
               for e in _events([es.get("epic_id")], EV_ASKED))


async def after_run(tenant_id: str, ini: dict, es: dict, steps: list) -> dict:
    """An env-run step the owner confirmed, still waiting on its PR → ONE card to the A:
    🔀 merge / ⏭️ done without merge (close) / 📌 keep open and continue. Never raises."""
    out: dict = {"sent": False}
    try:
        from initiatives import env_run  # noqa: PLC0415
        if not enabled(tenant_id) or es.get("status") != "pr_open" or not es.get("pr_urls") \
                or not env_run.confirmed(es) or asked(es):
            return out
        from chat import guide_cards, ui  # noqa: PLC0415
        from initiatives import plan_store, progress, store  # noqa: PLC0415
        from initiatives.step_bounds_recheck import card_ctx  # noqa: PLC0415
        uid = __import__("initiatives.execution", fromlist=["_"]).initiator(tenant_id, ini["id"])
        user = store.get_user(uid or "", tenant_id) if uid else None
        if not user:
            return out
        lang = progress._user_lang(tenant_id, user, ini)
        proj, goal = card_ctx(tenant_id, es, ini)
        item = item_of(es, es["pr_urls"][0])
        ran = not any(e.get("nomerge") for e in _events([es.get("epic_id")], env_run.EV_DONE)
                      if int(e.get("epic_spec") or 0) == int(es["id"]))
        warn = await asyncio.to_thread(needs_files, es, steps, await asyncio.to_thread(
            _changed, tenant_id, item["url"]))
        plan_store.event(es["epic_id"], EV_ASKED, {"epic_spec": int(es["id"]), "prs": es["pr_urls"]})

        def build(origin):
            text, buttons = one_card(proj, goal, es, item, origin.lang, env_run=ran, warn=warn)
            return ui.make(origin, KIND_ONE, text, buttons, {
                "iid": ini["id"], "prs": [item], "project": proj, "goal": goal, "env_run": ran,
                "warn": warn})
        res = await guide_cards.push(tenant_id, user, build, lang=lang, kind=KIND_ONE,
                                     fallback=one_card(proj, goal, es, item, lang, env_run=ran,
                                                       warn=warn)[0], initiative_id=ini["id"])
        out.update(sent=bool(res.get("sent")), channel=res.get("channel"))
    except Exception as e:  # noqa: BLE001
        log.warning("no_merge_after_run_failed", epic_spec=es.get("id"), error=str(e)[:300])
    return out


# ── typed: «اعتبر الخطوة خلصت بلا merge» / "/step done-no-merge 78" ─────────

def is_phrase(text: str) -> bool:
    return bool(_TYPED_RX.search(text or ""))


async def maybe_typed(origin, user: dict, text: str) -> Optional[str]:
    """Answer the person's open no-merge / merge card with the confirm row. None = not ours."""
    if not is_phrase(text) or not enabled(origin.tenant_id):
        return None
    from chat import repo  # noqa: PLC0415
    cards_ = [a for a in await asyncio.to_thread(repo.open_for_user, origin.tenant_id, user["id"])
              if a.get("kind") in (KIND_ONE, KIND_BATCH)]
    if not cards_:
        return _t("Nothing of yours is waiting for a merge right now.",
                  "ما في شي إلك ناطر دمج هلّق.", origin.lang)
    a = cards_[0]
    data = (a.get("subject_json") or {}).get("ui") or {}
    prs = data.get("prs") or []
    nums = [int(x) for x in re.findall(r"#?(\d+)", text or "")]
    idx = next((i for i, p in enumerate(prs, start=1) if p.get("number") in nums), 0) or (
        1 if len(prs) == 1 else 0)
    if not idx:
        return _t("Which PR? Press ⏭️ next to it on the card, or write its number (e.g. #78).",
                  "أي PR؟ اكبس ⏭️ جنبه عالبطاقة، أو اكتب رقمه (مثلاً #78).", origin.lang)
    return await click(origin, user, a, f"nm{idx}", data)


# ── the owner closed the PR himself on GitHub (2026-11-02 19:04, acmev1 #78) ──────────

CLOSED_LINE_AR = "⏭️ سكّرت الـPR #{n} بإيدك — الخطوة انحسبت خالصة بلا merge، والخطوات اللي بعدها بتكمّل."
CLOSED_LINE_EN = ("⏭️ You closed PR #{n} yourself — the step counts as done without merge; the "
                  "steps after it continue.")


def closed_counts(es: dict, closer: str, *, confirmed: bool, offered: bool) -> bool:
    """PURE. A step PR closed UNMERGED by a person counts as «done without merge» when the
    owner already confirmed running the env-run step AND Squad offered the no-merge choice
    (the PR only holds artifacts; closing it is that choice). Never for our bot."""
    c = str(closer or "").strip().lower()
    return bool(es) and es.get("status") == "pr_open" and bool(c) and not c.endswith("[bot]") \
        and confirmed and offered


def _steps_for_pr(url: str) -> list:
    try:
        import db  # noqa: PLC0415
        return db.fetch_all(
            "SELECT s.id, e.tenant_id FROM epic_specs s JOIN epics e ON e.id = s.epic_id "
            "WHERE s.status = 'pr_open' AND s.pr_urls @> %s::jsonb", (json.dumps([url]),)) or []
    except Exception as e:  # noqa: BLE001
        log.warning("no_merge_steps_for_pr_failed", error=str(e)[:160])
        return []


async def _close_own_cards(tenant_id: str, uid: str, es_id: int, line: str) -> int:
    from chat import actions, repo  # noqa: PLC0415
    n = 0
    for a in await asyncio.to_thread(repo.open_for_user, tenant_id, uid):
        if a.get("kind") != KIND_ONE:
            continue
        prs = ((a.get("subject_json") or {}).get("ui") or {}).get("prs") or []
        if not any(int(p.get("es") or 0) == int(es_id) for p in prs):
            continue
        try:
            if repo.supersede(a["id"]):
                await actions.update_copies(tenant_id, [a], outcome=lambda _x: line)
                n += 1
        except Exception as e:  # noqa: BLE001
            log.warning("no_merge_card_close_failed", action_id=a.get("id"), error=str(e)[:160])
    return n


async def on_pr_closed(url: str, closer: str) -> list:
    """GitHub 'closed' (unmerged) webhook → apply the owner's choice. Never raises."""
    out: list = []
    try:
        if not url:
            return out
        from initiatives import env_run, execution, plan_store, progress, store  # noqa: PLC0415
        for row in await asyncio.to_thread(_steps_for_pr, url):
            tenant_id = row.get("tenant_id") or ""
            if not enabled(tenant_id):
                continue
            es = plan_store.epic_spec(tenant_id, int(row["id"])) or {}
            if not closed_counts(es, closer, confirmed=env_run.confirmed(es), offered=asked(es)):
                continue
            iid = es.get("initiative_id") or ""
            uid = execution.initiator(tenant_id, iid) or ""
            user = store.get_user(uid, tenant_id) if uid else None
            if not user:
                continue
            res = await asyncio.to_thread(accept, tenant_id, iid, int(es["id"]), user,
                                          close_pr=True, channel="github",
                                          reason=f"owner_closed_pr_on_github:{closer}")
            if res.get("ok"):
                lang = "ar"
                try:
                    lang = progress._user_lang(tenant_id, user, store.get(tenant_id, iid) or {})
                except Exception as e:  # noqa: BLE001
                    log.debug("no_merge_lang_failed", error=str(e)[:120])
                num = pr_ref(url).get("number")
                line = _t(CLOSED_LINE_EN, CLOSED_LINE_AR, lang).format(n=num)
                res["cards"] = await _close_own_cards(tenant_id, uid, int(es["id"]), line)
                await _refresh_batch(tenant_id, iid)
            out.append({"epic_spec": int(es["id"]), **res})
            log.warning("project_step_pr_closed_by_owner", tenant_id=tenant_id, epic_spec=es["id"],
                        closer=closer, ok=res.get("ok"), why=res.get("why"))
    except Exception as e:  # noqa: BLE001
        log.warning("no_merge_on_pr_closed_failed", error=str(e)[:300])
    return out
