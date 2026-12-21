"""initiatives/owner_ask.py — the owner's own requests on a running project, typed in the
project thread or pressed on a card (2026-11-03, owner 11:16: «make Squad do by itself
what we did by hand today» — 08:30 «ال pr 6 شيلهم», 08:34 «2 شيلها» were executed by ops with
initiatives/owner_request.py).

  «شيل الـtests من PR #N» / "remove the tests from PR #N" (one or several PRs: «#65 و #68»)
      merged PR   → ONE removal step per repo (owner_request.add_removal_steps — delete the test
                    files the PR added / undo its edits to existing test files, nothing else),
                    built and opened as a normal step PR for the owner's review;
      open PR     → the step is redone with the binding note «same change, without the tests»
                    (step_redo.redo — its PR is superseded);
      no test file / closed unmerged → said on the card, nothing done.
  «شيل الخطوة N» / "remove step N" (N = «الخطوة N» of the current goal; «… من الهدف G» /
      "… of goal G" picks the goal) → owner_request.drop_step: the planned step is skipped, its
      dependants no longer wait on it.

Buttons: «🧹 شيل الـtests» on a step's PR card (initiatives/progress.py, owner only) and
«🗑️ شيل خطوة…» on the project status card (commands/handlers/project_control.py, owner only,
asks for the step number). Portal: POST /api/initiatives/{id}/steps/{spec_id}/remove-tests and
…/drop (confirm first).
Always: owner-only (the project's decision-maker, no_merge.may_decide — re-checked for the
person who clicks), a confirm card «✅ نعم / ✖️ لا» that says exactly what will happen, then the
action + audit_log 'project.owner_request.*' with the REAL clicking user as actor (owner_request
records the decision as the system on his behalf, with his words quoted).
(feature_flags tenant > global > env, default on). Never raises.
Reads PR metadata (file names / status) only — never the customer's code.
"""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
from typing import Optional

from observability.logging import get_logger

log = get_logger(__name__)

KIND = "owner_request"          # the confirm card (chat/ui kind)
PR_KEY = "rmt"                  # «🧹 شيل الـtests» on a PR card
STEP_KEY = "rm_step"            # «🗑️ شيل خطوة…» on the status card (needs the number)
_DONE = ("merged", "done", "completed", "skipped", "cancelled")

_AR_VERB = r"(?:شيل\S*|شيلو|احذف\S*|إحذف\S*|امسح\S*|إمسح\S*|اشطب\S*|أزل\S*|ازل\S*|ازيل\S*|نضّف|نضف)"
_AR_TESTS = r"(?:الـ\s*|ال|لـ?\s*)?(?:tests?|تستات|تيستات|التستات|اختبارات|الاختبارات|test files?)"
_RM_TESTS_AR = re.compile(_AR_VERB + r"\s+" + _AR_TESTS, re.I)
_RM_TESTS_EN = re.compile(r"\b(?:remove|delete|drop|strip|take out)\s+(?:all\s+)?(?:the\s+)?"
                          r"(?:tests?|test files?|unit tests?)\b", re.I)
_PR_WORD = re.compile(r"(?:\bprs?\b|pull requests?|بي\s?ار|ال\s?pr)", re.I)
_DROP_AR = re.compile(_AR_VERB + r"\s+(?:ال)?خطو(?:ة|ه)\s*(?:رقم\s*)?#?\s*(\d+)"
                      r"(?:\s*(?:من|ب|في|بـ)\s*(?:ال)?هدف\s*(?:رقم\s*)?#?\s*(\d+))?", re.I)
_DROP_EN = re.compile(r"\b(?:remove|drop|delete|skip)\s+(?:the\s+)?step\s*(?:no\.?\s*)?#?\s*(\d+)"
                      r"(?:\s+(?:of|from|in)\s+goal\s*#?\s*(\d+))?\b", re.I)


def enabled(tenant_id: str = "") -> bool:
    raw = ""
    try:
        raw = ""
    except Exception as e:  # noqa: BLE001
        log.debug("owner_ask_flag_read_failed", error=str(e)[:120])
    raw = (raw or "on" or "on").strip().strip('"').lower()
    return raw not in ("off", "false", "0", "no")


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


# ── PURE: the typed request ───────────────────────────────────────────────

def _pr_numbers(text: str) -> list:
    m = _PR_WORD.search(text or "")
    tail = (text or "")[m.start():] if m else (text or "")
    nums = [int(x) for x in re.findall(r"#?\s*(\d{1,6})", tail)]
    return list(dict.fromkeys(n for n in nums if n > 0))


def parse(text: str) -> Optional[dict]:
    """{'op': 'rm_tests', 'prs': [N, …]} | {'op': 'drop_step', 'n': N, 'goal': G|None} | None."""
    s = (text or "").strip()
    if not s or len(s) > 400 or s.startswith("/"):
        return None
    if (_RM_TESTS_AR.search(s) or _RM_TESTS_EN.search(s)) and _PR_WORD.search(s):
        prs = _pr_numbers(s)
        if prs:
            return {"op": "rm_tests", "prs": prs[:12]}
    m = _DROP_AR.search(s) or _DROP_EN.search(s)
    if m:
        return {"op": "drop_step", "n": int(m.group(1)),
                "goal": int(m.group(2)) if m.group(2) else None}
    from v2 import repro_setting  # noqa: PLC0415 — «وقّف / شغّل إعادة إنتاج المشكلة»
    return repro_setting.parse(s)


def is_phrase(text: str) -> bool:
    return parse(text) is not None


def test_files(changed: list) -> dict:
    """PURE. {'added': [...], 'modified': [...]} test files of a PR's file list."""
    from v2 import test_policy as tp  # noqa: PLC0415
    out: dict = {"added": [], "modified": []}
    for f in changed or []:
        name = str(f.get("filename") or "")
        if not name or not tp.is_test_path(name) or f.get("status") == "removed":
            continue
        out["added" if f.get("status") == "added" else "modified"].append(name)
    return out


def removal_brief(repo: str, items: list) -> str:
    """PURE. The removal step's brief for one repo (items: {num, title, added, modified})."""
    parts = []
    for it in items:
        bits = [f"PR #{it['num']} (step «{str(it.get('title') or '')[:120]}»)"]
        if it.get("added"):
            bits.append("delete the test files it ADDED: " + ", ".join(it["added"]))
        if it.get("modified"):
            bits.append("undo ONLY its edits to these existing test files (keep the rest of "
                        "each file): " + ", ".join(it["modified"]))
        parts.append(" — ".join(bits))
    return (f"In {repo}, remove the tests Squad added without being asked: " + "; ".join(parts)
            + ". Keep every test that existed before those PRs and every later change to these "
            "files. If a remaining file uses a helper from a deleted file, keep that one helper "
            "and say so in the PR description. Do not touch any production (non-test) code. "
            "The project must still build.")


def removal_title(repo: str, nums: list) -> str:
    ns = [f"#{n}" for n in nums]
    joined = ns[0] if len(ns) == 1 else ", ".join(ns[:-1]) + " and " + ns[-1]
    return f"Remove the tests Squad added in {repo} PR{'s' if len(ns) > 1 else ''} {joined}"


def _pos(ms: list, n: int, goal: Optional[int]) -> Optional[dict]:
    """PURE. The step «الخطوة n» of goal «الهدف goal» (else the current goal: the first one
    with a step not done)."""
    if goal:
        m = next((x for x in ms or [] if int(x.get("n") or 0) == int(goal)), None)
    else:
        m = next((x for x in ms or [] if any(s.get("status") not in _DONE
                                             for s in x.get("specs") or [])), None)
    specs = (m or {}).get("specs") or []
    if 1 <= int(n) <= len(specs):
        return {**specs[int(n) - 1], "_goal": (m or {}).get("n"), "_n": int(n)}
    return None


def find_step(ms: list, n: int, goal: Optional[int] = None) -> Optional[dict]:
    """PURE. By position in the goal; else by the step's id (an ops-style «2 شيلها» on #123)."""
    hit = _pos(ms, n, goal)
    if hit:
        return hit
    for m in ms or []:
        for i, s in enumerate(m.get("specs") or [], start=1):
            if int(s.get("id") or 0) == int(n):
                return {**s, "_goal": m.get("n"), "_n": i}
    return None


def dependants(ms: list, title: str) -> list:
    t = str(title or "").strip().lower()
    return [s for m in ms or [] for s in m.get("specs") or []
            if s.get("status") not in _DONE
            and t in {str(d).strip().lower() for d in s.get("depends_on") or []}]


# ── planning (reads; no change) ───────────────────────────────────────────

def _pr_info(tenant_id: str, url: str) -> dict:
    """{state, merged} of a PR (GET). {} = unknown."""
    try:
        from initiatives import pr_auto_reopen as par  # noqa: PLC0415
        return par._state(tenant_id, url) or {}
    except Exception as e:  # noqa: BLE001
        log.debug("owner_ask_pr_state_failed", error=str(e)[:120])
        return {}


def _changed(tenant_id: str, url: str) -> list:
    from initiatives import constraints  # noqa: PLC0415
    return constraints.pr_changes(tenant_id, url) or []


def plan_rm_tests(tenant_id: str, ms: list, nums: list, *, info=None, changes=None) -> dict:
    """{'remove': {repo: [items]}, 'redo': [items], 'none': [{num, why}], 'phase': id}."""
    out: dict = {"remove": {}, "redo": [], "none": [], "phase": None}
    steps = [s for m in ms or [] for s in m.get("specs") or []]
    cur = next((m for m in ms or [] if any(s.get("status") not in _DONE
                                           for s in m.get("specs") or [])), None) or \
        ((ms or [None])[-1] or {})
    out["phase"] = cur.get("id")
    for n in nums:
        hits = [(s, u) for s in steps for u in s.get("pr_urls") or []
                if re.search(rf"/pull/{int(n)}$", str(u))]
        if not hits:
            out["none"].append({"num": n, "why": "not_in_project"})
            continue
        for s, u in hits:
            st = (info or _pr_info)(tenant_id, u)
            tf = test_files((changes or _changed)(tenant_id, u))
            item = {"num": n, "url": u, "es": int(s["id"]), "title": s.get("title") or "",
                    "repo": s.get("repo") or "", **tf}
            if not tf["added"] and not tf["modified"]:
                out["none"].append({"num": n, "why": "no_tests"})
            elif st.get("merged"):
                out["remove"].setdefault(item["repo"], []).append(item)
            elif st.get("state") == "open":
                out["redo"].append(item)
            elif st:
                out["none"].append({"num": n, "why": "closed_unmerged"})
            else:
                out["none"].append({"num": n, "why": "unknown"})
    return out


# ── the confirm card ──────────────────────────────────────────────────────

_NONE = {"not_in_project": ("PR #{n} is not a PR of this project — nothing to do.",
                            "الـPR #{n} مش من هالمشروع — ما في شي نعمله."),
         "no_tests": ("PR #{n} has no test files — nothing to remove.",
                      "الـPR #{n} ما فيه ملفات tests — ما في شي ينشال."),
         "closed_unmerged": ("PR #{n} was closed without a merge — its tests are not in the code.",
                             "الـPR #{n} انسكّر بلا merge — الـtests تبعه مش بالكود."),
         "unknown": ("I can't read PR #{n} on GitHub right now.",
                     "ما قدرت إقرا الـPR #{n} من GitHub هلّق.")}


def card_lines(data: dict, lang: str) -> tuple:
    """PURE. (title, what lines) of the confirm card."""
    if data.get("op") == "repro":
        from v2 import repro_setting  # noqa: PLC0415
        now = repro_setting.state_line(data.get("state") or {}, lang)
        if data.get("on"):
            return (_t("Turn problem reproduction ON for this workspace?",
                       "أشغّل إعادة إنتاج المشكلة لهالمساحة؟", lang),
                    [now, _t("On: when a request repeats, Squad first reproduces the problem in a "
                             "sandbox (🔬) before a new change.",
                             "شغّالة: لما يتكرّر طلب، Squad بيعيد إنتاج المشكلة بـsandbox (🔬) قبل "
                             "أي تعديل جديد.", lang)])
        return (_t("Turn problem reproduction OFF for this workspace?",
                   "أوقّف إعادة إنتاج المشكلة لهالمساحة؟", lang),
                [now, _t("Off: no 🔬 sandbox runs; Squad still remembers earlier attempts.",
                         "موقّفة: ما في 🔬 sandbox؛ وSquad بيضل يتذكّر المحاولات اللي قبل.", lang)])
    if data.get("op") == "drop_step":
        title = _t("Remove this step from the plan?", "أشيل هالخطوة من الخطة؟", lang)
        what = [_t(f"Step {data.get('n')} of goal {data.get('goal')}: «{data.get('title')}» — "
                   "it will not be built (no PR).",
                   f"الخطوة {data.get('n')} من الهدف {data.get('goal')}: «{data.get('title')}» — "
                   "ما رح تنبنى (ولا PR).", lang)]
        deps = data.get("deps") or []
        if deps:
            names = "، ".join(f"«{d}»" for d in deps[:4]) if lang.startswith("ar") else \
                ", ".join(f"«{d}»" for d in deps[:4])
            what.append(_t(f"The steps that waited for it continue without it: {names}.",
                           f"الخطوات اللي كانت ناطرتها بتكمّل بلاها: {names}.", lang))
        return title, what
    title = _t("Remove the tests from these PRs?", "أشيل الـtests من هالـPRs؟", lang)
    what = []
    for repo, items in (data.get("remove") or {}).items():
        n_files = sum(len(i.get("added") or []) + len(i.get("modified") or []) for i in items)
        refs = ", ".join(f"#{i['num']}" for i in items)
        what.append(_t(f"{repo} {refs}: a new step deletes / undoes {n_files} test file(s) — "
                       "nothing else; its PR comes for your review.",
                       f"{repo} {refs}: خطوة جديدة بتشيل {n_files} ملف tests — وبس؛ والـPR "
                       "تبعها بيجيك للمراجعة.", lang))
    for i in data.get("redo") or []:
        n_files = len(i.get("added") or []) + len(i.get("modified") or [])
        what.append(_t(f"PR #{i['num']} is still open: I redo its step without the {n_files} "
                       "test file(s); the PR is replaced by the new one.",
                       f"الـPR #{i['num']} لسّا مفتوح: بعيد الخطوة بلا الـ{n_files} ملف tests، "
                       "والـPR الجديد بيحلّ محلّه.", lang))
    for x in data.get("none") or []:
        en, ar = _NONE.get(x.get("why"), _NONE["unknown"])
        what.append(_t(en, ar, lang).format(n=x.get("num")))
    return title, what


def actionable(data: dict) -> bool:
    return data.get("op") in ("drop_step", "repro") or bool(data.get("remove") or data.get("redo"))


def confirm_text(data: dict, lang: str) -> str:
    from chat import card_layout as cl  # noqa: PLC0415
    title, what = card_lines(data, lang)
    return cl.compose(cl.Layout(emoji="⚠️", lang=lang, project=data.get("project") or "",
                                title=title, what=what))


def confirm_buttons(lang: str) -> list:
    from chat.cards import (
        Button,  # noqa: PLC0415
        localize_buttons,  # noqa: PLC0415 — Arabic from chat/cards.AR_LABELS
    )
    return localize_buttons([Button("yes", "✅ Yes", "primary"), Button("no", "✖️ No")], lang)


def may_decide(tenant_id: str, iid: str, user_id: str) -> bool:
    from initiatives import no_merge  # noqa: PLC0415
    return no_merge.may_decide(tenant_id, iid, user_id)


NOT_OWNER = ("Only the project's decision-maker can do this.",
             "بس صاحب القرار بالمشروع بيقدر يعمل هيك.")


def _tree(tenant_id: str, iid: str) -> list:
    from initiatives import plan_store  # noqa: PLC0415
    return plan_store.tree(tenant_id, iid) or []


def build(tenant_id: str, ini: dict, req: dict, quote: str) -> dict:
    """The confirm card's data for a parsed request (reads only)."""
    ms = _tree(tenant_id, ini["id"])
    base = {"iid": ini["id"], "project": ini.get("name") or "", "quote": str(quote or "")[:500],
            "op": req["op"]}
    if req["op"] == "drop_step":
        s = find_step(ms, req["n"], req.get("goal"))
        if not s:
            return {**base, "error": "no_step", "n": req["n"]}
        from initiatives import owner_request  # noqa: PLC0415
        if s.get("status") not in owner_request.DROPPABLE:
            return {**base, "error": "not_droppable", "n": s["_n"], "title": s.get("title"),
                    "status": s.get("status")}
        return {**base, "es": int(s["id"]), "n": s["_n"], "goal": s.get("_goal"),
                "title": s.get("title") or "",
                "deps": [d.get("title") for d in dependants(ms, s.get("title"))]}
    return {**base, **plan_rm_tests(tenant_id, ms, req["prs"])}


def _error_line(data: dict, lang: str) -> str:
    e = data.get("error")
    if e == "no_step":
        return _t(f"I can't find step {data.get('n')} in this project's current goal — write it "
                  "like «remove step 3» or «remove step 3 of goal 6».",
                  f"ما لقيت الخطوة {data.get('n')} بالهدف الحالي — اكتبها هيك «شيل الخطوة 3» أو "
                  "«شيل الخطوة 3 من الهدف 6».", lang)
    if e == "not_droppable":
        return _t(f"Step {data.get('n')} «{data.get('title')}» already started ({data.get('status')})"
                  " — only a step that has not started can be removed.",
                  f"الخطوة {data.get('n')} «{data.get('title')}» بلّشت ({data.get('status')}) — "
                  "بس خطوة ما بلّشت بتنشال.", lang)
    return _t("I couldn't do it — try again.", "ما زبطت — جرّب كمان مرة.", lang)


async def ask(here, user: dict, ini: dict, req: dict, quote: str) -> str:
    """Owner check → the confirm card in this chat. Returns the reply text."""
    lang = here.lang
    if not enabled(here.tenant_id):
        return _t("This isn't enabled here.", "هالشي مش مفعّل هون.", lang)
    if not may_decide(here.tenant_id, ini["id"], user.get("id") or ""):
        _audit(here.tenant_id, ini["id"], user, "refused", {"op": req.get("op"),
                                                            "why": "not_owner"}, here.channel)
        return _t(*NOT_OWNER, lang)
    data = await asyncio.to_thread(build, here.tenant_id, ini, req, quote)
    if data.get("error"):
        return _error_line(data, lang)
    if not actionable(data):
        return "\n".join(card_lines(data, lang)[1]) or _error_line({}, lang)
    from chat import ui  # noqa: PLC0415
    card = ui.make(here, KIND, confirm_text(data, lang), confirm_buttons(lang), data)
    return await ui.present(here, card)


# ── the action (after ✅) ─────────────────────────────────────────────────

def _audit(tenant_id: str, iid: str, user: dict, what: str, details: dict, channel: str) -> None:
    try:
        from security import audit  # noqa: PLC0415
        uid = str((user or {}).get("id") or "")
        audit.record(f"project.owner_request.{what}", tenant_id=tenant_id, actor=uid,
                     actor_name=str((user or {}).get("name") or uid)[:120], target=iid,
                     project_id=iid, channel=channel or "chat", details=details)
    except Exception as e:  # noqa: BLE001
        log.warning("owner_ask_audit_failed", error=str(e)[:160])


def execute(tenant_id: str, data: dict, user: dict, *, channel: str = "") -> dict:
    """Run the confirmed request as the clicking user (owner-only). Never raises."""
    iid = data.get("iid") or ""
    uid = str((user or {}).get("id") or "")
    try:
        if not enabled(tenant_id):
            return {"ok": False, "why": "disabled"}
        if data.get("op") == "repro":
            from v2 import repro_setting  # noqa: PLC0415
            if not repro_setting.is_owner(tenant_id, user):
                _audit(tenant_id, "", user, "refused", {"op": "repro", "why": "not_owner"},
                       channel)
                return {"ok": False, "why": "not_owner", "op": "repro"}
            res = repro_setting.set_on(tenant_id, bool(data.get("on")), actor=uid,
                                       actor_name=str((user or {}).get("name") or uid),
                                       channel=channel or "chat")
            return {**res, "op": "repro"}
        if not may_decide(tenant_id, iid, uid):
            _audit(tenant_id, iid, user, "refused", {"op": data.get("op"), "why": "not_owner"},
                   channel)
            return {"ok": False, "why": "not_owner"}
        from initiatives import owner_request  # noqa: PLC0415
        at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        quote = data.get("quote") or ""
        if data.get("op") == "drop_step":
            res = owner_request.drop_step(tenant_id, iid, int(data.get("es") or 0),
                                          owner_user_id=uid, quote=quote, at=at)
            _audit(tenant_id, iid, user, "step_drop", {"epic_spec": data.get("es"),
                                                       "result": owner_request.summary(res),
                                                       "quote": quote}, channel)
            return {**res, "op": "drop_step"}
        out: dict = {"ok": True, "op": "rm_tests", "added": [], "redone": [], "errors": []}
        steps = []
        for repo, items in (data.get("remove") or {}).items():
            steps.append({"title": removal_title(repo, [i["num"] for i in items]), "repo": repo,
                          "brief": removal_brief(repo, items),
                          "files": [f for i in items for f in (i.get("added") or [])
                                    + (i.get("modified") or [])]})
        if steps:
            r = owner_request.add_removal_steps(tenant_id, iid, phase_id=int(data.get("phase") or 0),
                                                steps=steps, owner_user_id=uid, quote=quote, at=at)
            out["added"] = r.get("added") or []
            if not r.get("ok"):
                out["errors"].append(r.get("error") or "add failed")
        from initiatives import step_redo  # noqa: PLC0415
        for i in data.get("redo") or []:
            files = ", ".join((i.get("added") or []) + (i.get("modified") or []))
            note = (f"The decision-maker asked to remove the tests from PR #{i['num']} (his words: "
                    f"«{quote}»): deliver the same change WITHOUT these test files: {files}. "
                    "No new test.")
            r = step_redo.redo(tenant_id, iid, int(i["es"]), user, note, channel=channel)
            (out["redone"] if r.get("ok") else out["errors"]).append(
                i["num"] if r.get("ok") else f"#{i['num']}: {r.get('why')}")
        out["ok"] = bool(out["added"] or out["redone"]) or not out["errors"]
        _audit(tenant_id, iid, user, "tests_removal",
               {"added": out["added"], "redone": out["redone"], "errors": out["errors"],
                "quote": quote, "prs": [i["num"] for v in (data.get("remove") or {}).values()
                                        for i in v] + [i["num"] for i in data.get("redo") or []]},
               channel)
        return out
    except Exception as e:  # noqa: BLE001
        log.warning("owner_ask_execute_failed", initiative_id=iid, error=str(e)[:300])
        return {"ok": False, "why": "error"}


def done_line(res: dict, data: dict, lang: str) -> str:
    """PURE. The reply after ✅."""
    if res.get("op") == "repro" and res.get("ok"):
        from v2 import repro_setting  # noqa: PLC0415
        return "✅ " + repro_setting.state_line(res.get("after") or {}, lang)
    if not res.get("ok"):
        if res.get("why") == "not_owner":
            return _t(*NOT_OWNER, lang)
        if res.get("error"):
            return _t(f"I couldn't do it: {res['error']}", f"ما زبطت: {res['error']}", lang)
        return _t("I couldn't do it — try again.", "ما زبطت — جرّب كمان مرة.", lang)
    if res.get("op") == "drop_step":
        return _t(f"🗑️ Done — step {data.get('n')} «{data.get('title')}» is out of the plan; the "
                  "steps after it continue.",
                  f"🗑️ تمام — شلت الخطوة {data.get('n')} «{data.get('title')}» من الخطة، "
                  "والخطوات اللي بعدها بتكمّل.", lang)
    parts = []
    if res.get("added"):
        parts.append(_t(f"🧹 Added {len(res['added'])} removal step(s) — their PRs come for your "
                        "review.", f"🧹 ضفت {len(res['added'])} خطوة لشيل الـtests — والـPRs "
                        "تبعها بتجيك للمراجعة.", lang))
    if res.get("redone"):
        refs = ", ".join(f"#{n}" for n in res["redone"])
        parts.append(_t(f"🔁 Redoing {refs} without the tests.", f"🔁 عم بعيد {refs} بلا الـtests.",
                        lang))
    if res.get("errors"):
        parts.append(_t("⚠️ Not done: ", "⚠️ ما زبط: ", lang) + "; ".join(map(str, res["errors"])))
    return " ".join(parts) or _t("Nothing to do.", "ما في شي لنعمله.", lang)


async def click(here, user: dict, a: dict, key: str, data: dict) -> str:
    """✅ / ✖️ on the confirm card (claimed once by chat/ui — the second tap)."""
    lang = here.lang
    if key != "yes":
        return _t("↩️ OK — nothing changed.", "↩️ تمام — ما تغيّر شي.", lang)
    res = await asyncio.to_thread(execute, here.tenant_id, data, user, channel=here.channel)
    return done_line(res, data, lang)


# ── entries ───────────────────────────────────────────────────────────────

def _resolve(tenant_id: str, user_id: str, req: dict) -> tuple:
    """(project | None, candidates). rm_tests: the project that has those PRs."""
    from chat import resolver  # noqa: PLC0415
    from initiatives import store  # noqa: PLC0415
    res = resolver.resolve(tenant_id, user_id, "", prefer_open_gate=True)
    if res.project and (req["op"] != "rm_tests" or _has_prs(tenant_id, res.project, req)):
        return res.project, [res.project]
    pool = [p for p in (res.candidates or store.list_for_tenant(tenant_id, limit=50) or [])
            if (p.get("status") or "") not in ("done", "cancelled", "archived")]
    if req["op"] == "rm_tests":
        pool = [p for p in pool if _has_prs(tenant_id, p, req)]
    pool = [p for p in pool if may_decide(tenant_id, p["id"], user_id)] or pool
    return (pool[0] if len(pool) == 1 else None), pool


def _has_prs(tenant_id: str, ini: dict, req: dict) -> bool:
    nums = {int(n) for n in req.get("prs") or []}
    for m in _tree(tenant_id, ini["id"]):
        for s in m.get("specs") or []:
            for u in s.get("pr_urls") or []:
                mm = re.search(r"/pull/(\d+)$", str(u))
                if mm and int(mm.group(1)) in nums:
                    return True
    return False


async def ask_repro(here, user: dict, req: dict, quote: str) -> str:
    """«وقّف / شغّل إعادة إنتاج المشكلة»: workspace owner only → the confirm card (state shown)."""
    from v2 import repro_setting  # noqa: PLC0415
    lang = here.lang
    if not await asyncio.to_thread(repro_setting.is_owner, here.tenant_id, user):
        _audit(here.tenant_id, "", user, "refused", {"op": "repro", "why": "not_owner"},
               here.channel)
        return _t("Only the workspace owner can change this.", "بس صاحب المساحة بيقدر يغيّر هالشي.",
                  lang)
    st = await asyncio.to_thread(repro_setting.state, here.tenant_id)
    if req.get("on") is None or bool(req["on"]) == bool(st.get("on")) or st.get("env_off"):
        return repro_setting.state_line(st, lang)
    data = {"op": "repro", "on": bool(req["on"]), "state": st, "quote": str(quote or "")[:300]}
    from chat import ui  # noqa: PLC0415
    card = ui.make(here, KIND, confirm_text(data, lang), confirm_buttons(lang), data)
    return await ui.present(here, card)


async def maybe_typed(origin, user: dict, text: str) -> Optional[str]:
    """chat/router: «شيل الـtests من PR #N» / «شيل الخطوة N» / «وقّف إعادة إنتاج المشكلة».
    None = not ours."""
    req = parse(text)
    if not req or not enabled(origin.tenant_id):
        return None
    if req["op"] == "repro":
        return await ask_repro(origin, user, req, text)
    ini, pool = await asyncio.to_thread(_resolve, origin.tenant_id, user["id"], req)
    log.info("owner_ask_typed", tenant_id=origin.tenant_id, op=req["op"], found=bool(ini),
             candidates=len(pool))
    if not ini:
        names = "، ".join(p.get("name") or "" for p in pool[:4]) if origin.lang.startswith("ar") \
            else ", ".join(p.get("name") or "" for p in pool[:4])
        return _t(f"Which project? Open it first (📊 status), then send it again. {names}".strip(),
                  f"أي مشروع؟ افتحه أوّل (📊 الحالة) وابعتها كمان مرة. {names}".strip(), origin.lang)
    from chat import resolver  # noqa: PLC0415
    resolver.remember(origin.tenant_id, user["id"], ini["id"])
    return await ask(origin, user, ini, req, text)


async def entry_pr(here, user: dict, a: dict, data: dict) -> str:
    """«🧹 شيل الـtests» on a PR card."""
    from initiatives import store  # noqa: PLC0415
    ini = store.get(here.tenant_id, data.get("iid") or "") or {}
    m = re.search(r"/pull/(\d+)", str(data.get("url") or ""))
    if not ini or not m:
        return _t("That PR card is too old — write «remove the tests from PR #N».",
                  "هالبطاقة قديمة — اكتب «شيل الـtests من PR #N».", here.lang)
    quote = _t(f"🧹 remove the tests (PR #{m.group(1)} card)",
               f"🧹 شيل الـtests (بطاقة الـPR #{m.group(1)})", here.lang)
    return await ask(here, user, ini, {"op": "rm_tests", "prs": [int(m.group(1))]}, quote)


async def entry_step_text(here, user: dict, iid: str, text: str) -> str:
    """The number typed after «🗑️ شيل خطوة…» on the status card."""
    from initiatives import store  # noqa: PLC0415
    ini = store.get(here.tenant_id, iid or "") or {}
    if not ini:
        return _t("That project isn't there any more.", "هالمشروع ما عاد موجود.", here.lang)
    req = parse(text)
    if not req or req["op"] != "drop_step":
        nums = [int(x) for x in re.findall(r"\d+", text or "")]
        if not nums:
            return _t("Write the step number, e.g. 3 (or «3 of goal 6»).",
                      "اكتب رقم الخطوة، مثلاً 3 (أو «3 من الهدف 6»).", here.lang)
        req = {"op": "drop_step", "n": nums[0], "goal": nums[1] if len(nums) > 1 else None}
    return await ask(here, user, ini, req, text)


async def pending_step(user: dict, a: dict, p: dict, text: str, phone: str, channel: str,
                       chat_id: str, lang: str) -> str:
    """chat/ui.consume_text: the step number typed after «🗑️ شيل خطوة…» (status card)."""
    from chat.ui import Origin, session_key  # noqa: PLC0415
    subj = a.get("subject_json") or {}
    here = Origin(a.get("tenant_id") or "", user["id"], channel,
                  session_key(channel, user["id"], phone), chat_id, subj.get("lang") or lang)
    if (text or "").strip().lower() in ("cancel", "الغاء", "إلغاء"):
        return _t("↩️ OK — nothing changed.", "↩️ تمام — ما تغيّر شي.", here.lang)
    return await entry_step_text(here, user, (subj.get("ui") or {}).get("iid") or "", text)


async def pending_text(user: dict, a: dict, p: dict, text: str, phone: str, channel: str,
                       chat_id: str, lang: str) -> str:
    """chat/ui.consume_text: 🗑️ step number here; the 🔁 note goes to step_redo as before."""
    if a.get("kind") == "project_control" and p.get("key") == STEP_KEY:
        return await pending_step(user, a, p, text, phone, channel, chat_id, lang)
    from initiatives import step_redo  # noqa: PLC0415
    return await step_redo.pending_note(user, a, p, text, phone, channel, chat_id, lang)


async def route_click(here, user: dict, a: dict, key: str, data: dict) -> str:
    """chat/ui._do: «🧹» on a PR card (progress) / ✅ / ✖️ on the confirm card; every other
    owner step action (no-merge / merge-batch / redo / ⛔) goes to no_merge.click as before."""
    if a.get("kind") == KIND and (data or {}).get("op") == "migration":   # 2026-11-08 M4 card
        from v2 import migration_owner  # noqa: PLC0415
        return await migration_owner.click(here, user, a, key, data)
    if a.get("kind") == "progress" and key == PR_KEY:
        return await entry_pr(here, user, a, data)
    if a.get("kind") == KIND:
        return await click(here, user, a, key, data)
    from initiatives import no_merge  # noqa: PLC0415
    return await no_merge.click(here, user, a, key, data)


def prompt_for(kind: str, key: str, lang: str) -> str:
    """chat/ui._prompt: the needs-text prompt of 🔁 (step_redo) / 🗑️ (step number)."""
    if kind == "project_control" and key == STEP_KEY:
        return step_prompt(lang)
    from initiatives import step_redo  # noqa: PLC0415
    return step_redo.prompt(lang)


def step_prompt(lang: str) -> str:
    return _t("🗑️ Which step should I remove? Send its number as in «Step N» (e.g. 3, or "
              "«3 of goal 6»). Only a step that has not started. Type cancel to stop.",
              "🗑️ أي خطوة بدك شيلها؟ ابعت رقمها متل «الخطوة N» (مثلاً 3، أو «3 من الهدف 6»). "
              "بس خطوة ما بلّشت. اكتب cancel لتلغي.", lang)


def pr_option(tenant_id: str, iid: str, user_id: str, lang: str) -> list:
    """«🧹 شيل الـtests» for the owner on a PR card ([] otherwise)."""
    try:
        if enabled(tenant_id) and may_decide(tenant_id, iid, user_id):
            from dataclasses import asdict  # noqa: PLC0415

            from chat.cards import Button, localize_buttons  # noqa: PLC0415
            return [asdict(b) for b in localize_buttons([Button(PR_KEY, "🧹 Remove the tests")],
                                                        lang)]
    except Exception as e:  # noqa: BLE001
        log.debug("owner_ask_pr_option_failed", error=str(e)[:120])
    return []


def step_button(tenant_id: str, ini: dict, user: dict, lang: str = "en") -> list:
    """«🗑️ شيل خطوة…» for the owner on the status card when a step can still be removed."""
    try:
        if not enabled(tenant_id) or not may_decide(tenant_id, ini["id"], (user or {}).get("id")
                                                    or ""):
            return []
        from initiatives import owner_request  # noqa: PLC0415
        if not any(s.get("status") in owner_request.DROPPABLE for m in _tree(tenant_id, ini["id"])
                   for s in m.get("specs") or []):
            return []
        from chat.cards import (
            Button,  # noqa: PLC0415
            localize_buttons,  # noqa: PLC0415
        )
        return localize_buttons([Button(STEP_KEY, "🗑️ Remove a step…", needs_text=True)], lang)
    except Exception as e:  # noqa: BLE001
        log.debug("owner_ask_step_button_failed", error=str(e)[:120])
        return []


__all__ = ["actionable", "ask", "build", "card_lines", "click", "confirm_text", "done_line",
           "enabled", "entry_pr", "entry_step_text", "execute", "find_step", "maybe_typed",
           "parse", "plan_rm_tests", "pr_option", "removal_brief", "step_button", "step_prompt",
           "test_files"]
