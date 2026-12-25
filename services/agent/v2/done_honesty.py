"""v2/done_honesty.py — no "done" without evidence (2026-11-04, intent-fix F4).

Root cause report 2026-11-04, cases C2 / C4:
  * C2 (Acme Funnels, decisions #398 #410 #417 #424 #439 #449 #454 #457): the
    end-of-goal real run (initiatives/goal_run.py) said ''not_run'' and Jev said
    ''no'', yet the goal-done card still recommended «جرّبه، وإذا مزبوط اكبس ✅ خلص»
    and gates.confirm_done only blocked a ''failed'' run — all 8 goals were
    "confirmed done" with nothing checked.
  * C4 (S-JJYPMB): the reproduce step ran green→green («unproven») yet the success
    gate moved the spec to ''verified_done''.

What this module decides (all PURE except confirm_outcome's StoreError):
  * unchecked(run, jev)  — why a goal is NOT verified ('' = verified / failed;
    the failed case keeps its own legacy block);
  * card_parts(...)      — the goal-done card says «ما انفحص», shows a short manual
    checklist built from the goal's own acceptance criteria and recommends testing
    it by hand; never ✅;
  * done_actions(...)    — on such a card the ✅ button becomes the explicit
    owner-attested choice «🧪 جرّبته بنفسي وزابط»;
  * confirm_outcome(...) — confirm_done refuses an unchecked goal unless the owner
    picked that choice; the decision outcome records owner_attested;
  * sg_status(...)       — the success gate never says verified / verified_done for
    a bug fix whose reproduce step did not prove red→green.

Replay (offline, no DB): replay_goal_card(decision, goal_run_event, jev_verdict).

Flag done-honesty on (default) | off. Off = the exact legacy behaviour.
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

from observability.logging import get_logger

log = get_logger(__name__)

_OFF = {"0", "false", "no", "off"}

# goal_run verdicts that are NOT evidence (initiatives/goal_run.py NOT_RUN / NOT_VERIFIED)
UNCHECKED_VERDICTS = ("not_run", "not_verified")
JEV_NO = "no"

ATTEST_KEY = "attest"
ATTEST_WORD = "attested"        # /project approve <project> attested
ATTEST_LABEL = "🧪 I tested it myself and it works"
ATTEST_LABEL_AR = "🧪 جرّبته بنفسي وزابط"
MARK_EN = "🔍 Not checked"
MARK_AR = "🔍 ما انفحص"
CHECKLIST_MAX = 5

# the success gate (v2/orchestration/success_gate.py) blocker kind
REPRO_UNPROVEN = "repro_unproven"
REPRO_VERIFIED = "verified"     # v2/reproduce_verify.GATE_VERIFIED


def enabled() -> bool:
    return True


def _ar(lang: Any) -> bool:
    return str(lang or "en").lower().startswith("ar")


def _t(en: str, ar: str, lang: Any) -> str:
    return ar if _ar(lang) else en


def _jev_word(jev: Any) -> str:
    if isinstance(jev, dict):
        jev = jev.get("verdict")
    return str(jev or "").strip().lower()


# ── the goal-done decision ───────────────────────────────────────────────

def unchecked(run: Optional[dict], jev: Any = None) -> str:
    """PURE. Why the goal is NOT verified: 'no_run' (no real run recorded),
    'not_run' / 'not_verified' (the run's verdict), 'jev_no' (Jev said no) —
    or '' (verified, or a FAILED run, which keeps its own legacy block).
    Always '' with the flag off."""
    v = str((run or {}).get("verdict") or "")
    if v == "failed":
        return ""
    if not run or not v:
        return "no_run"
    if v in UNCHECKED_VERDICTS:
        return v
    if _jev_word(jev) == JEV_NO:
        return "jev_no"
    return ""


def is_attest(rest: Any) -> bool:
    """PURE. '/project approve <project> attested' (the 🧪 button sends exactly that)."""
    words = str(rest or "").strip().split()
    return len(words) > 1 and words[1].strip().lower() == ATTEST_WORD


def checklist(m: Optional[dict], run: Optional[dict], lang: Any) -> list:
    """PURE. ≤ CHECKLIST_MAX manual check lines built from the goal's OWN acceptance
    criteria (else the run's criteria), never invented."""
    crits = [str(a).strip() for a in (m or {}).get("acceptance") or [] if str(a).strip()]
    if not crits:
        crits = [str(c.get("criterion") or "").strip() for c in (run or {}).get("criteria") or []
                 if isinstance(c, dict) and str(c.get("criterion") or "").strip()]
    out = []
    for c in crits[:CHECKLIST_MAX]:
        c = re.sub(r"\s+", " ", c)
        out.append("☐ " + (c if len(c) <= 160 else c[:159].rstrip() + "…"))
    if not out:
        out.append("☐ " + _t("Open the product and try what you asked for, step by step.",
                             "افتح المنتج وجرّب اللي طلبته خطوة خطوة.", lang))
    return out


def _why(reason: str, run: Optional[dict], lang: Any) -> str:
    detail = str((run or {}).get("reason") or "").strip()
    detail = (" (" + detail[:140] + ")") if detail and reason == "not_run" else ""
    return {
        "no_run": _t("there is no real run of this goal.", "ما في تشغيل حقيقي لهالهدف.", lang),
        "not_run": _t("Squad could not run it automatically" + detail + ".",
                      "ما قدر Squad يشغّله تلقائياً" + detail + ".", lang),
        "not_verified": _t("the real run could not verify the criteria.",
                           "التجربة الفعلية ما قدرت تتحقق من المعايير.", lang),
        "jev_no": _t("Squad's review judged it is not done.", "مراجعة Squad شافت إنو مش خالص.", lang),
    }.get(reason, "")


def marker_line(reason: str, run: Optional[dict], lang: Any) -> str:
    return (_t(MARK_EN, MARK_AR, lang) + " — " + _why(reason, run, lang)).strip()


def rec_line(lang: Any) -> str:
    return _t("Not checked — don't confirm it on trust. Try it yourself with the list above; "
              f"if it works press «{ATTEST_LABEL}», if not press «✏️ Something missing».",
              "ما انفحص — لا تأكّد إنو خلص عالثقة. جرّبه بنفسك بالقائمة فوق؛ إذا زابط اكبس "
              f"«{ATTEST_LABEL_AR}»، وإذا لا اكبس «✏️ في شي ناقص».", lang)


def card_parts(what: list, sections: list, rec: str, *, m: Optional[dict], run: Optional[dict],
               run_on: bool, jev: Any, lang: Any, blocked: bool = False) -> tuple:
    """(what, sections, rec) of the goal-done card. Unchanged unless the goal is
    unchecked (and not already blocked by a failed run / unclean hygiene, whose
    recommendation is stronger): then «ما انفحص» + a manual checklist + the
    owner-attested recommendation (no ✅)."""
    r = run if run_on else None
    reason = "" if blocked else unchecked(r, jev)
    if not reason:
        return what, sections, rec
    try_hdrs = {"Try it:", "جرّبه:"}
    secs = [s for s in sections if not (isinstance(s, tuple) and s and s[0] in try_hdrs)]
    hdr = _t("Check it yourself (nothing was checked automatically):",
             "جرّبه بنفسك (ما انفحص تلقائياً):", lang)
    return (list(what) + [marker_line(reason, r, lang)],
            [(hdr, checklist(m, r, lang))] + secs, rec_line(lang))


def text_note(run: Optional[dict], jev: Any, lang: Any, iid: str) -> str:
    """The plain-text (no cards) variant: '' or the «ما انفحص» line + how to attest."""
    reason = unchecked(run, jev)
    if not reason:
        return ""
    return ("\n" + marker_line(reason, run, lang) + " " + _t(
        f"Tested it yourself and it works? Reply /project approve {iid} {ATTEST_WORD}.",
        f"جرّبته بنفسك وزابط؟ ردّ /project approve {iid} {ATTEST_WORD}.", lang))


def has_marker(text: Any) -> bool:
    s = str(text or "")
    return MARK_AR in s or MARK_EN in s or ATTEST_LABEL_AR in s or ATTEST_LABEL in s


def done_actions(kind: str, text: Any, actions: list) -> list:
    """The milestone_done buttons: on a «ما انفحص» card the ✅ Done button is replaced
    by the explicit owner-attested choice. Anything else unchanged."""
    if kind != "milestone_done" or not has_marker(text):
        return actions
    from chat.cards import Button  # noqa: PLC0415
    out = [b for b in actions if getattr(b, "key", "") != "approve"]
    return [Button("attest", "🧪 I tested it myself and it works", "primary")] + out


def confirm_outcome(run: Optional[dict], dec: Optional[dict], attested: bool) -> str:
    """The decision outcome for confirm_done. Legacy 'confirmed done by A' when the goal
    is verified (or the flag is off); raises store.StoreError when the goal is
    unchecked and the owner did not explicitly attest; the attested outcome records
    owner_attested + why it was not checked (decision_log.outcome, additive)."""
    jev = (dec or {}).get("jev_verdict")
    reason = unchecked(run, jev)
    if not reason:
        return "confirmed done by A"
    if not attested:
        from initiatives import store  # noqa: PLC0415
        raise store.StoreError(
            "nothing checked this goal (" + reason + ") — it can't be confirmed done on trust. "
            f"Try it yourself; if it works press «{ATTEST_LABEL}» or reply /project approve "
            f"<project> {ATTEST_WORD}; if not: /project change <what's missing> "
            f"(ما انفحص — جرّبه بنفسك؛ إذا زابط اكبس «{ATTEST_LABEL_AR}»)")
    out = (f"confirmed done by A — owner_attested (goal run: "
           f"{(run or {}).get('verdict') or 'none'}, jev: {jev or 'none'}, reason: {reason})")
    log.info("project_milestone_done_owner_attested", decision_id=(dec or {}).get("id"),
             milestone=(dec or {}).get("milestone_id"), reason=reason,
             run_verdict=(run or {}).get("verdict"), jev=jev)
    return out


def recommends_done(run: Optional[dict], jev: Any, *, hygiene_ok: Any = None) -> bool:
    """PURE. Does the card recommend pressing ✅ Done (legacy rule + this module)?"""
    if hygiene_ok is False or (run or {}).get("verdict") == "failed":
        return False
    return not unchecked(run, jev)


def confirm_allowed(run: Optional[dict], jev: Any, *, hygiene_ok: Any = None,
                    attested: bool = False) -> bool:
    """PURE mirror of gates.confirm_done's blocks (failed run, hygiene, unchecked)."""
    if (run or {}).get("verdict") == "failed" or hygiene_ok is False:
        return False
    return attested or not unchecked(run, jev)


# ── success gate: an unproven reproduce step is never verified ───────────

def repro_unproven(analysis: Any) -> bool:
    """PURE. The spec's reproduce+verify receipt (spec.analysis.reproduce_verify) exists
    and did NOT prove red→green (unproven green→green, repair red→red, skip = never
    ran). No receipt (not a reproduced bug fix) -> False."""
    if not isinstance(analysis, dict):
        return False
    rv = analysis.get("reproduce_verify")
    if not isinstance(rv, dict) or not rv:
        return False
    return str(rv.get("action") or "").strip().lower() != REPRO_VERIFIED


def sg_status(new_status: Optional[str], analysis: Any, verdict: Optional[dict]) -> Optional[str]:
    """The success-gate sweep's next status: verified / verified_done become 'blocked'
    (the existing honest status, with a repro_unproven blocker on the verdict so the
    owner message names it) when the reproduce step did not prove the fix.
    ready-hard-holds (sq-merge-safety, acmev1#156 2026-11-25): a red→red reproduction (the symptom STILL
    reproduces), a failed user journey, or planned journeys that could not run (the product did not start) are never
    `verified_done` — the gate goes 'blocked' with that blocker, never demoted to information."""
    hard = _hard_blocker(new_status, analysis, verdict)
    if hard:
        return hard
    if new_status not in ("verified", "verified_done") or not repro_unproven(analysis):
        return new_status
    v = verdict if isinstance(verdict, dict) else {}
    if _docs_only_prs(v):
        # sq-draft (owner 2026-11-20): b2bService#48, a read-only parity report (two .md files), went
        # verified → "blocked: the fix was never proven" — a documentation-only change has no bug to
        # reproduce, so the reproduce receipt says nothing about it
        log.info("success_gate.repro_skipped_docs_only", was=new_status)
        return new_status
    rv = (analysis or {}).get("reproduce_verify") or {}
    from v2.orchestration import ready_rules as _rr  # noqa: PLC0415 — sq-why-draft hold-info-only
    if _rr.gate_blockers([{"kind": REPRO_UNPROVEN}], v.get("prs") or [])[1]:
        # every PR is built and its CI green / absent: «fix not proven» is a PR comment, not a hold (Alex 2026-11-24)
        v.setdefault("info", []).append({"kind": REPRO_UNPROVEN, "detail": f"reproduce_verify: {rv.get('action')}"})
        log.info("success_gate.repro_unproven_info", was=new_status, action=rv.get("action"))
        return new_status
    v.setdefault("blockers", []).append({"kind": REPRO_UNPROVEN,
                                         "detail": f"reproduce_verify: {rv.get('action')}"})
    v.setdefault("reasons", []).append("blocker:" + REPRO_UNPROVEN)
    v["status"] = "blocked"
    v["positive"] = False
    log.info("success_gate.repro_unproven_blocked", was=new_status, action=rv.get("action"))
    return "blocked"


# the success gate's owner bullets for the sq-merge-safety blocker kinds (registered into success_gate._BLOCKER_TEXT
# when such a blocker is raised — success_gate.py sits at the god-module ceiling)
_HARD_TEXT = {
    "ar": {"fix_red": "الفحص بيّن إنه المشكلة يلّي بلّغت عنها لسّا بتصير بعد التعديل — يعني الإصلاح ما زبط",
           "journey_not_run": "ما قدر Squad يجرّب رحلات المستخدم لأنه نسخة المنتج المحلية ما اشتغلت"},
    "en": {"fix_red": "the check shows the reported problem still happens after the change — the fix did not work",
           "journey_not_run": "the user journeys could not be tried because the local copy of the product did not "
                              "start"},
}


def _register_texts() -> None:
    from v2.orchestration import success_gate as _sg  # noqa: PLC0415
    for lg, rows in _HARD_TEXT.items():
        for k, t in rows.items():
            _sg._BLOCKER_TEXT.setdefault(lg, {}).setdefault(k, t)


def _hard_blocker(new_status: Optional[str], analysis: Any, verdict: Optional[dict]) -> Optional[str]:
    """'blocked' (with the blocker on the verdict) when a sq-merge-safety hard hold stands; None otherwise."""
    try:
        if new_status not in ("verified", "verified_done") or not isinstance(analysis, dict):
            return None
        from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
        if not _prg.hard_holds_on():
            return None
        v = verdict if isinstance(verdict, dict) else {}
        rows = _prg.hard_rows(analysis, list(v.get("blockers") or []))
        if not rows:
            return None
        _register_texts()
        for r in rows:
            v.setdefault("blockers", []).append({"kind": r["kind"], "detail": str(r.get("detail") or "")[:200]})
            v.setdefault("reasons", []).append("blocker:" + r["kind"])
        v["status"] = "blocked"
        v["positive"] = False
        log.info("success_gate.hard_hold_blocked", was=new_status, kinds=",".join(r["kind"] for r in rows))
        return "blocked"
    except Exception as e:  # noqa: BLE001 — the legacy rule below decides
        log.warning("done_honesty.hard_blocker_failed", error=type(e).__name__)
        return None


def _docs_only_prs(verdict: dict) -> bool:
    """PURE. Every PR row of the verdict is a documentation-only change (success_gate docs_only)."""
    rows = [p for p in (verdict or {}).get("prs") or [] if isinstance(p, dict)]
    if not rows or not all(p.get("docs_only") is True for p in rows):
        return False
    try:
        from v2.orchestration import success_gate as _sg  # noqa: PLC0415
        return _sg.docs_only_gate()
    except Exception as e:  # noqa: BLE001
        log.debug("done_honesty.docs_only_flag_failed", error=type(e).__name__)
        return False


# ── offline replay (no DB) ───────────────────────────────────────────────

def _load(x: Any) -> Any:
    if isinstance(x, str):
        try:
            return json.loads(x)
        except ValueError as e:
            log.warning("done_honesty_replay_bad_json", error=str(e)[:80])
            return {}
    return x


def replay_goal_card_info(decision: dict, goal_run_event: Optional[dict], jev_verdict: Any,
                          lang: str = "ar", acceptance: Optional[list] = None) -> dict:
    """PURE (no DB): rebuild the goal-done card + the gates' decisions from stored rows.

    decision       decision_log row-like dict: id, initiative_id, milestone_id, title,
                   body (JSON text or dict: merged / skipped / goal_run / hygiene),
                   optional jev_verdict
    goal_run_event epic_events row (data_json) or the flat record; None = no run
                   (default: decision.body.goal_run, what the card was built from)
    jev_verdict    'yes' | 'no' | 'unverified' | None (default: decision.jev_verdict)
    acceptance     the goal's AC lines (epic_phases.acceptance_json.acceptance); default:
                   the run's criteria."""
    from initiatives import gates, goal_run  # noqa: PLC0415
    body = _load(decision.get("body") if "body" in decision else decision.get("body_json")) or {}
    body = body if isinstance(body, dict) else {}
    ev = goal_run_event if goal_run_event is not None else body.get("goal_run")
    run = (goal_run._event_data(ev) if ev else None) or None
    jev = jev_verdict if jev_verdict is not None else decision.get("jev_verdict")
    crits = acceptance if acceptance is not None else [
        c.get("criterion") for c in (run or {}).get("criteria") or [] if isinstance(c, dict)]
    skipped = [str(t) for t in body.get("skipped") or []]
    m = {"id": decision.get("milestone_id"), "n": None, "outcome": decision.get("title") or "",
         "acceptance": [c for c in crits if c],
         "specs": [{"title": str(t), "status": "merged"} for t in body.get("merged") or []]
         + [{"title": t, "status": "skipped"} for t in skipped]}
    ini = {"id": decision.get("initiative_id") or "ini", "name": decision.get("initiative_name")
           or decision.get("initiative_id") or "project"}
    en, ar = gates.done_card(ini, m, run_on=True, run=run, hy={}, skipped=skipped, jev=jev)
    hyg = body.get("hygiene") if isinstance(body.get("hygiene"), dict) else {}
    hyg_ok = hyg.get("ok")
    text = ar if _ar(lang) else en
    return {"card_text": text, "card_en": en, "card_ar": ar,
            "unchecked": unchecked(run, jev),
            "recommends_done": recommends_done(run, jev, hygiene_ok=hyg_ok),
            "confirm_allowed": confirm_allowed(run, jev, hygiene_ok=hyg_ok),
            "confirm_allowed_if_attested": confirm_allowed(run, jev, hygiene_ok=hyg_ok,
                                                           attested=True),
            "buttons": [getattr(b, "key", "") for b in done_actions(
                "milestone_done", text, _legacy_done_buttons())],
            "run_verdict": (run or {}).get("verdict"), "jev": jev}


def _legacy_done_buttons() -> list:
    from chat import cards  # noqa: PLC0415
    return list(cards.BUTTONS["milestone_done"])


def replay_goal_card(decision: dict, goal_run_event: Optional[dict], jev_verdict: Any,
                     lang: str = "ar") -> tuple:
    """(card_text, recommends_done, confirm_allowed) — see replay_goal_card_info."""
    r = replay_goal_card_info(decision, goal_run_event, jev_verdict, lang)
    return r["card_text"], r["recommends_done"], r["confirm_allowed"]


__all__ = ["enabled", "unchecked", "is_attest", "checklist", "card_parts", "text_note",
           "has_marker", "done_actions", "confirm_outcome", "recommends_done", "confirm_allowed",
           "repro_unproven", "sg_status", "replay_goal_card", "replay_goal_card_info",
           "ATTEST_KEY", "ATTEST_WORD", "ATTEST_LABEL", "ATTEST_LABEL_AR", "REPRO_UNPROVEN"]
