"""Contradictory request -> ONE plain question before planning (Squad fix #5c, request-contradiction-ask,
default on; 2026-11-16).

Acme funnels RC5: ini_ecbe33aaaa was titled «I want to build a new (total brand new) funnel builder»,
the owner then answered «extend» (card #482, «تمديد الموجود فقط» #486) while #483 said the existing one does
not work and must be rebuilt as a whole journey. Squad planned on top of both and built a new layer next to
the old one (26 PRs, goals "done" with goal_run not_run).

  detect(text)          PURE. ("extend" phrase, "brand new" phrase) when one request asks for both - extend /
                        reuse / build on the existing AND brand new / from scratch / rebuild from zero - in
                        English or Arabic. None otherwise, and None for a text that already carries the
                        answer to this question (ANSWER_MARK).
  question(...)         the ONE plain question (en / ar; other languages get the English source, which the
                        channel's language layer translates) with two numbered options.
  map_answer(text)      "1"/"2"/words -> the plain sentence the planner reads.
  ask(orch, ...)        standalone requests: opens ONE clarification (kind=extend_or_new; the conversation
                        budget does not apply - asked at most once per request) and sends the question; the
                        caller closes the origin intake session.
  on_answer(pending, t) clarification/gate.evaluate_answer hook: the reply to this question is never
                        re-scored into more questions -> the original request + "Answer: ..." proceeds.
  kickoff_ask(state)    project kickoff: the same question as the ONE blocking open question before the
                        project sheet (asked once per kickoff).
"""
from __future__ import annotations

import re
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.request_contradiction")

KIND = "extend_or_new"
ANSWER_MARK = "[extend-or-new answered]"
_EXTEND = re.compile(
    r"\b(extend(?:s|ing)? (?:the |what )?(?:existing|current|old|it)|^\s*extend\W*$|build(?:ing)? on (?:top of )?"
    r"(?:the |what )?(?:existing|current|old)|on top of the (?:existing|current)|keep (?:the )?(?:existing|current)"
    r"|improve (?:the )?(?:existing|current)|(?:existing|current) (?:one|system|code|implementation) as (?:the )?"
    r"base)\b"
    r"|تمديد الموجود|تمديد النظام|توسيع الموجود|توسيع النظام|نبني على الموجود|البناء على الموجود|"
    r"بناء على الموجود|اعتمد على الموجود|طور الموجود|طوّر الموجود|تطوير الموجود|نفس النظام الموجود", re.I | re.M)
_NEW = re.compile(
    r"\b((?:total(?:ly)?|completely|entirely|brand) new|brand-new|from scratch|start (?:over|from zero)|"
    r"rebuild (?:it |everything )?from (?:scratch|zero)|throw (?:it|the old one) away|replace (?:it|the "
    r"(?:existing|current|old) one) (?:entirely|completely))\b"
    r"|جديد كلي|جديد بالكامل|جديدة بالكامل|جديد كليا|جديد كلياً|جديدة كليا|من الصفر|من اول وجديد|من أول وجديد|"
    r"من جديد كليا|بناء جديد بالكامل|كله جديد|كلها جديدة", re.I)
_OPT_EXTEND = ("Extend what already exists: keep the current implementation, fix it and add to it.",
               "طوّر الموجود: خلّي النظام الحالي، صلّحه وزيد عليه.")
_OPT_NEW = ("Build a new one and retire the old one: the new implementation replaces the current one, which is "
            "removed in the same work (nothing is left running side by side).",
            "ابنِ واحد جديد وشيل القديم: الجديد بيحل محل الحالي وبينشال القديم بنفس الشغل (ما بيضل شي شغال جنب "
            "التاني).")


def enabled(tenant_id: str = "") -> bool:
    return True


def detect(text: Any) -> Optional[tuple]:
    s = str(text or "")
    if not s.strip() or ANSWER_MARK in s:
        return None
    e, n = _EXTEND.search(s), _NEW.search(s)
    if not e or not n:
        return None
    return (e.group(0).strip(), n.group(0).strip())


def _ar(lang: str, text: str = "") -> bool:
    return str(lang or "").startswith("ar") or bool(re.search(r"[\u0600-\u06FF]", str(text or "")))


def question(pair: tuple, lang: str = "en", text: str = "") -> str:
    ext, new = pair
    if _ar(lang, text):
        return "\n".join([
            "❓ سؤال واحد قبل ما خطط:",
            f"طلبك فيه «{ext}» وكمان «{new}». هدول عكس بعض، وإذا بنيت الاتنين بيصير عندك نظامين جنب بعض.",
            "شو بدك؟",
            f"1️⃣ {_OPT_EXTEND[1]}",
            f"2️⃣ {_OPT_NEW[1]}",
            "جاوب بـ 1 أو 2 (أو اكتب جوابك)."])
    return "\n".join([
        "❓ One question before I plan:",
        f"Your request says \"{ext}\" and also \"{new}\". Those pull in opposite directions, and building both "
        "leaves you with two systems side by side.",
        "Which one do you want?",
        f"1️⃣ {_OPT_EXTEND[0]}",
        f"2️⃣ {_OPT_NEW[0]}",
        "Reply 1 or 2 (or write your answer)."])


def map_answer(text: Any) -> str:
    s = str(text or "").strip()
    low = s.lower()
    if re.fullmatch(r"(1|1️⃣|١|one|first|option 1|الأول|الاول|اول)\W*", low) or (
            _EXTEND.search(s) and not _NEW.search(s)):
        return _OPT_EXTEND[0]
    if re.fullmatch(r"(2|2️⃣|٢|two|second|option 2|الثاني|التاني|تاني)\W*", low) or (
            _NEW.search(s) and not _EXTEND.search(s)):
        return _OPT_NEW[0]
    return s


def clarified(original: str, answer: str) -> str:
    return (f"{str(original or '').strip()}\n\n{ANSWER_MARK} Question: extend the existing implementation or "
            f"build a new one? Answer: {map_answer(answer)}")


async def ask(orch: Any, *, text: str, phone: str, channel: str, chat_id: str, tenant_id: str,
              workspace_id: str, lang: str = "en") -> bool:
    """Standalone request: open the ONE question. True = asked (the caller stops and closes its intake)."""
    try:
        pair = detect(text) if enabled(tenant_id) else None
        if not pair or __import__("v2.thread_followup", fromlist=["_"]).current():
            return False
        from clarification import state as _cs  # noqa: PLC0415
        from v2.orchestration import session_manager as _sm  # noqa: PLC0415
        msg = question(pair, lang, text)
        clar = _cs.open_clarification(phone=phone, tenant_id=tenant_id, workspace_id=workspace_id,
                                      channel=channel, chat_id=chat_id, original_text=text,
                                      questions=[msg.splitlines()[1]], confidence=0.0)
        if not clar:
            return False
        _sm.update(clar, data={"clar_kind": KIND, "contradiction": list(pair)})
        await orch.wa_send(phone, msg, channel, chat_id)
        q_lang = "ar" if _ar(lang, msg) else "en"
        _log.info("request_contradiction_asked", clar_sid=clar[:16], lang=q_lang)
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("request_contradiction_ask_failed", error=str(e)[:200])
        return False


def _data(session: Any) -> dict:
    import json  # noqa: PLC0415
    d = (session or {}).get("data") if isinstance(session, dict) else None
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except ValueError as e:
            _log.debug("request_contradiction_data_unreadable", error=str(e)[:80])
            d = {}
    return d if isinstance(d, dict) else {}


def on_answer(pending: Any, text: str) -> Optional[str]:
    """The clarified request text when 'pending' is this question's clarification; None otherwise."""
    d = _data(pending)
    if d.get("clar_kind") != KIND:
        return None
    try:
        from clarification import state as _cs  # noqa: PLC0415
        _cs.record_answer_and_advance(session=pending, answer=str(text or "")[:1000], next_questions=None,
                                      new_confidence=1.0)
    except Exception as e:  # noqa: BLE001
        _log.warning("request_contradiction_record_failed", error=str(e)[:160])
    mapped = map_answer(text)
    choice = "extend" if mapped == _OPT_EXTEND[0] else "new" if mapped == _OPT_NEW[0] else "free_text"
    _log.info("request_contradiction_answered", clar_sid=str(pending.get("id") or "")[:16], choice=choice)
    return clarified(str(d.get("original_text") or ""), text)


def kickoff_texts(ini: dict, state: dict) -> list:
    """What the owner asked for in a kickoff: the project name / goal / description, his chat turns, and the
    decisions he made on cards (e.g. «قرار #482: تمديد الموجود فقط» on ini_ecbe33aaaa «total brand new»)."""
    out = [(ini or {}).get(k) for k in ("name", "title", "goal", "description")]
    out += [t.get("text") for t in (state or {}).get("turns") or [] if isinstance(t, dict) and t.get("role") == "user"]
    try:
        from initiatives import store as _store  # noqa: PLC0415
        out += [d.get("title") for d in _store.list_decisions(ini["tenant_id"], ini["id"], limit=80)
                if d.get("decided_at") and d.get("decision_type") != "charter_approval"]
    except Exception as e:  # noqa: BLE001 - the chat alone still counts
        _log.debug("request_contradiction_decisions_failed", error=str(e)[:120])
    return [str(x) for x in out if x]


def kickoff_ask(state: dict, texts: list) -> Optional[dict]:
    """Project kickoff: the open_ask for this contradiction, once per kickoff (None = nothing to ask)."""
    if not isinstance(state, dict) or state.get("extend_or_new_asked"):
        return None
    pair = detect("\n".join(str(t or "") for t in texts))
    if not pair:
        return None
    lang = str(state.get("lang") or "en")
    q = question(pair, lang)
    state["extend_or_new_asked"] = True
    lines = q.splitlines()
    return {"question": "\n".join(lines[1:3]), "suggestion": "\n".join(lines[3:5]), "blocking": True,
            "topic": KIND}


__all__ = ["ANSWER_MARK", "KIND", "ask", "clarified", "detect", "enabled", "kickoff_ask", "kickoff_texts",
           "map_answer", "on_answer", "question"]
