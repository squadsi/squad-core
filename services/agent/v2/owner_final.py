"""v2/owner_final.py — the owner's short final message is complete, in the owner's language, and never hands out a
build chore (sq-final-msg-fix, owner 2026-11-22 11:21 UTC).

Live case spec_6683ad14 (Example, two repos: Student Portal + Backend v1). Slack got:
    «Done — needs your review / • PR Studyportal#260 / What you need to do: build and test it before merging — details»
Three faults, three switches (env > feature_flags row (per tenant) > default ON; "off" = previous behaviour):

the final listed only the PRs (success-gate rows + session milestones with a PR URL).
  Backend v1's work had no PR (it landed on its base branch, see v2/base_branch_guard.py), so the repo vanished from
  the message. Now every project of the request whose step(s) committed work but has no PR gets its own line, saying
  plainly where the work is («ما انفتح إلو PR — التعديلات انحطّت مباشرة على main (519aa4d, afbfe46)»), and the
  message is a «needs review» one.

the request's language was taken from its FIRST message; Alex pasted an endpoint + an
  English line, so the whole request (and its final) was English. The owner's language is their own prose over their
  recent requests (URLs, code, logs, stack traces and system follow-up text removed): Arabic letters ≥ 50 % → Arabic
  (and the stored / default dialect — Levantine for Alex). Only en → ar is ever switched; an Arabic request stays.

«build and test it before merging» was the action line for an unverified PR even
  though build-proof-always (31567e07) says Squad builds every PR itself: the build proof runs at finalize only,
  and this request finalized at 10:06, before 31567e07 went live (10:20); its held result was released at 10:53 with
  the old 'toggle_off' record. Now a build reason is never a task for the owner: a green Squad build / journey build →
  nothing; no build yet → Squad starts its own build proof (build_proof.reverify, quiet) and says so in one line;
  a build Squad cannot run (out of memory, setup failure …) → one honest line, no task.
PURE helpers + small I/O wrappers; never raises into a sender.
"""
from __future__ import annotations

import os
import re
import time
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.owner_final")
_OFF = ("0", "off", "false", "no")
BUILD_KINDS = ("unverified", "build_oom", "redgreen_not_built")
_GREEN = ("green", "green_build")
_IMPOSSIBLE = ("oom", "build_oom", "setup_failure", "timeout", "not_settable", "skipped", "tests_unavailable")


def on(flag: str, tenant_id: str = "") -> bool:
    try:
        from flags.service import env_or_flag  # noqa: PLC0415
        v = env_or_flag(flag, "on", tenant_id=tenant_id or None)
    except Exception as e:  # noqa: BLE001 — flag store down → env / default on
        _log.debug("owner_final.flag_read_failed", flag=flag, error=type(e).__name__)
        v = os.getenv(flag, "on") or "on"
    return str(v or "on").strip().lower() not in _OFF


# ── 1. the owner's language ──────────────────────────────────────────────────
_URL = re.compile(r"<[^>]*>|https?://\S+")
_CODE = re.compile(r"```.*?```|`[^`\n]*`", re.S)
_AR = re.compile(r"[\u0600-\u06FF]")
_LAT = re.compile(r"[A-Za-z]")
_CODEY = re.compile(r"[{};=<>\[\]()\\]|^\s*(?:at |fail:|#\d|public |private |if \(|return |var |const |let |import |"
                    r"from |def |class )")


def prose(text: str) -> str:
    """PURE. What the person wrote in their own words: no URLs, code, log / code lines, or system follow-up text."""
    t = str(text or "")
    if t.lstrip().startswith("[Follow-up"):
        return ""
    t = _CODE.sub(" ", _URL.sub(" ", t))
    keep = [s for s in (ln.strip() for ln in t.splitlines()) if s and not (_CODEY.search(s) and not _AR.search(s))]
    return " ".join(keep)


def arabic_share(texts: list) -> tuple:
    """PURE. (arabic letters, latin letters) over the prose of the texts."""
    ar = lat = 0
    for t in texts or []:
        p = prose(t)
        ar += len(_AR.findall(p))
        lat += len(_LAT.findall(p))
    return ar, lat


def preferred(texts: list, current: str, *, min_letters: int = 60, share: float = 0.5) -> str:
    """PURE. 'ar' when the person writes mostly Arabic prose and the request's language is English; else current."""
    cur = str(current or "en").lower() or "en"
    if cur != "en":
        return cur
    ar, lat = arabic_share(texts)
    if ar + lat >= min_letters and ar / float(ar + lat) >= share:
        return "ar"
    return cur


_lang_cache: dict = {}


def _owner_texts(phone: str, tenant_id: str) -> list:
    import db  # noqa: PLC0415
    rows = db.fetch_all("SELECT messages FROM v2_sessions WHERE phone=%s AND tenant_id=%s "
                        "ORDER BY created_at DESC LIMIT 20", (phone, tenant_id)) or []
    out: list = []
    for r in rows:
        msgs = [m.get("text") for m in (r.get("messages") or []) if isinstance(m, dict) and m.get("role") == "user"]
        out += [str(t or "") for t in msgs[:3]]
    return out


def owner_lang(session: Optional[dict], current: str) -> str:
    """The language to talk to this requester in (cached 10 min per person). Never raises → current."""
    cur = str(current or "en").lower() or "en"
    try:
        s = session or {}
        phone, tid = str(s.get("phone") or ""), str(s.get("tenant_id") or "")
        if cur != "en" or not phone or not tid:
            return cur
        k = (phone, tid)
        hit = _lang_cache.get(k)
        if hit and time.monotonic() - hit[0] < 600:
            pref = hit[1]
        else:
            pref = preferred(_owner_texts(phone, tid), "en")
            _lang_cache[k] = (time.monotonic(), pref)
        if pref != cur:
            _log.info("owner_final.owner_lang", tenant_id=tid, lang=pref, request_lang=cur)
        return pref
    except Exception as e:  # noqa: BLE001
        _log.debug("owner_final.owner_lang_failed", error=type(e).__name__)
        return cur


# ── 2. every repo of the request ─────────────────────────────────────────────
_T = {
    "en": {"no_pr_base": "• {name}: no PR — the changes went straight onto \u0060{branch}\u0060 ({shas})",
           "no_pr": "• {name}: no PR yet — the work is on branch \u0060{branch}\u0060",
           "build_running": "🔨 Squad is building it now — if it builds, the PR leaves draft by itself",
           "build_impossible": "⚠️ Squad could not build it ({why}) — nothing for you to do, details on the PR",
           "why": {"oom": "the build server ran out of memory", "build_oom": "the build server ran out of memory",
                   "setup_failure": "the build environment could not be set up", "timeout": "the build timed out",
                   "toggle_off": "the build check is off for this project", "": "no build ran"}},
    "levantine": {"no_pr_base": "• {name}: ما انفتح إلو PR — التعديلات انحطّت مباشرة على \u0060{branch}\u0060 ({shas})",
                  "no_pr": "• {name}: لسّا ما انفتح إلو PR — الشغل على فرع \u0060{branch}\u0060",
                  "build_running": "🔨 عم جرّب أبنيه هلّق — إذا انبنى منيح بيطلع الـPR من المسودة لحالو",
                  "build_impossible": "⚠️ ما قدرت أبنيه عندي ({why}) — ما في شي مطلوب منك، التفاصيل بالـPR",
                  "why": {"oom": "ذاكرة سيرفر البناء ما كفّت", "build_oom": "ذاكرة سيرفر البناء ما كفّت",
                          "setup_failure": "ما قدرت جهّز بيئة البناء", "timeout": "البناء طوّل كتير",
                          "toggle_off": "فحص البناء مطفي لهالمشروع", "": "ما صار بناء"}},
    "msa": {"no_pr_base": "• {name}: لم يُفتح له طلب دمج — التعديلات وُضعت مباشرة على \u0060{branch}\u0060 ({shas})",
            "no_pr": "• {name}: لم يُفتح له طلب دمج بعد — العمل على الفرع \u0060{branch}\u0060",
            "build_running": "🔨 أبني التغيير الآن — إذا نجح البناء يخرج طلب الدمج من المسودة تلقائيًا",
            "build_impossible": "⚠️ لم أستطع بناءه ({why}) — لا شيء مطلوب منك، التفاصيل في طلب الدمج",
            "why": {"oom": "نفدت ذاكرة خادم البناء", "build_oom": "نفدت ذاكرة خادم البناء",
                    "setup_failure": "تعذّر تجهيز بيئة البناء", "timeout": "تجاوز البناء الوقت المسموح",
                    "toggle_off": "فحص البناء معطّل لهذا المشروع", "": "لم يجرِ أي بناء"}},
}


def table(lang: str, dialect: str = "") -> dict:
    if str(lang or "").lower().startswith("ar"):
        return _T["msa"] if dialect == "msa" else _T["levantine"]
    return _T["en"]


def no_pr_lines(items: list, lang: str = "en", dialect: str = "") -> list:
    """PURE. One line per project that committed work but has no PR."""
    t = table(lang, dialect)
    out = []
    for it in items or []:
        name = str(it.get("name") or it.get("project_id") or "?")
        branch = str(it.get("branch") or "")
        shas = ", ".join(str(s)[:7] for s in (it.get("shas") or []) if s)
        key = "no_pr_base" if it.get("on_base") else "no_pr"
        out.append(t[key].format(name=name, branch=branch or "?", shas=shas or "?"))
    return out


def repos_without_pr(session_id: str, prs: list, *, rows: Optional[list] = None,
                     projects: Optional[dict] = None) -> list:
    """Projects of the request with committed work (milestone complete + commit) but no PR. Never raises."""
    try:
        if rows is None:
            import db  # noqa: PLC0415
            rows = db.fetch_all("SELECT project_id, status, pr_url, pr_branch, commit_sha, spec_seq FROM milestones "
                                "WHERE session_id=%s ORDER BY spec_seq", (session_id,)) or []
        if projects is None:
            from identity.resolver import load_json  # noqa: PLC0415
            projects = load_json("projects") or {}
        with_pr = {str(r.get("project_id") or "") for r in rows if str(r.get("pr_url") or "").strip()}
        from v2 import base_branch_guard as _bbg  # noqa: PLC0415
        acc: dict = {}
        for r in rows:
            pid = str(r.get("project_id") or "")
            if not pid or pid in with_pr or str(r.get("status") or "") != "complete" \
                    or not str(r.get("commit_sha") or "").strip():
                continue
            p = projects.get(pid) or {}
            it = acc.setdefault(pid, {"project_id": pid, "name": p.get("name") or pid, "branch": "", "shas": []})
            it["branch"] = str(r.get("pr_branch") or it["branch"])
            it["shas"].append(str(r.get("commit_sha")))
            it["on_base"] = _bbg.is_base(it["branch"], default_branch=_bbg.project_default(p))
        return list(acc.values())
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_final.repos_without_pr_failed", error=type(e).__name__)
        return []


# ── 3. the build: Squad's job, never the owner's ────────────────────────────
def build_status(an: dict, pr_urls: list) -> tuple:
    """PURE. ('green' | 'impossible' | 'missing', verdict) over the PRs: green when every PR has a green Squad build
    (finalize / build proof) or a journey that built it; impossible when Squad's build could not run."""
    from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
    gate = (an or {}).get("success_gate") or {}
    rows = {str(p.get("url") or ""): p for p in gate.get("prs") or [] if isinstance(p, dict)}
    worst, why = "green", ""
    for u in pr_urls or []:
        row = rows.get(str(u)) or {}
        pid = str(row.get("project_id") or "")
        v = str(((an or {}).get(f"sg_build:{pid}") or {}).get("verdict") or "").lower() if pid else ""
        sb = str(row.get("sandbox") or "").lower()
        if v in _GREEN or sb in _GREEN or _prg.journey_build_proof(an or {}, str(u)):
            continue
        if v in _IMPOSSIBLE or sb in _IMPOSSIBLE:
            if worst == "green":
                worst, why = "impossible", v if v in _IMPOSSIBLE else sb
            continue
        worst, why = "missing", v or sb
    return worst, why


def build_line(status: str, why: str, lang: str = "en", dialect: str = "") -> str:
    """PURE. The one honest build line (never a task): running / impossible; '' otherwise."""
    t = table(lang, dialect)
    if status == "running":
        return t["build_running"]
    if status == "impossible":
        return t["build_impossible"].format(why=t["why"].get(why) or t["why"]["setup_failure"])
    return ""


_kicked: set = set()
_tasks: set = set()


def kick_build_proof(spec_id: str, tenant_id: str = "") -> bool:
    """Start Squad's own quiet build proof for the request's PRs (once per spec per process). True = started."""
    try:
        from v2 import build_proof as bp  # noqa: PLC0415
        if not spec_id or not bp.always(tenant_id):
            return False
        if spec_id in _kicked:
            return True
        import asyncio  # noqa: PLC0415
        task = asyncio.get_running_loop().create_task(bp.reverify(spec_id, notify=False))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
        _kicked.add(spec_id)
        _log.info("owner_final.build_proof_started", spec_id=spec_id[:16])
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_final.build_proof_kick_failed", error=type(e).__name__)
        return False


__all__ = ["BUILD_KINDS", "arabic_share", "build_line", "build_status",
           "kick_build_proof", "no_pr_lines", "on", "owner_lang", "preferred", "prose", "repos_without_pr", "table"]
