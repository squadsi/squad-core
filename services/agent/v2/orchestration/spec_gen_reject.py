"""v2/orchestration/spec_gen_reject.py — what the customer hears when the
worker spec_gen returns NOT ok (incident 2026-10-21, session 49a4f579).

Incident: an Arabic super-admin pasted an SSO error JSON
("temporarily_unavailable"). Discovery grounded it, the bug-diagnosis pass
concluded "no code defect — a deliberate fail-safe that fires when Redis is
unavailable", and spec_gen's confidence gate REJECTED the spec (0.72 < 0.75)
logging "orchestrator will ask customer to clarify". But
SpecOrchestrator.handle_spec_gen_job treated EVERY ok=False result as a
generator crash and sent error_spec_failed ("ما قدرنا نحلل طلبك … أرسل
النص أقصر") — blaming the customer's input and asking nothing.

This module owns the not-ok branch (kept out of the frozen god-module):

  1. diagnosis concluded no code defect (deliberate fail-safe / infra /
     config) → tell the customer that finding plainly (audience-aware) and
     offer options (investigate infra / add retry-fallback / change behaviour)
     as ONE grounded clarification they can answer.
  2. confidence-gate reject / contracts-gate reject → ONE grounded
     clarification question (the spec's own question, else discovery's
     grounded question, else a question built on the spec's understood
     intent) in the session language — never error_spec_failed.
  3. anything else → the classified, honest message for that failure (a real
     internal failure gets the honest temporary-problem wording).


(error_spec_failed for every not-ok result). Default ON.
"""
from __future__ import annotations

import re
from typing import Any, Awaitable, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.spec_gen_reject")


# ── diagnosis "no code defect" conclusion ─────────────────────────────────

# The diagnosis agent ends WITHOUT submit_root_cause when it finds nothing to
# localize; its closing prose is the finding. Only an EXPLICIT no-defect /
# by-design verdict counts — an "UNLOCALIZED" shrug is not a finding.
_NO_DEFECT_RX = re.compile(
    r"\b(no (?:code |actual |real )?(?:defect|bug)s?\b|not a (?:code |software )?(?:defect|bug)"
    r"|nothing (?:is )?wrong with the code|the code is (?:correct|working)"
    r"|deliberate(?:ly)?\b|intentional(?:ly)?\b|fail[- ]?safe|by design"
    r"|working as (?:intended|designed)|(?:intended|expected) behaviou?r)",
    re.IGNORECASE,
)
_INFRA_RX = re.compile(
    r"\b(redis|cache|database|postgres|mysql|mongo|queue|broker|network|dns"
    r"|unreachable|unavailable|outage|connection|down\b|timeout|infrastructure"
    r"|third[- ]party|upstream|smtp|mail server)",
    re.IGNORECASE,
)
_CONFIG_RX = re.compile(
    r"\b(config(?:uration)?|misconfigur\w*|environment variable|env var|setting"
    r"|credential|secret|certificate)",
    re.IGNORECASE,
)
# (pattern, technical name, plain en, plain ar)
_DEPENDENCIES = (
    (re.compile(r"\bredis\b", re.I), "Redis",
     "the temporary storage service", "خدمة التخزين المؤقت"),
    (re.compile(r"\b(database|postgres|mysql|mongo\w*|sql server)\b", re.I), "the database",
     "the database", "قاعدة البيانات"),
    (re.compile(r"\b(queue|broker|rabbitmq|kafka|sqs)\b", re.I), "the message queue",
     "a background service", "خدمة داخلية مساندة"),
    (re.compile(r"\b(smtp|mail server|email provider)\b", re.I), "the mail server",
     "the email service", "خدمة البريد"),
    (re.compile(r"\bcache\b", re.I), "the cache",
     "the temporary storage service", "خدمة التخزين المؤقت"),
    (re.compile(r"\b(third[- ]party|upstream|external) (api|service|provider)\b", re.I),
     "an external service", "an external service", "خدمة خارجية"),
)
_META_SENTENCE_RX = re.compile(
    r"submit_root_cause|\btool\b|\bUNLOCALIZED\b|\bI (?:did not|didn't) call\b", re.I)
_PATHISH_RX = re.compile(
    r"\x60[^\x60]*\x60|[\w./-]*\w/[\w./-]+\.\w{1,5}\b|\b[\w-]+\.(?:py|ts|js|cs|go|java|rb|php)\b")


def _excerpt(text: str, limit: int = 400) -> str:
    """First sentences of the diagnosis prose, minus agent meta-talk and code
    paths — presentable to a TECHNICAL reader."""
    s = re.sub(r"\s+", " ", (text or "")).strip()
    s = re.sub(r"^I did not call\s+\S+,?\s*because\s+", "", s, flags=re.I)
    s = _PATHISH_RX.sub("", s)
    out: list[str] = []
    for sent in re.split(r"(?<=[.!?])\s+", s):
        sent = sent.strip()
        if not sent or _META_SENTENCE_RX.search(sent):
            continue
        if sum(len(x) + 1 for x in out) + len(sent) > limit:
            break
        out.append(sent[:1].upper() + sent[1:])
        if len(out) >= 3:
            break
    return " ".join(out).strip()


def classify_diagnosis_conclusion(text: str) -> Optional[dict]:
    """Pure. Map the diagnosis agent's closing prose to a structured
    no-defect finding, or None when it is not an explicit no-defect verdict."""
    s = (text or "").strip()
    if not s or not _NO_DEFECT_RX.search(s):
        return None
    kind = "infra" if _INFRA_RX.search(s) else ("config" if _CONFIG_RX.search(s) else "by_design")
    dep = None
    for rx, tech, plain_en, plain_ar in _DEPENDENCIES:
        if rx.search(s):
            dep = {"technical": tech, "plain_en": plain_en, "plain_ar": plain_ar}
            break
    return {"no_code_defect": True, "cause_kind": kind, "dependency": dep,
            "excerpt": _excerpt(s), "raw": s[:1500]}


def persist_diagnosis_conclusion(session_manager: Any, sid: str, session: dict,
                                 conclusion_sink: list) -> None:
    """Best-effort: store a no-defect diagnosis finding on session.data under
    discovery_diagnosis_conclusion (rides session→worker like the other
    discovery_* keys). Never raises."""
    try:
        concl = classify_diagnosis_conclusion(conclusion_sink[0] if conclusion_sink else "")
        if not concl:
            return
        session_manager.update(sid, data={"discovery_diagnosis_conclusion": concl})
        session["data"] = {**(session.get("data") or {}),
                           "discovery_diagnosis_conclusion": concl}
        _log.info("diagnosis.no_defect_persisted", sid=(sid or "")[:12],
                  cause_kind=concl["cause_kind"],
                  dependency=(concl.get("dependency") or {}).get("technical", ""))
    except Exception as e:  # noqa: BLE001
        _log.warning("diagnosis.no_defect_persist_failed",
                     error=f"{type(e).__name__}: {str(e)[:120]}")


# ── customer messages ─────────────────────────────────────────────────────

def no_defect_message(concl: dict, lang: str, nontechnical: bool,
                      translated_excerpt: str = "") -> str:
    """The finding, plainly. ar + en authored (other langs get en; the
    outbound localizer translates). Non-technical readers never see component
    names or jargon."""
    dep = concl.get("dependency") or {}
    kind = concl.get("cause_kind") or "by_design"
    if kind not in ("infra", "config", "by_design"):
        kind = "by_design"
    ar = (lang or "en") == "ar"
    if nontechnical:
        dep_txt = dep.get("plain_ar" if ar else "plain_en") or (
            "خدمة مساندة يعتمد عليها النظام" if ar
            else "a supporting service the system relies on")
        if ar:
            why = {"infra": f"بتظهر لما {dep_txt} تتعطّل أو ما تكون متاحة لحظياً",
                   "config": "بتظهر بسبب إعداد تشغيلي، مو بسبب خطأ بالبرنامج",
                   "by_design": "وهي سلوك مقصود بالنظام"}[kind]
            return ("🔎 Squad فحص المشكلة: ما في خطأ برمجي بالنظام. رسالة الخطأ اللي ظهرت "
                    f"هي حماية مقصودة {why} — يعني السبب تشغيلي وليس عيباً في البرنامج.")
        why = {"infra": f"appears when {dep_txt} is briefly down or unreachable",
               "config": "is caused by an operational setting, not a software fault",
               "by_design": "is intended behaviour of the system"}[kind]
        return ("🔎 Squad looked into it: there is no programming error in the system. "
                f"The error message you saw is a deliberate safety measure that {why} — "
                "so the cause is operational, not a defect in the software.")
    dep_txt = dep.get("technical") or (
        "أحد مكوّنات البنية التحتية" if ar else "an infrastructure dependency")
    detail = translated_excerpt or ("" if ar else concl.get("excerpt") or "")
    if ar:
        why = {"infra": f"بيشتغل لما {dep_txt} مو متاح — يعني السبب من البنية التحتية، مش bug بالكود",
               "config": "سببه إعدادات/بيئة التشغيل، مش bug بالكود",
               "by_design": "وهو سلوك مقصود (by design)، مش bug بالكود"}[kind]
        msg = f"🔎 نتيجة التشخيص: ما لقيت خلل بالكود. الخطأ اللي ظهر هو fail-safe مقصود {why}."
        return msg + (f"\n\nالتفاصيل: {detail}" if detail else "")
    why = {"infra": f"fires when {dep_txt} is unavailable — the cause is infrastructure, not a code bug",
           "config": "comes from configuration / environment, not a code bug",
           "by_design": "is intended behaviour (by design), not a code bug"}[kind]
    msg = f"🔎 Diagnosis: I found no defect in the code. The error is a deliberate fail-safe that {why}."
    return msg + (f"\n\nDetails: {detail}" if detail else "")


def no_defect_options_question(concl: dict, lang: str, nontechnical: bool) -> str:
    """ONE answerable question offering the next steps (<=300 chars so the
    clarification sanitizer keeps it)."""
    dep = concl.get("dependency") or {}
    if (lang or "en") == "ar":
        d = dep.get("plain_ar") if nontechnical else dep.get("technical")
        d = d or ("الخدمة المساندة" if nontechnical else "البنية التحتية")
        return (f"شو بتفضّل نعمل؟ 1) نفحص {d} ونعرف ليش بتتعطّل "
                "2) نخلي النظام يعيد المحاولة تلقائياً أو يستخدم بديل وقت العطل "
                "3) نغيّر السلوك نفسه (مثلاً رسالة أوضح للمستخدم) — أو قلّي إذا بدك شي تاني.")
    d = dep.get("plain_en") if nontechnical else dep.get("technical")
    d = d or ("the supporting service" if nontechnical else "the infrastructure")
    return (f"How would you like to proceed? 1) Investigate {d} and why it becomes unavailable "
            "2) Add an automatic retry / fallback so users don't see the error "
            "3) Change the behaviour itself (e.g. a clearer message) — or tell me something else.")


_QMARK_RX = re.compile(r"[?؟]")


def reject_question(parsed: dict, session_data: dict, lang: str) -> str:
    """Pure. The ONE grounded clarification for a confidence/contracts-gate
    reject: the spec's own question -> discovery's grounded question -> a
    question built on the spec's understood intent. Never empty."""
    from v2.orchestration.spec_orchestrator import _customer_safe_question  # noqa: PLC0415
    reason = str((parsed or {}).get("error") or "").strip()
    if reason and _QMARK_RX.search(reason):
        q = _customer_safe_question(reason)
        if q:
            return q
    for dq in (session_data or {}).get("discovery_questions") or []:
        q = _customer_safe_question(str(dq or ""))
        if q:
            return q
    intent = re.sub(r"\s+", " ", str((parsed or {}).get("intent") or "")).strip()
    intent = _PATHISH_RX.sub("", intent).strip()
    ar = (lang or "en") == "ar"
    if intent and intent != "(spec generation failed)":
        intent = intent[:160] + ("…" if len(intent) > 160 else "")
        if ar:
            q = (f"فهمت طلبك هيك: «{intent}». هل هذا هو المطلوب؟ وإذا لا، "
                 "شو بالضبط بدك نغيّر ووين (أي صفحة أو خطوة)؟")
        else:
            q = (f"I understood your request as: “{intent}”. Is that right? If not, "
                 "what exactly should change, and where (which page or step)?")
        q = _customer_safe_question(q)
        if q:
            return q
    if ar:
        return ("فهمت طلبك بس ناقصني تفصيل لأخطّط بدقة: شو النتيجة اللي بدك تشوفها بعد "
                "التعديل، ووين بالضبط (أي صفحة أو خطوة)؟")
    return ("I understood your request but need one detail to plan it precisely: what result "
            "do you expect after the change, and where exactly (which page or step)?")


def is_clarifiable_reject(result: dict) -> bool:
    """True for gate rejects that need ONE customer answer (not a crash)."""
    from v2.orchestration.spec_orchestrator import _classify_spec_gen_error  # noqa: PLC0415
    err = str((result or {}).get("error") or "")
    return bool((result or {}).get("needs_clarification")) or (
        _classify_spec_gen_error(err) == "error_spec_needs_clarification")


async def _to_lang(text: str, lang: str) -> str:
    """Best-effort English -> session language (short-circuits when the text
    is already in the target script). "" on failure."""
    if not text or (lang or "en") == "en":
        return text
    try:
        from v2.language_layer import translate_from_english  # noqa: PLC0415
        return (await translate_from_english(text, lang)) or ""
    except Exception as e:  # noqa: BLE001
        _log.warning("spec_gen_reject.translate_failed", error=f"{type(e).__name__}")
        return ""


async def handle_not_ok(
    *,
    result: dict,
    session_data: dict,
    lang: str,
    nontechnical: bool,
    send: Callable[[str], Awaitable[Any]],
    emit_clarification: Callable[[list], Awaitable[bool]],
    localize: Callable[..., str],
    classify: Callable[[str], str],
    sid: str = "",
    spec_request: str = "",
    project_names: Optional[dict] = None,
) -> str:
    """Route a not-ok spec_gen result. Returns the state the caller closes the
    origin session with: "cancelled" (a clarification session now owns the
    conversation) or "failed"."""
    result = result or {}
    parsed = result.get("parsed") or {}
    concl = (session_data or {}).get("discovery_diagnosis_conclusion") or {}
    err = str(result.get("error") or "")
    clarifiable = is_clarifiable_reject(result)

    # 1. Diagnosis found NO code defect → say so + offer options. Only when
    #    the gate rejected (or no hard error) — a provider crash stays honest.
    if isinstance(concl, dict) and concl.get("no_code_defect") and (clarifiable or not err):
        _ex = ""
        if not nontechnical and concl.get("excerpt"):
            _ex = await _to_lang(concl["excerpt"], lang)
        await send(no_defect_message(concl, lang, nontechnical, translated_excerpt=_ex))
        q = no_defect_options_question(concl, lang, nontechnical)
        _log.info("spec_gen_reject.no_defect_finding", sid=sid[:12],
                  cause_kind=concl.get("cause_kind"), nontechnical=nontechnical)
        if await emit_clarification([q]):
            return "cancelled"
        await send(q)   # the options still reach the customer
        return "failed"

    # 2. Gate reject → ONE grounded question, never error_spec_failed.
    if clarifiable:
        q = reject_question(parsed, session_data, lang)
        q = (await _to_lang(q, lang)) or q
        _log.info("spec_gen_reject.clarify", sid=sid[:12], error=err[:60],
                  question_chars=len(q))
        if await emit_clarification([q]):
            return "cancelled"
        await send(localize(
            "error_spec_needs_detail", lang,
            "🤔 I need a bit more detail to plan this precisely — could you name the "
            "exact page/feature or rephrase it, and I'll get right on it?"))
        return "failed"

    # 3. Real failure → the classified, honest message.
    key = classify(err)
    from v2.orchestration import honest_internal_fail as _hif  # noqa: PLC0415
    if _hif.is_internal(result, key):
        # OUR planner's spec failed our validator: never blame the
        # request; ask which project only when the request really is ambiguous.
        choices = _hif.ambiguous_projects(result, session_data, spec_request, project_names)
        if choices:
            q = _hif.project_question_en(choices)
            q = (await _to_lang(q, lang)) or q
            _log.info("spec_gen_reject.project_choice", sid=sid[:12], choices=len(choices))
            if await emit_clarification([q]):
                return "cancelled"
            await send(q)
            return "failed"
        _log.info("spec_gen_reject.honest_internal", sid=sid[:12], key=key, error=err[:120],
                  reason_key=((result.get("spec_reject") or {}).get("reason_key") or ""))
        await send((await _to_lang(_hif.HONEST_EN, lang)) or _hif.HONEST_EN)
        return "failed"
    _log.info("spec_gen_reject.classified_failure", sid=sid[:12], key=key, error=err[:120])
    await send(localize(key, lang,
                        "⚠️ Something went wrong inside Squad — please try again shortly."))
    return "failed"


async def route_for_orchestrator(orch: Any, *, result: dict, session: dict,
                                 spec_request: str, lang: str, tenant_id: str,
                                 sid: str) -> str:
    """Bind handle_not_ok to a SpecOrchestrator's channel + clarification
    emitter (keeps the frozen handle_spec_gen_job call site to one line).
    Returns the state to close the origin session with."""
    from v2.orchestration import spec_orchestrator as _so  # noqa: PLC0415
    phone = session.get("phone", "") or ""
    channel = session.get("channel", "web") or "web"
    chat_id = session.get("chat_id", phone) or phone

    async def _send(m: str) -> None:
        await orch.wa_send(phone, m, channel, chat_id)

    from v2 import route_target as _rt  # noqa: PLC0415 — routefix point 5: the open target question first
    if is_clarifiable_reject(result) and await _rt.ask_if_open(
            orch, sid, spec_request, phone, channel, chat_id, tenant_id, session.get("workspace_id", "") or ""):
        return "cancelled"

    async def _clar(qs: list) -> bool:
        return await orch._emit_grounded_clarification(
            phone=phone, channel=channel, chat_id=chat_id, tenant_id=tenant_id,
            workspace_id=session.get("workspace_id", "") or "", language=lang,
            original_text=spec_request, questions=qs, discovery_confidence=0.0)

    return await handle_not_ok(
        result=result, session_data=session.get("data") or {}, lang=lang,
        nontechnical=_so._opener_is_nontechnical(phone, tenant_id),
        send=_send, emit_clarification=_clar, localize=_so._localize,
        classify=_so._classify_spec_gen_error, sid=sid, spec_request=spec_request,
        project_names=_project_names(orch, phone, tenant_id))


def _project_names(orch: Any, phone: str, tenant_id: str) -> dict:
    """{project_id: name} of the requester's projects ({} on any failure)."""
    try:
        return {pid: str((p or {}).get("name") or pid)
                for pid, p in (orch._get_user_projects(phone, tenant_id) or {}).items()}
    except Exception as e:  # noqa: BLE001
        _log.warning("spec_gen_reject.project_names_failed", error=type(e).__name__)
        return {}
