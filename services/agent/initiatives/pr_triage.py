"""initiatives/pr_triage.py — Squad cleans up its OWN stray / stale PRs (2026-11-01).

Owner (Alex, 2026-11-01): "Squad itself handles stray/stale Squad PRs, not the
operator." Acme had 30 open squadcode/* PRs from June–October (Stripe, CRM,
SEO, MCP…), most from requests that were cancelled, failed or never merged, and
the goal-1 card cited 21 of them although they have nothing to do with it.

A stale Squad PR (PURE: stale_why):
  * opened by Squad (our bot on a squadcode/* branch — step_bounds.is_ours), AND
  * its request / session / project is cancelled, failed, rejected or
    superseded, OR it is open > 14 days with no activity (no commit, no comment:
    GitHub's updated_at).

One grouped card per batch to the person who asked (the spec's requester, else
the project's decision-maker, else the workspace owner), in their language: per
PR the title, repo#, age, the original request and why it is stale, and
  🗑️ سكّر            close the PR with a comment from Squad (the branch stays)
  📌 خلّيه            don't ask about it for 30 days
  🔁 حوّله لطلب جديد  start a new request from it (the PR stays open)
per PR (≤ 7 PRs) or per repo group, plus «🗑️ سكّر الكل» behind a confirmation.
Typed: /prs (or «نضّف الـPRs»), «سكّر 3» · «خلّيه 3» · «حوّل 3», and
"/project change <project> نضّف" opens it for that project.

Never auto-closes: a PR is closed only on its owner's click / typed choice.
Weekly at most per person (the daily cron skips anyone who got a card in the
last 7 days); a terminated project asks ONCE about its open PRs (same card).
(default on; off = no cron card, no project-end card; /prs
still answers). State: alembic 109 (pr_triage_items, pr_triage_cards).
"""
from __future__ import annotations

import asyncio
import json
import re
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Optional

from observability.logging import get_logger

log = get_logger(__name__)

KIND = "pr_triage"
STALE_DAYS = 14
SNOOZE_DAYS = 30
CARD_GAP_DAYS = 7
MAX_ITEMS = 30
ITEM_BUTTONS_MAX = 7          # ≤ 7 PRs: 3 buttons each + close-all ≤ 25 (Slack's cap)
MAX_GROUP_BUTTONS = 12
DEAD_SPEC = ("cancelled", "failed", "rejected")
DEAD_SESSION = ("cancelled", "failed", "superseded")
ENDED_INI = ("cancelled", "archived")
FINAL = ("closed", "converted", "closing")


def enabled() -> bool:
    return True


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def _db():
    import db  # noqa: PLC0415 — late import: tests monkeypatch db
    return db


# ── PURE ────────────────────────────────────────────────────────────────

def _ts(v) -> Optional[datetime]:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    try:
        t = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except (TypeError, ValueError) as e:
        log.debug("pr_triage_bad_ts", error=str(e)[:80])
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def days_since(v, now: datetime) -> int:
    t = _ts(v)
    return max(0, int((now - t).total_seconds() // 86400)) if t else 0


def stale_why(pr: dict, origin: Optional[dict], now: datetime, *,
              stale_days: int = STALE_DAYS) -> list:
    """PURE. Why one of OUR open PRs is stale: [{code, ...}] ([] = not stale).
    codes: project_ended (name) · spec_cancelled|failed|rejected ·
    session_cancelled|failed|superseded · step_dropped · idle (days)."""
    o = origin or {}
    out = []
    if o.get("ini_status") in ENDED_INI:
        out.append({"code": "project_ended", "name": o.get("ini_name") or ""})
    if o.get("spec_state") in DEAD_SPEC:
        out.append({"code": f"spec_{o['spec_state']}"})
    elif o.get("session_state") in DEAD_SESSION:
        out.append({"code": f"session_{o['session_state']}"})
    if o.get("step_status") in ("skipped", "superseded"):
        out.append({"code": "step_dropped"})
    idle = min(days_since(pr.get("created_at"), now), days_since(pr.get("updated_at"), now))
    if idle > stale_days:
        out.append({"code": "idle", "days": idle})
    return out


_WHY = {
    "project_ended": ("its project «{name}» was terminated", "مشروعه «{name}» انتهى"),
    "spec_cancelled": ("its request was cancelled", "الطلب تبعه انلغى"),
    "spec_failed": ("its request failed", "الطلب تبعه فشل"),
    "spec_rejected": ("its request was rejected", "الطلب تبعه انرفض"),
    "session_cancelled": ("its session was cancelled", "الجلسة تبعه انلغت"),
    "session_failed": ("its session failed", "الجلسة تبعه فشلت"),
    "session_superseded": ("a newer request replaced it", "في طلب أحدث بداله"),
    "step_dropped": ("its project step was skipped / redone", "خطوته بالمشروع انتخطّت أو انعادت"),
    "idle": ("no commit or comment for {days} days", "ما في commit ولا تعليق من {days} يوم"),
    "project_open": ("an open PR of this project", "PR مفتوح لهالمشروع"),
}


def why_text(whys: list, lang: str) -> str:
    ar = (lang or "en").startswith("ar")
    parts = []
    for w in whys or []:
        en_s, ar_s = _WHY.get(w.get("code") or "", ("", ""))
        s = ar_s if ar else en_s
        if s:
            parts.append(s.format(name=w.get("name") or "", days=w.get("days") or 0))
    return " · ".join(parts)


def _clip(s: str, n: int) -> str:
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def short_repo(full: str) -> str:
    return str(full or "").rsplit("/", 1)[-1]


def _untag(title: str) -> str:
    return re.sub(r"^\s*Squad\s*·\s*", "", str(title or ""))


def item_of(pr: dict, origin: Optional[dict], whys: list, now: datetime) -> dict:
    o = origin or {}
    return {"url": pr.get("html_url"), "repo": pr.get("repo"), "number": pr.get("number"),
            "branch": pr.get("head") or "", "title": _clip(_untag(pr.get("title")), 70),
            "request": _clip(o.get("request") or _untag(pr.get("title")), 300),
            "age": days_since(pr.get("created_at"), now), "whys": whys,
            "initiative_id": o.get("initiative_id") or "", "recipient": ""}


def select(prs: list, origins: dict, handled: dict, now: datetime, *,
           project_urls: Optional[set] = None) -> list:
    """PURE. The stale items: ours, still open, not closed / converted by us, not
    snoozed. project_urls (a project's own PRs — the project-end card or
    "/project change … نضّف") are listed even when not stale by the rules."""
    from initiatives.step_bounds import is_ours  # noqa: PLC0415
    out = []
    for p in prs or []:
        url = p.get("html_url") or ""
        if not url or not is_ours(p):
            continue
        h = handled.get(url) or {}
        if h.get("state") in FINAL:
            continue
        until = _ts(h.get("snooze_until")) if h.get("state") == "snoozed" else None
        if until and until > now:
            continue
        whys = stale_why(p, origins.get(url), now)
        if not whys and project_urls and url in project_urls:
            whys = [{"code": "project_open"}]
        if whys:
            out.append(item_of(p, origins.get(url), whys, now))
    out.sort(key=lambda i: (short_repo(i["repo"]).lower(), -int(i["number"] or 0)))
    return out[:MAX_ITEMS]


def groups(items: list) -> list:
    """PURE. [(repo, [item index, …])] in card order."""
    out: dict = {}
    for i, it in enumerate(items):
        out.setdefault(it["repo"], []).append(i)
    return list(out.items())


def _line(n: int, it: dict, lang: str, done: str = "") -> str:
    ar = (lang or "en").startswith("ar")
    age = _t(f"{it['age']} days old", f"عمره {it['age']} يوم", lang)
    head = f"{n}. #{it['number']} «{it['title']}» — {age}"
    if done:
        return f"{head}\n    {done}"
    return (f"{head}\n    " + ("الطلب: " if ar else "request: ")
            + f"«{_clip(it.get('request') or '', 90)}»\n    " + ("ليش: " if ar else "why: ")
            + why_text(it.get("whys") or [], lang))


_DONE_LABEL = {"closed": ("🗑️ closed (branch kept)", "🗑️ تسكّر (الفرع باقي)"),
               "closing": ("🗑️ closing…", "🗑️ عم يتسكّر…"),
               "snoozed": ("📌 kept — I won't ask for 30 days", "📌 خلّيناه — ما رح إسألك 30 يوم"),
               "converted": ("🔁 new request started", "🔁 بلّش طلب جديد")}


def card_text(items: list, lang: str, *, done: Optional[dict] = None, scope_name: str = "",
              confirm_all: bool = False) -> str:
    """PURE. The card body (one line block per PR, grouped by repo)."""
    done = done or {}
    ar = (lang or "en").startswith("ar")
    left = [it for it in items if it["url"] not in done]
    if scope_name:
        head = _t(f"🧹 Project «{scope_name}» ended — {len(items)} of its Squad PR(s) are still "
                  "open.", f"🧹 مشروع «{scope_name}» انتهى — في {len(items)} PR من Squad لسّا "
                  "مفتوحين.", lang)
    else:
        head = _t(f"🧹 Old Squad PRs — {len(items)} open and going nowhere.",
                  f"🧹 PRs قديمة من Squad — {len(items)} مفتوحين وما عم يمشوا.", lang)
    lines = [head, _t("I won't close anything myself — you decide.",
                      "ما رح سكّر شي لحالي — إنت بتقرّر.", lang)]
    for repo, idx in groups(items):
        lines += ["", f"📦 {short_repo(repo)} ({len(idx)})"]
        for i in idx:
            lab = _DONE_LABEL.get(done.get(items[i]["url"]) or "")
            lines.append(_line(i + 1, items[i], lang, (lab[1] if ar else lab[0]) if lab else ""))
    lines.append("")
    if not left:
        lines.append(_t("✅ All handled — thanks.", "✅ خلصنا منهن كلهن — يسلمو.", lang))
    elif confirm_all:
        lines.append(_t(f"⚠️ Close all {len(left)} remaining PR(s)? Each gets a comment from "
                        "Squad; the branches stay.",
                        f"⚠️ أكيد بدك تسكّر الـ{len(left)} PR الباقيين؟ كل واحد بياخد تعليق من "
                        "Squad والفروع بتضل.", lang))
    else:
        lines.append(_t("🗑️ Close = closed with a comment from Squad (the branch stays) · "
                        "📌 Keep = I won't ask for 30 days · 🔁 = a new request from the same "
                        "work.\nOr type: close 3 · keep 3 · new 3",
                        "🗑️ سكّر = بسكّره مع تعليق من Squad (الفرع بيضل) · 📌 خلّيه = ما بسألك "
                        "عنه 30 يوم · 🔁 = طلب جديد من نفس الشغل.\nأو اكتب: سكّر 3 · خلّيه 3 · "
                        "حوّل 3", lang))
    return "\n".join(lines)


def card_buttons(items: list, lang: str, *, done: Optional[dict] = None,
                 confirm_all: bool = False) -> list:
    """PURE. Per PR when the batch is small, else per repo group (🔁 only on a
    one-PR group — one new request from 11 unrelated PRs makes no sense; «حوّل 3»
    converts one of them). Keys: c|k|n<i> (PR), gc|gk|gn<g> (group), all →
    all_yes | all_no."""
    from chat.cards import Button  # noqa: PLC0415
    done = done or {}
    left = [i for i, it in enumerate(items) if it["url"] not in done]
    if not left:
        return []
    if confirm_all:
        return [Button("all_yes", _t(f"✅ Yes, close all ({len(left)})",
                                     f"✅ أكيد، سكّر الكل ({len(left)})", lang), "danger"),
                Button("all_no", _t("↩️ No, go back", "↩️ لا، رجّعني", lang))]
    out = []
    if len(left) <= ITEM_BUTTONS_MAX:
        for i in left:
            n = i + 1
            out += [Button(f"c{n}", _t(f"🗑️ Close {n}", f"🗑️ سكّر {n}", lang), "", False, n),
                    Button(f"k{n}", _t(f"📌 Keep {n}", f"📌 خلّيه {n}", lang), "", False, n),
                    Button(f"n{n}", _t(f"🔁 New request {n}", f"🔁 حوّله لطلب جديد {n}", lang),
                           "", False, n)]
    else:
        for g, (repo, idx) in enumerate(groups(items)[:MAX_GROUP_BUTTONS], start=1):
            rest = [i for i in idx if i in left]
            if not rest:
                continue
            name = short_repo(repo)
            out += [Button(f"gc{g}", _t(f"🗑️ Close {name} ({len(rest)})",
                                        f"🗑️ سكّر {name} ({len(rest)})", lang), "", False, g),
                    Button(f"gk{g}", _t(f"📌 Keep {name}", f"📌 خلّيه {name}", lang), "", False, g)]
            if len(rest) == 1:
                out.append(Button(f"gn{g}", _t(f"🔁 New request · {name}",
                                               f"🔁 حوّله لطلب جديد · {name}", lang), "", False, g))
    out.append(Button("all", _t(f"🗑️ Close all ({len(left)})", f"🗑️ سكّر الكل ({len(left)})",
                                lang), "danger", False, 99))
    return out[:25]


def targets(items: list, key: str, done: Optional[dict] = None) -> tuple:
    """PURE. key → (op, [item index]): op close | keep | new | confirm | back;
    ('', []) = not a triage key / already handled."""
    done = done or {}
    left = [i for i, it in enumerate(items) if it["url"] not in done]
    if key == "all":
        return "confirm", left
    if key == "all_no":
        return "back", []
    if key == "all_yes":
        return ("close", left) if left else ("", [])
    m = re.fullmatch(r"(g?)([ckn])(\d+)", key or "")
    if not m:
        return "", []
    op = {"c": "close", "k": "keep", "n": "new"}[m.group(2)]
    n = int(m.group(3))
    if m.group(1):
        gs = groups(items)
        if not 1 <= n <= len(gs):
            return "", []
        idx = [i for i in gs[n - 1][1] if i in left]
        return (op, idx) if idx and (op != "new" or len(idx) == 1) else ("", [])
    return (op, [n - 1]) if 1 <= n <= len(items) and (n - 1) in left else ("", [])


_TYPED = re.compile(r"^\s*(?P<op>close|keep|new|convert|سكر|خليه|حول)\s+"
                    r"(?P<nums>\d+(?:\s*[,،و]\s*\d+)*)\s*$", re.I)
_OPS = {"close": "close", "سكر": "close", "keep": "keep", "خليه": "keep", "new": "new",
        "convert": "new", "حول": "new"}
_TASHKEEL = re.compile(r"[\u064b-\u065f\u0670\u0640]")


def _plain(text: str) -> str:
    return _TASHKEEL.sub("", (text or "").translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")))


def parse_typed(text: str) -> Optional[tuple]:
    """PURE. «سكّر 3» / "close 2, 5" / «خلّيه 4» / «حوّل 1» → (op, [1-based n])."""
    m = _TYPED.match(_plain(text))
    if not m:
        return None
    return _OPS[m.group("op").lower()], [int(x) for x in re.findall(r"\d+", m.group("nums"))]


_CLEANUP = re.compile(
    r"^\s*(?:/?prs|(?:نضف|نظف)(?:\s*(?:ال|الـ)?\s*(?:prs?|pull\s*requests?|بي\s*ار\s*ز?))?|"
    r"clean(?:\s*it)?\s*up(?:\s+(?:the\s+)?(?:stray\s+|old\s+|stale\s+)?prs?)?|"
    r"close\s+(?:the\s+)?(?:stray|old|stale)\s+prs?|(?:stray|stale|old)\s+prs?)\s*[.!؟?]*\s*$",
    re.I)


def is_cleanup_phrase(text: str) -> bool:
    """PURE. «نضّف» / «نضّف الـPRs» / "clean it up" / "close the stray PRs" / "/prs"."""
    t = _plain(text).strip().replace("ـ", "")
    return bool(t) and len(t) <= 60 and bool(_CLEANUP.match(t))


def close_comment(item: dict, who: str) -> str:
    why = why_text(item.get("whys") or [], "en") or "stale"
    br = f" the branch `{item['branch']}` stays," if item.get("branch") else " the branch stays,"
    return (f"_Squad: closing this PR at {who or 'the owner'}'s request (stale-PR cleanup — "
            f"{why}). Nothing is deleted:{br} and the PR can be reopened any time._")


def convert_text(item: dict, lang: str) -> str:
    return (item.get("request") or item.get("title") or "") + "\n\n" + _t(
        f"(An earlier Squad PR for this was never merged: {item['url']} — continue from it or "
        "redo the work.)",
        f"(كان في PR قديم من Squad لهالشغل وما اندمج: {item['url']} — كمّل منه أو أعد الشغل.)",
        lang)


# ── IO: state (alembic 109) ─────────────────────────────────────────────

def handled(tenant_id: str) -> dict:
    rows = _db().fetch_all("SELECT pr_url, state, snooze_until FROM pr_triage_items "
                           "WHERE tenant_id = %s", (tenant_id,)) or []
    return {r["pr_url"]: r for r in rows}


def _mark(tenant_id: str, item: dict, state: str, user_id: str, action_id: str = "") -> bool:
    """Upsert the PR's state; a PR already closed / closing / converted never moves
    again (a second click is a no-op). True when THIS call wrote it."""
    snooze = f"now() + interval '{SNOOZE_DAYS} days'" if state == "snoozed" else "NULL"
    n = _db().execute(
        "INSERT INTO pr_triage_items (tenant_id, pr_url, repo, number, state, snooze_until, "
        f"decided_by, decided_at, action_id) VALUES (%s, %s, %s, %s, %s, {snooze}, %s, now(), %s) "
        "ON CONFLICT (tenant_id, pr_url) DO UPDATE SET state = EXCLUDED.state, "
        "snooze_until = EXCLUDED.snooze_until, decided_by = EXCLUDED.decided_by, "
        "decided_at = now(), action_id = EXCLUDED.action_id, updated_at = now() "
        "WHERE pr_triage_items.state NOT IN ('closed', 'converted', 'closing')",
        (tenant_id, item["url"], item.get("repo") or "", int(item.get("number") or 0), state,
         user_id, action_id or None))
    return bool(n)


def _set_state(tenant_id: str, url: str, frm: str, to: str) -> None:
    _db().execute("UPDATE pr_triage_items SET state = %s, updated_at = now() WHERE "
                  "tenant_id = %s AND pr_url = %s AND state = %s", (to, tenant_id, url, frm))


def last_card_at(tenant_id: str, user_id: str) -> Optional[datetime]:
    r = _db().fetch_one("SELECT max(sent_at) AS t FROM pr_triage_cards WHERE tenant_id = %s "
                        "AND user_id = %s AND trigger = 'weekly'", (tenant_id, user_id)) or {}
    return _ts(r.get("t")) if r.get("t") else None


def asked_scope(tenant_id: str, scope: str) -> bool:
    return bool(_db().fetch_one("SELECT 1 AS x FROM pr_triage_cards WHERE tenant_id = %s AND "
                                "scope = %s AND trigger = 'project_end' LIMIT 1",
                                (tenant_id, scope)))


def _record_card(tenant_id: str, user_id: str, action_id: str, trigger: str, scope: str,
                 urls: list, channel: str) -> None:
    _db().execute("INSERT INTO pr_triage_cards (tenant_id, user_id, action_id, trigger, scope, "
                  "pr_urls, channel) VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s)",
                  (tenant_id, user_id, action_id or None, trigger, scope or None,
                   json.dumps(urls), channel or None))


# ── IO: GitHub + where each PR came from ────────────────────────────────

_PR_URL = re.compile(r"github\.com/([\w.\-]+/[\w.\-]+)/pull/\d+", re.I)


def _jlist(v) -> list:
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError as e:
            log.debug("pr_triage_bad_json", error=str(e)[:80])
            return []
    return list(v or []) if isinstance(v, (list, tuple)) else []


def repo_fulls(tenant_id: str) -> list:
    """Every repo of the workspace + every repo Squad ever opened a PR in."""
    out: set = set()
    try:
        from initiatives import store  # noqa: PLC0415
        for r in store.tenant_repos(tenant_id):
            for g in r.get("github") or []:
                full = str(g).split("github.com/")[-1].strip("/")
                if full.count("/") == 1:
                    out.add(full)
    except Exception as e:  # noqa: BLE001
        log.info("pr_triage_tenant_repos_failed", tenant_id=tenant_id, error=str(e)[:160])
    for r in _db().fetch_all("SELECT DISTINCT pr_url FROM milestones WHERE tenant_id = %s AND "
                             "COALESCE(pr_url, '') <> ''", (tenant_id,)) or []:
        m = _PR_URL.search(r.get("pr_url") or "")
        if m:
            out.add(m.group(1))
    low: dict = {}
    for f in sorted(out):
        low.setdefault(f.lower(), f)
    return sorted(low.values())


def open_prs(tenant_id: str, fulls: list, getter=None) -> list:
    """Open PRs (GET only) with their dates; a repo that fails is skipped (logged)."""
    from identity.github_token import get_github_token  # noqa: PLC0415
    if getter is None:
        from initiatives.inventory_signals import _gh_get as getter  # noqa: PLC0415
    out = []
    for full in fulls:
        try:
            tok = get_github_token(tenant_id, full) or ""
            if not tok:
                log.info("pr_triage_no_token", repo=full)
                continue
            r = getter(f"https://api.github.com/repos/{full}/pulls", tok,
                       {"state": "open", "per_page": 100})
            if r.status_code != 200:
                log.info("pr_triage_list_failed", repo=full, status=r.status_code)
                continue
            for p in r.json() or []:
                out.append({"number": p.get("number"), "html_url": p.get("html_url"),
                            "user": (p.get("user") or {}).get("login"),
                            "head": (p.get("head") or {}).get("ref"), "repo": full,
                            "title": p.get("title"), "created_at": p.get("created_at"),
                            "updated_at": p.get("updated_at")})
        except Exception as e:  # noqa: BLE001
            log.info("pr_triage_list_error", repo=full, error=str(e)[:160])
    return out


def origins(tenant_id: str, prs: list) -> dict:
    """url → {spec_state, request, initiative_id, ini_status, ini_name,
    session_state, step_status, requester} (whatever Squad knows)."""
    urls = [p["html_url"] for p in prs if p.get("html_url")]
    if not urls:
        return {}
    branches = [p["head"] for p in prs if p.get("head")]
    by_branch = {p["head"]: p["html_url"] for p in prs if p.get("head")}
    db = _db()
    out: dict = {u: {} for u in urls}

    def url_of(r: dict, ucol: str, bcol: str) -> str:
        return r.get(ucol) if r.get(ucol) in out else by_branch.get(r.get(bcol) or "") or ""
    for r in db.fetch_all(
            "SELECT m.pr_url, m.pr_branch, s.id AS spec_id, s.state AS spec_state, "
            "s.user_message, s.initiative_id, s.phone, s.assignee_user_id FROM milestones m "
            "LEFT JOIN todos t ON t.id = m.todo_id LEFT JOIN specs s ON s.id = t.spec_id "
            "WHERE m.tenant_id = %s AND (m.pr_url = ANY(%s) OR m.pr_branch = ANY(%s)) "
            "ORDER BY m.updated_at ASC", (tenant_id, urls, branches)) or []:
        u = url_of(r, "pr_url", "pr_branch")
        if u and r.get("spec_id"):
            out[u].update(spec_id=r["spec_id"], spec_state=r.get("spec_state"),
                          request=(r.get("user_message") or "").strip(),
                          initiative_id=r.get("initiative_id") or out[u].get("initiative_id"),
                          requester=r.get("assignee_user_id") or r.get("phone") or "")
    for r in db.fetch_all("SELECT pr_url, branch_name, state FROM v2_sessions WHERE tenant_id = %s "
                          "AND (pr_url = ANY(%s) OR branch_name = ANY(%s)) ORDER BY updated_at",
                          (tenant_id, urls, branches)) or []:
        u = url_of(r, "pr_url", "branch_name")
        if u:
            out[u]["session_state"] = r.get("state")
    for r in db.fetch_all("SELECT es.status, es.pr_urls, e.initiative_id FROM epic_specs es "
                          "JOIN epics e ON e.id = es.epic_id WHERE e.tenant_id = %s",
                          (tenant_id,)) or []:
        for u in _jlist(r.get("pr_urls")):
            if u in out:
                out[u].update(step_status=r.get("status"),
                              initiative_id=out[u].get("initiative_id") or r.get("initiative_id"))
    iids = sorted({o["initiative_id"] for o in out.values() if o.get("initiative_id")})
    if iids:
        inis = {r["id"]: r for r in db.fetch_all(
            "SELECT id, name, status FROM initiatives WHERE tenant_id = %s AND id = ANY(%s)",
            (tenant_id, iids)) or []}
        for o in out.values():
            ini = inis.get(o.get("initiative_id") or "")
            if ini:
                o.update(ini_status=ini.get("status"), ini_name=ini.get("name") or "")
    return out


def recipient(tenant_id: str, origin: Optional[dict]) -> Optional[dict]:
    """The requester, else the project's decision-maker, else the workspace owner."""
    from initiatives import store  # noqa: PLC0415
    o = origin or {}
    cands = [o.get("requester") or ""]
    if o.get("initiative_id"):
        try:
            cands.append(store.resolve_cell(tenant_id, "initiative", o["initiative_id"],
                                            "charter_approval").get("A") or "")
        except Exception as e:  # noqa: BLE001
            log.debug("pr_triage_raci_failed", error=str(e)[:120])
    owner = _db().fetch_one("SELECT owner_id FROM tenants WHERE id = %s", (tenant_id,)) or {}
    cands.append(owner.get("owner_id") or "")
    for c in cands:
        if not c:
            continue
        u = store.get_user(c, tenant_id)
        if not u:
            row = _db().fetch_one("SELECT id FROM users WHERE tenant_id = %s AND phone = %s "
                                  "LIMIT 1", (tenant_id, c))
            u = store.get_user(row["id"], tenant_id) if row else None
        if u:
            return u
    return None


def project_urls(tenant_id: str, initiative_id: str) -> set:
    """Every PR a project's steps / specs ever opened."""
    out = {r["pr_url"] for r in _db().fetch_all(
        "SELECT m.pr_url FROM milestones m JOIN todos t ON t.id = m.todo_id JOIN specs s ON "
        "s.id = t.spec_id WHERE s.tenant_id = %s AND s.initiative_id = %s AND "
        "COALESCE(m.pr_url, '') <> ''", (tenant_id, initiative_id)) or []}
    for r in _db().fetch_all("SELECT es.pr_urls FROM epic_specs es JOIN epics e ON e.id = "
                             "es.epic_id WHERE e.tenant_id = %s AND e.initiative_id = %s",
                             (tenant_id, initiative_id)) or []:
        out |= set(_jlist(r.get("pr_urls")))
    return out


def scan(tenant_id: str, *, initiative_id: str = "", getter=None,
         now: Optional[datetime] = None) -> list:
    """The stale items of a workspace (only initiative_id's PRs when given, all of
    its open ones included), each with its recipient id. Read-only."""
    now = now or datetime.now(timezone.utc)
    prs = open_prs(tenant_id, repo_fulls(tenant_id), getter=getter)
    orig = origins(tenant_id, prs)
    scope = project_urls(tenant_id, initiative_id) if initiative_id else None
    items = select(prs, orig, handled(tenant_id), now, project_urls=scope)
    if initiative_id:
        items = [i for i in items if i["url"] in (scope or set())
                 or i.get("initiative_id") == initiative_id]
    who: dict = {}
    for it in items:
        o = orig.get(it["url"]) or {}
        key = (o.get("requester") or "", o.get("initiative_id") or "")
        if key not in who:
            who[key] = (recipient(tenant_id, o) or {}).get("id") or ""
        it["recipient"] = who[key]
    return items


# ── the card ────────────────────────────────────────────────────────────

def _lang(tenant_id: str, user: dict, hint: str = "ar") -> str:
    try:
        from initiatives import lang as ilang  # noqa: PLC0415
        return ilang.resolve(tenant_id, user, initiative_id="", hint=hint) or hint
    except Exception as e:  # noqa: BLE001
        log.debug("pr_triage_lang_failed", error=str(e)[:120])
        return (user or {}).get("lang") or hint


def _scope_name(tenant_id: str, scope: str) -> str:
    if not (scope or "").startswith("project:"):
        return ""
    from initiatives import store  # noqa: PLC0415
    return (store.get(tenant_id, scope.split(":", 1)[1]) or {}).get("name") or ""


def make_card(origin, items: list, *, scope: str = "", trigger: str = "",
              ended: bool = False) -> dict:
    from chat import ui  # noqa: PLC0415
    name = _scope_name(origin.tenant_id, scope) if ended else ""
    return ui.make(origin, KIND, card_text(items, origin.lang, scope_name=name),
                   card_buttons(items, origin.lang),
                   {"items": items, "scope": scope, "trigger": trigger, "scope_name": name})


async def send(tenant_id: str, user: dict, items: list, *, trigger: str, scope: str = "",
               prefer: str = "") -> dict:
    """Deliver ONE triage card to someone who isn't in a chat with us right now
    (the weekly batch / a terminated project). prefer='slack' → their Slack DM."""
    from chat import guide_cards  # noqa: PLC0415
    lang = _lang(tenant_id, user)
    made: dict = {}
    ended = trigger == "project_end"

    def build(origin):
        made["p"] = make_card(origin, items, scope=scope, trigger=trigger, ended=ended)
        return made["p"]
    if prefer:
        res = await _send_prefer(tenant_id, user, build, lang, prefer)
    else:
        res = await guide_cards.push(tenant_id, user, build, lang=lang, kind=KIND,
                                     fallback=card_text(items, lang))
    aid = (made.get("p") or {}).get("action_id") or ""
    if res.get("sent"):
        _record_card(tenant_id, user["id"], aid, trigger, scope, [i["url"] for i in items],
                     res.get("channel") or "")
    log.info("pr_triage_card", tenant_id=tenant_id, user_id=user.get("id"), trigger=trigger,
             scope=scope, prs=len(items), sent=bool(res.get("sent")), channel=res.get("channel"),
             action_id=aid, error=res.get("error") or "")
    return {**res, "action_id": aid}


async def _send_prefer(tenant_id: str, user: dict, build, lang: str, prefer: str) -> dict:
    from chat import guide_cards, repo  # noqa: PLC0415
    from initiatives import flag  # noqa: PLC0415
    if not flag.user_live(tenant_id, user["id"]):
        return {"sent": False, "channel": "", "error": "suppressed"}
    p = build(guide_cards.push_origin(tenant_id, user, lang))
    try:
        d = await guide_cards._deliver_chain(tenant_id, user, p, p.get("text") or "", prefer)
        return {"sent": True, "channel": d.channel, "error": ""}
    except Exception as e:  # noqa: BLE001
        log.warning("pr_triage_deliver_failed", tenant_id=tenant_id, error=str(e)[:200])
        repo.supersede(p["action_id"], "expired")
        return {"sent": False, "channel": "", "error": str(e)[:200]}


async def weekly(tenant_id: str, *, now: Optional[datetime] = None, force: bool = False,
                 prefer: str = "") -> dict:
    """One workspace: its stale PRs, one card per recipient — unless that person
    got one in the last 7 days (force = an explicit one-off trigger)."""
    now = now or datetime.now(timezone.utc)
    items = await asyncio.to_thread(scan, tenant_id, now=now)
    by_user: dict = {}
    for it in items:
        if it.get("recipient"):
            by_user.setdefault(it["recipient"], []).append(it)
    out = {"tenant_id": tenant_id, "stale": len(items), "cards": 0, "skipped": 0,
           "action_ids": []}
    from initiatives import store  # noqa: PLC0415
    for uid, its in by_user.items():
        last = last_card_at(tenant_id, uid)
        if last and not force and (now - last).days < CARD_GAP_DAYS:
            out["skipped"] += 1
            continue
        user = store.get_user(uid, tenant_id)
        if not user:
            continue
        res = await send(tenant_id, user, its, trigger="weekly", prefer=prefer)
        if res.get("sent"):
            out["cards"] += 1
            out["action_ids"].append(res.get("action_id"))
    log.info("pr_triage_weekly", tenant_id=tenant_id, stale=out["stale"], cards=out["cards"],
             skipped=out["skipped"])
    return out


async def sweep(ctx=None) -> dict:
    """Daily cron (07:40 UTC), every workspace with GitHub; weekly at most per person."""
    from job_queue.cron_lock import try_acquire_cron_lock  # noqa: PLC0415
    if not try_acquire_cron_lock("pr_triage_sweep", ttl_seconds=3600):
        return {"skipped": "leader_lock"}
    rows = await asyncio.to_thread(
        _db().fetch_all, "SELECT id FROM tenants WHERE COALESCE(github_connected, false) AND "
        "COALESCE(status, 'active') NOT IN ('deleted', 'suspended', 'cancelled')", ()) or []
    cards = 0
    for r in rows:
        try:
            cards += (await weekly(r["id"])).get("cards", 0)
        except Exception as e:  # noqa: BLE001 — one workspace never stops the others
            log.warning("pr_triage_tenant_failed", tenant_id=r.get("id"), error=str(e)[:200])
    return {"tenants": len(rows), "cards": cards}


async def on_project_end(tenant_id: str, initiative_id: str, actor: dict) -> dict:
    """A terminated project asks ONCE what to do with its open Squad PRs."""
    scope = f"project:{initiative_id}"
    if await asyncio.to_thread(asked_scope, tenant_id, scope):
        return {"skipped": True}
    items = await asyncio.to_thread(scan, tenant_id, initiative_id=initiative_id)
    if not items:
        return {"prs": 0}
    from initiatives import store  # noqa: PLC0415
    user = store.get_user((actor or {}).get("id") or "", tenant_id) or store.get_user(
        items[0].get("recipient") or "", tenant_id)
    if not user:
        log.info("pr_triage_project_end_no_recipient", tenant_id=tenant_id,
                 initiative_id=initiative_id)
        return {"prs": len(items), "error": "no_recipient"}
    return await send(tenant_id, user, items, trigger="project_end", scope=scope)


def schedule_project_end(tenant_id: str, initiative_id: str, actor: dict) -> None:
    try:
        from chat import actions  # noqa: PLC0415
        actions._bg(on_project_end(tenant_id, initiative_id, actor), "pr_triage_project_end")
    except Exception as e:  # noqa: BLE001 — the termination itself already happened
        log.warning("pr_triage_project_end_schedule_failed", error=str(e)[:160])


def _is_owner(tenant_id: str, user: dict) -> bool:
    owner = (_db().fetch_one("SELECT owner_id FROM tenants WHERE id = %s", (tenant_id,))
             or {}).get("owner_id")
    return user.get("id") == owner or (user.get("role") or "") in ("owner", "admin")


async def on_demand_card(origin, user: dict, *, initiative_id: str = "") -> Optional[dict]:
    """/prs · «نضّف الـPRs» · "/project change <project> نضّف": the card payload for
    this chat — the person's own stale PRs (the workspace owner / admins: all;
    only the project's when initiative_id). None = nothing to clean up."""
    items = await asyncio.to_thread(scan, origin.tenant_id, initiative_id=initiative_id)
    if not await asyncio.to_thread(_is_owner, origin.tenant_id, user):
        items = [i for i in items if i.get("recipient") == user.get("id")]
    log.info("pr_triage_on_demand", tenant_id=origin.tenant_id, user_id=user.get("id"),
             prs=len(items), initiative_id=initiative_id)
    if not items:
        return None
    scope = f"project:{initiative_id}" if initiative_id else ""
    p = make_card(origin, items, scope=scope, trigger="on_demand")
    _record_card(origin.tenant_id, user["id"], p["action_id"], "on_demand", scope,
                 [i["url"] for i in items], origin.channel)
    return p


def nothing_text(lang: str) -> str:
    return _t("🧹 No stale Squad PRs — nothing to clean up.",
              "🧹 ما في PRs قديمة من Squad — ما في شي ننضّفه.", lang)


async def on_demand(origin, user: dict, *, initiative_id: str = "") -> str:
    """The card shown in origin's chat ('' = posted as a Slack card)."""
    from chat import ui  # noqa: PLC0415
    p = await on_demand_card(origin, user, initiative_id=initiative_id)
    return await ui.present(origin, p) if p else nothing_text(origin.lang)


# ── clicks / typed choices ──────────────────────────────────────────────

def _done_map(tenant_id: str, items: list) -> dict:
    h = handled(tenant_id)
    return {i["url"]: h[i["url"]]["state"] for i in items
            if i["url"] in h and h[i["url"]].get("state") in FINAL + ("snoozed",)}


async def _refresh(tenant_id: str, a: dict, data: dict, lang: str, *, confirm_all: bool = False,
                   user_id: str = "", channel: str = "") -> None:
    """Re-write the card on the same message: handled PRs get their ✓ line and
    lose their buttons; when nothing is left the card closes."""
    from chat import actions, repo  # noqa: PLC0415
    items = data.get("items") or []
    done = _done_map(tenant_id, items)
    text = card_text(items, lang, done=done, scope_name=data.get("scope_name") or "",
                     confirm_all=confirm_all)
    opts = [asdict(b) for b in card_buttons(items, lang, done=done, confirm_all=confirm_all)]
    try:
        if not repo.refresh_card(a["id"], body=text, options=opts):
            return
        fresh = repo.get_action(a["id"]) or a
        if opts:
            await actions.update_copies(tenant_id, [fresh], status="")
            return
        await actions.update_copies(tenant_id, [fresh], outcome=lambda _x: _t(
            "✅ Done", "✅ خلصنا", lang))
        repo.claim(a["id"], user_id=user_id, option="done", channel=channel or "web")
    except Exception as e:  # noqa: BLE001 — the choice is applied; only the card lags
        log.warning("pr_triage_card_refresh_failed", action_id=a.get("id"), error=str(e)[:200])


async def _apply(here, user: dict, items: list, op: str, idx: list, action_id: str) -> list:
    """Run op (close | keep | new) on the given items → one result line each."""
    from initiatives import step_bounds  # noqa: PLC0415
    lang = here.lang
    out = []
    for i in idx:
        it = items[i]
        ref = f"{short_repo(it['repo'])}#{it['number']}"
        if op == "keep":
            ok = _mark(here.tenant_id, it, "snoozed", user["id"], action_id)
            out.append(_t(f"📌 {ref} kept — I won't ask for 30 days.",
                          f"📌 {ref} خلّيناه — ما رح إسألك عنه 30 يوم.", lang) if ok else
                       _t(f"{ref}: already handled.", f"{ref}: انعمل قبل.", lang))
            continue
        if not _mark(here.tenant_id, it, "closing" if op == "close" else "converted", user["id"],
                     action_id):
            out.append(_t(f"{ref}: already handled.", f"{ref}: انعمل قبل.", lang))
            continue
        if op == "new":
            from chat import ui  # noqa: PLC0415
            ui.run_task(here, convert_text(it, lang))
            _audit(here.tenant_id, user, it, "pr_triage.converted")
            out.append(_t(f"🔁 {ref}: a new request is starting from it (the old PR stays open).",
                          f"🔁 {ref}: عم يبلّش طلب جديد منه (الـPR القديم بيضل مفتوح).", lang))
            continue
        ok = await asyncio.to_thread(step_bounds._close_pr, here.tenant_id, it,
                                     close_comment(it, user.get("name") or ""))
        if ok:
            _set_state(here.tenant_id, it["url"], "closing", "closed")
            _audit(here.tenant_id, user, it, "pr_triage.closed")
            out.append(_t(f"🗑️ {ref} closed (comment added, branch kept).",
                          f"🗑️ {ref} تسكّر (مع تعليق، والفرع باقي).", lang))
        else:
            _db().execute("DELETE FROM pr_triage_items WHERE tenant_id = %s AND pr_url = %s AND "
                          "state = 'closing'", (here.tenant_id, it["url"]))
            out.append(_t(f"⚠️ {ref}: couldn't close it (already closed, or GitHub refused) — "
                          "nothing changed.",
                          f"⚠️ {ref}: ما قدرت سكّره (يمكن مسكّر أصلاً أو GitHub رفض) — ما تغيّر "
                          "شي.", lang))
    log.info("pr_triage_applied", tenant_id=here.tenant_id, op=op, n=len(idx),
             user_id=user.get("id"), action_id=action_id)
    return out


def _audit(tenant_id: str, user: dict, it: dict, action: str) -> None:
    try:
        from security import audit  # noqa: PLC0415
        audit.record(action, tenant_id=tenant_id, target=it["url"],
                     details={"repo": it.get("repo"), "number": it.get("number"),
                              "by": user.get("id"),
                              "whys": [w.get("code") for w in it.get("whys") or []]})
    except Exception as e:  # noqa: BLE001
        log.warning("pr_triage_audit_failed", error=str(e)[:160])


async def click(here, user: dict, a: dict, key: str, data: dict) -> str:
    """One button on a triage card (a chat/ui REUSABLE kind: the card stays open
    until every PR on it is handled). Only the card's own person (ui.click)."""
    lang = here.lang
    items = data.get("items") or []
    op, idx = targets(items, key, _done_map(here.tenant_id, items))
    if op == "confirm":
        await _refresh(here.tenant_id, a, data, lang, confirm_all=True)
        return _t("⚠️ Sure? Confirm on the card.", "⚠️ أكيد؟ أكّد عالبطاقة.", lang)
    if op == "back":
        await _refresh(here.tenant_id, a, data, lang)
        return _t("↩️ OK — nothing was closed.", "↩️ تمام — ما تسكّر شي.", lang)
    if not op or not idx:
        return _t("That one is already handled.", "هيدا انعمل قبل.", lang)
    lines = await _apply(here, user, items, op, idx, a.get("id") or "")
    await _refresh(here.tenant_id, a, data, lang, user_id=user["id"], channel=here.channel)
    if op == "close":
        _refresh_done_cards(here.tenant_id)
    return "\n".join(lines)


def open_card(tenant_id: str, user_id: str) -> Optional[dict]:
    from chat import repo  # noqa: PLC0415
    return next((a for a in repo.open_for_user(tenant_id, user_id) if a.get("kind") == KIND),
                None)


async def maybe_typed(origin, user: dict, text: str) -> Optional[str]:
    """«سكّر 3» / «خلّيه 2» / «حوّل 1» on the person's open triage card. None = not
    for us (no such words, or no open card)."""
    parsed = parse_typed(text)
    if not parsed:
        return None
    a = await asyncio.to_thread(open_card, origin.tenant_id, user["id"])
    if not a:
        return None
    op, nums = parsed
    data = (a.get("subject_json") or {}).get("ui") or {}
    items = data.get("items") or []
    done = _done_map(origin.tenant_id, items)
    idx = [n - 1 for n in nums if 1 <= n <= len(items) and items[n - 1]["url"] not in done]
    if not idx:
        return _t("Those are already handled (or not on the card).",
                  "هدول انعملوا قبل (أو مش عالبطاقة).", origin.lang)
    lines = await _apply(origin, user, items, op, idx, a["id"])
    await _refresh(origin.tenant_id, a, data, origin.lang, user_id=user["id"],
                   channel=origin.channel)
    if op == "close":
        _refresh_done_cards(origin.tenant_id)
    return "\n".join(lines)


def _refresh_done_cards(tenant_id: str) -> None:
    """A closed stray PR may be what a waiting goal-done card cites → refresh it."""
    try:
        from chat import actions  # noqa: PLC0415
        from initiatives import done_refresh  # noqa: PLC0415
        actions._bg(done_refresh.refresh_open(tenant_id), "pr_triage_done_refresh")
    except Exception as e:  # noqa: BLE001
        log.warning("pr_triage_done_refresh_failed", error=str(e)[:160])
