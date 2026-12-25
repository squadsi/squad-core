"""initiatives/env_run.py — B2: steps that must RUN against a real environment are handed to
the owner, never marked done by Squad (2026-11-02, owner, "1 + B" on acmev1 #77).

What went wrong: es114 «Rehearse the migration on a production-data copy with a rollback
script and page-open check» asks to RUN the migration on staging restored from production —
Squad has no such environment and no credentials. It opened PR #77 with scripts + a runbook
whose results table honestly says "not run", and the step still counted as finished.

The rule:
  * classify (PURE, planning + exec): a step whose title — or its brief's first sentences —
    asks to run / rehearse / execute / restore / verify ON staging, production (data or a
    copy of it), a live / UAT / pre-prod environment, or manual QA is kind 'human_run'
    (step_bounds.bounds_for records it at split time; the planner prompt is told to name
    such steps as owner runs);
  * exec: the brief gets HUMAN RUN rules — deliver ONLY the artifacts inside the step's
    bounds (scripts, rollback script, runbook with an empty results table), never claim it
    ran;
  * finish (the tick, after the bounds check): such a step whose PR set passed the NEW
    bounds check (event bounds_checked rules >= 2 — older PR sets are left alone) does not
    count as done: status 'blocked' + event 'needs_owner_run' (= the state needs_owner_run;
    NO migration: epic_specs_status_check is untouched so a rollback stays clean) and ONE
    card to the decision-maker in the shared layout: what to run, the runbook link,
    «✅ شغّلناها والنتايج تمام» (results pasted / attached → recorded, step continues to its
    merge = done) · «⏭️ تخطّاها» · «✏️ تعديل». Steps that depend on it wait (it is not DONE);
    the others proceed. A step that was not classified at planning is caught at exec time
    when its brief asks for such a run and its PR only adds tooling (docs/scripts/sql);
  * merge gate: such a step is never 'merged'-done before the owner's ✅ (merge_allowed).
Never raises from the hooks.
"""
from __future__ import annotations

import re
from typing import Optional

from observability.logging import get_logger

log = get_logger(__name__)

KIND = "human_run"
STATE = "needs_owner_run"
SNAP_KEY = "owner_run"
EV_ASKED = "needs_owner_run"
EV_DONE = "owner_run_confirmed"
RULES = 2          # step_bounds.on_finished stamps bounds_checked with rules=2 (this release)

_VERB = (r"(run|running|rehears\w*|execut\w*|perform\w*|appl(?:y|ied|ying)|restor\w*|"
         r"dry[- ]?run\w*|confirm\w*|verif\w*|validat\w*|smoke[- ]?test\w*)")
# STRONG: an environment SquadCode never has (title or brief). WEAK: plain "production
# database / data" — only in the TITLE ("applied to production data without loss" in a
# migration brief is a property, not a run).
_STRONG = (r"(staging|production[- ]data[- ]cop(?:y|ies)|prod(?:uction)?[- ]copy|cop(?:y|ies) "
           r"of (?:the )?prod(?:uction)?(?: data| database| db)?|uat|pre-?prod\w*|live "
           r"(?:environment|server|site)|real environment)")
_WEAK = (r"(" + _STRONG[1:-1] + r"|production (?:database|db|data|environment|server)|"
         r"prod (?:db|database|environment|server))")


def _rxs(env: str) -> tuple:
    return (re.compile(r"\b" + _VERB + r"\b[^.!?\n]{0,90}?\b" + env + r"\b", re.I),
            re.compile(r"\b(on|against|in) (a |the )?" + env + r"\b[^.!?\n]{0,60}?\b" + _VERB
                       + r"\b", re.I))


_RUN_ENV_RX, _ENV_FIRST_RX = _rxs(_STRONG)
_TITLE_RXS = _rxs(_WEAK)
_MANUAL_RX = re.compile(r"\bmanual(?:ly)? (?:qa|test\w*|verif\w*|check\w*|run\w*)\b|"
                        r"\bby hand\b|اختبار يدوي|يدوياً|يدويا", re.I)
_AR_RX = re.compile(r"(شغّل|شغل|نفّذ|نفذ|جرّب|جرب|تأكد|أكّد)[^.؟!\n]{0,60}(ستيجنغ|staging|بيئة "
                    r"الاختبار|بيانات الإنتاج|نسخة من الإنتاج|بيئة الإنتاج)")
_TOOLING_RX = re.compile(r"(^|/)(docs?|scripts?|tools?|runbooks?|ops|deploy|infra|\.github)/|"
                         r"\.(md|txt|sql|sh|ps1|bat|csv)$|(^|/)README", re.I)
_RUNBOOK_RX = re.compile(r"runbook|rehears|playbook|checklist|\.md$", re.I)
_RAN_RX = re.compile(r"^\s*(ran\b|✅|شغّلناها|شغلناها|شغّلتها|شغلتها|run ok|done\b|nomerge\b)", re.I)


def enabled(tenant_id: str = "") -> bool:
    raw = ""
    try:
        raw = ""
    except Exception as e:  # noqa: BLE001 — flag store down → env
        log.debug("env_run_flag_read_failed", error=str(e)[:120])
    raw = (raw or "on" or "on").strip().lower()
    return raw not in ("off", "false", "0", "no")


# ── PURE: classify ───────────────────────────────────────────────────────

def _hit(text: str, *, title: bool = False) -> str:
    """The matched phrase ('' = none)."""
    for rx in (*(_TITLE_RXS if title else (_RUN_ENV_RX, _ENV_FIRST_RX)), _MANUAL_RX, _AR_RX):
        m = rx.search(text or "")
        if m:
            return m.group(0)
    return ""


def _lead(brief: str, n: int = 2) -> str:
    parts = re.split(r"(?<=[.!?؟])\s|\n", (brief or "").strip())
    return " ".join(p for p in parts[:n] if p)


def is_human_run(es: dict) -> bool:
    """PURE. The step (title, or its brief's first two sentences) asks for a run against a
    real environment Squad cannot reach (staging / production data / live / manual QA)."""
    return bool(_hit(str(es.get("title") or ""), title=True)
                or _hit(_lead(str(es.get("brief") or ""))))


def brief_asks_run(es: dict) -> bool:
    """PURE. Anywhere in the brief (exec-time catch for steps planned before B2)."""
    return bool(_hit(str(es.get("brief") or "")))


def tooling_only(changes: list) -> bool:
    """PURE. The PR only adds / changes tooling (docs, scripts, sql, runbooks)."""
    files = [str(c.get("filename") or "") for c in changes or []]
    return bool(files) and all(_TOOLING_RX.search(f) for f in files)


def env_label(es: dict, lang: str = "en") -> str:
    t = f"{es.get('title') or ''} {es.get('brief') or ''}".lower()
    ar = (lang or "en").startswith("ar")
    if "staging" in t and re.search(r"prod(uction)?[- ]?(data|copy)|copy of (the )?prod", t):
        return "staging مع نسخة من بيانات الإنتاج" if ar else "staging with a production-data copy"
    if "staging" in t:
        return "staging"
    if re.search(r"prod(uction)?[- ]?(data|copy)|copy of (the )?prod", t):
        return "نسخة من بيانات الإنتاج" if ar else "a production-data copy"
    if re.search(r"\bmanual", t):
        return "فحص يدوي" if ar else "manual QA"
    return "بيئة حقيقية" if ar else "a real environment"


def artifacts(changes: list) -> dict:
    """PURE. {runbook, files} — what the owner runs (the runbook first)."""
    files = [str(c.get("filename") or "") for c in changes or []
             if str(c.get("status") or "") != "removed" and _TOOLING_RX.search(
                 str(c.get("filename") or ""))]
    books = [f for f in files if _RUNBOOK_RX.search(f) and f.lower().endswith(".md")
             and "readme" not in f.lower()]
    runbook = books[0] if books else next((f for f in files if f.lower().endswith(".md")), "")
    rest = [f for f in files if f != runbook]
    rest.sort(key=lambda f: (not re.search(r"revert|rollback|restore", f, re.I), f))
    return {"runbook": runbook, "files": rest[:6]}


def brief_block(es: dict) -> str:
    """The HUMAN RUN block of a human_run step's brief (exec)."""
    if not is_human_run(es) and not brief_asks_run(es):
        return ""
    return ("HUMAN RUN (this step needs a run against " + env_label(es) + " — Squad has no "
            "access to it):\n- Deliver ONLY the artifacts, inside this step's bounds: the "
            "scripts, a rollback script, and a runbook (exact commands, expected results, and "
            "an EMPTY results table for the team to fill).\n- Never claim it was run, never "
            "invent results, never change application code, models or migrations for it.\n"
            "- Do not build another step's deliverable (a check / tool another step is for) — "
            "reference that step in the runbook instead.\n- The step ends as 'needs owner run': "
            "the decision-maker runs it and confirms with the results.")


PLAN_RULE = ("RUNS ON REAL ENVIRONMENTS: Squad cannot run anything on staging, production "
             "(or a production-data copy), live / UAT servers, or do manual QA. A spec that needs "
             "such a run delivers ONLY the artifacts (scripts, rollback script, runbook with an "
             "empty results table) and its brief says the team runs it. ")


# ── state ─────────────────────────────────────────────────────────────────

def _events(es: dict, kind: str) -> list:
    from initiatives import step_bounds  # noqa: PLC0415
    return [ev for ev in step_bounds._events([es.get("epic_id")], kind)
            if int(ev.get("epic_spec") or 0) == int(es.get("id") or 0)]


def _prs(es: dict) -> list:
    return sorted(es.get("pr_urls") or [])


def rules_checked(es: dict) -> bool:
    """The step's CURRENT PR set passed a bounds check of this release (rules >= 2)."""
    from initiatives import step_bounds  # noqa: PLC0415
    return any(sorted(ev.get("prs") or []) == _prs(es) and int(ev.get("rules") or 0) >= RULES
               for ev in _events(es, step_bounds.EV_CHECKED))


def confirmed(es: dict) -> bool:
    return bool(_events(es, EV_DONE))


def asked(es: dict) -> bool:
    return any(sorted(ev.get("prs") or []) == _prs(es) for ev in _events(es, EV_ASKED))


def state(es: dict) -> str:
    """'needs_owner_run' while the owner's run is pending; '' otherwise. Never raises."""
    try:
        if es.get("status") == "blocked" and asked(es) and not confirmed(es):
            return STATE
    except Exception as e:  # noqa: BLE001
        log.debug("env_run_state_failed", error=str(e)[:160])
    return ""


def merge_allowed(es: dict) -> bool:
    """merge_sync gate: a human_run step is not merged-done before the owner's ✅."""
    try:
        if not enabled() or not es.get("epic_id"):
            return True
        if not (asked(es) or (is_human_run(es) and rules_checked(es))):
            return True
        return confirmed(es)
    except Exception as e:  # noqa: BLE001 — fail open: a merge is never stuck on a read
        log.warning("env_run_merge_gate_failed", epic_spec=es.get("id"), error=str(e)[:200])
        return True


# ── the card ──────────────────────────────────────────────────────────────

def _pr_label(u: str) -> str:
    m = re.search(r"github\.com/[^/]+/([^/]+)/pull/(\d+)", u or "")
    return f"{m.group(1)}#{m.group(2)}" if m else (u or "")


def card(es: dict, art: dict, *, project: str = "", goal: Optional[int] = None) -> tuple:
    """(en, ar) — ONE card in the shared layout (chat/card_layout.py). PURE."""
    from chat import card_layout as cl  # noqa: PLC0415
    prs = list(es.get("pr_urls") or [])
    pr = prs[0] if prs else ""
    book = art.get("runbook") or ""
    link = (f"{pr}/files" if pr else "")
    out = []
    for lang in ("en", "ar"):
        env = env_label(es, lang)
        what = [cl._t(f"I prepared what this step needs, but it has to run on {env} — I have no "
                      "access there, so the step is NOT done yet.",
                      f"جهّزت اللي بتحتاجه هالخطوة، بس لازم تنشغّل على {env} — ما عندي وصول "
                      "لهناك، فالخطوة لسا مش خالصة.", lang),
                cl._t("Steps that need its results wait; the others continue.",
                      "الخطوات اللي بدها نتايجها ناطرة، والباقي مكمّل.", lang)]
        items = []
        if book:
            items.append(cl._t(f"• Runbook: {book} — {link}", f"• الـrunbook: {book} — {link}",
                               lang))
        elif pr:
            items.append(cl._t(f"• The PR: {_pr_label(pr)} — {pr}", f"• الـPR: {_pr_label(pr)} — {pr}",
                               lang))
        items += [f"• {f}" for f in (art.get("files") or [])[:4]]
        items.append(cl._t("• Then press ✅ and paste or attach the results.",
                           "• بعدها اكبس ✅ والصق النتايج أو ارفقها.", lang))
        out.append(cl.compose(cl.Layout(
            emoji="🧪", lang=lang, project=project, goal=goal, step=str(es.get("title") or ""),
            title=cl._t("Needs your run — I can't reach that environment",
                        "بدها تشغيل منكم — ما بوصل لهالبيئة", lang),
            what=what, sections=[(cl._t("What to run:", "شو لازم تشغّلوا:", lang), items)],
            rec=cl._t(f"Run it on {env} with the runbook, then ✅ with the results.",
                      f"شغّلوها على {env} بالـrunbook، وبعدين ✅ مع النتايج.", lang))))
    return out[0], out[1]


# ── hooks ─────────────────────────────────────────────────────────────────

async def on_finished(tenant_id: str, ini: dict, es: dict, steps: list, *, fetch=None,
                      ask: bool = True) -> dict:
    """A step reached 'pr_open' and passed its bounds: a human_run step → needs_owner_run
    (blocked) + ONE card. Once per PR set. Never raises."""
    out: dict = {"held": False}
    if not enabled(tenant_id) or es.get("status") != "pr_open" or not es.get("pr_urls"):
        return out
    try:
        import asyncio  # noqa: PLC0415
        if confirmed(es) or asked(es) or not await asyncio.to_thread(rules_checked, es):
            return out
        from initiatives import constraints, plan_store  # noqa: PLC0415
        fetch = fetch or (lambda u: constraints.pr_changes(tenant_id, u))
        changes: list = []
        for u in es.get("pr_urls") or []:
            ch = await asyncio.to_thread(fetch, u)
            if ch is None:
                return out          # GitHub unavailable: the next tick checks again
            changes += ch
        human = is_human_run(es) or (brief_asks_run(es) and tooling_only(changes))
        if not human:
            return out
        n = plan_store._db().execute("UPDATE epic_specs SET status = 'blocked', updated_at = now() "
                                     "WHERE id = %s AND status = 'pr_open'", (int(es["id"]),))
        if not n:
            return out
        art = artifacts(changes)
        plan_store.event(es["epic_id"], EV_ASKED, {
            "epic_spec": int(es["id"]), "prs": _prs(es), "runbook": art["runbook"],
            "files": art["files"], "actor": "system", "state": STATE})
        out.update(held=True, state=STATE)
        if ask:
            from initiatives import approvals  # noqa: PLC0415
            from initiatives.step_bounds_recheck import card_ctx  # noqa: PLC0415
            proj, goal = card_ctx(tenant_id, es, ini)
            en, ar = card({**es, "status": "blocked"}, art, project=proj, goal=goal)
            out["question"] = await approvals.ask_open_question(
                tenant_id=tenant_id, initiative=ini, question=en, question_ar=ar,
                asked_by="squad", subject_kind="epic_spec", subject_key=str(es["id"]),
                snapshot_extra={SNAP_KEY: {"prs": _prs(es), "runbook": art["runbook"],
                                           "files": art["files"], "env": env_label(es)}})
        log.warning("project_step_needs_owner_run", tenant_id=tenant_id, initiative_id=ini.get("id"),
                    epic_spec=int(es["id"]))
    except Exception as e:  # noqa: BLE001
        log.warning("env_run_on_finished_failed", epic_spec=es.get("id"), error=str(e)[:300])
    return out


def ran_answer(answer: str) -> bool:
    return bool(_RAN_RX.match(answer or ""))


def on_answer(tenant_id: str, initiative_id: str, question: dict, answer: str,
              user_id: str) -> Optional[dict]:
    """execution.on_answer for a needs_owner_run card. ✅ (results) → recorded, the step goes
    back to 'pr_open' and its merge completes it; ⏭️ / ✏️ → None (the default path: skip /
    redo with the change). Never raises."""
    try:
        from initiatives import plan_store, store  # noqa: PLC0415
        snap = store._load(question.get("raci_snapshot")) or {}
        if not isinstance(snap, dict) or not snap.get(SNAP_KEY) or not ran_answer(answer):
            return None
        es_id = int(question.get("subject_key") or 0)
        es = plan_store.epic_spec(tenant_id, es_id) or {}
        if not es:
            return None
        from security.secret_redactor import redact_text  # noqa: PLC0415
        nomerge = (answer or "").strip().lower().startswith("nomerge")
        results = ("(not run by the team — the owner marks it done without merging)" if nomerge
                   else redact_text(re.sub(r"^\s*(ran\b|✅)\s*:?\s*", "", answer or "",
                                           flags=re.I))[:4000])
        plan_store.event(es["epic_id"], EV_DONE, {
            "epic_spec": es_id, "by": user_id, "question": question.get("id"),
            "prs": _prs(es), "results": results, "nomerge": nomerge})
        plan_store._db().execute("UPDATE epic_specs SET status = 'pr_open', updated_at = now() "
                                 "WHERE id = %s AND status = 'blocked'", (es_id,))
        plan_store.record_note(
            tenant_id=tenant_id, initiative_id=initiative_id, user_id=user_id,
            title=(f"Ran «{str(es.get('title'))[:120]}» on {env_label(es)} — results: "
                   f"{results[:120] or 'confirmed OK'}")[:300],
            source=f"owner_run:{es_id}", decision_type="decision")
        return {"owner_run_confirmed": es_id}
    except Exception as e:  # noqa: BLE001
        log.warning("env_run_answer_failed", error=str(e)[:300])
        return None
