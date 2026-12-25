"""v2/contracts/drift_i18n.py — contract-drift explanations in the SESSION
language, rendered from STRUCTURED facts with localized templates (never an
LLM translation).

drift_explain builds English text per issue (tech / plain / todo). That text
reached an Arabic reader as English lines inside the Arabic merge-time RED
alert (merge_guard folds it into the merged_final_state post, raw — no
translate pass) and as LLM-translated step-note / final-summary lines
(identifiers paraphrased, sentences re-worded per run). Here:

  * facts(row, prod, cons, ep) — the structured fields of ONE issue (template
    key, both sides' names, endpoint, emitted endpoint, field lists, files,
    the engine's detail) — stored on every issue next to the English text and
    persisted with the merge-guard verdict (merge_guard._compact);
  * issue_text(facts, lang) — tech / plain / todo from the templates. "en" is
    byte-identical to drift_explain's wording (parity-tested); "ar" is
    Arabic; any other language falls back to "en";
  * summary_block / todo_note / localize_plan — the final-summary block, the
    per-step note and the merge alert lines in that language. Non-English
    output is marked PRE-LOCALIZED (v2/prelocalized.py) so audience.render /
    language_layer never translate or rewrite it again.

Identifiers stay VERBATIM and LTR-safe: HTTP methods + paths, field names,
file:line, shapes and engine evidence in code spans, service names in bold,
PR refs as links — exactly the markup channel_markup already renders. The
engine's P2 detail sentences (shape_model / checker / verifier) are parsed
into their parts and re-rendered; an unknown detail is shown verbatim as code.

tech_support readers keep the plain (no-jargon) variant, also localized.

(default on; off = legacy English text + the
outbound translate pass). Pure; never raises.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from observability.logging import get_logger
from v2 import card_sentences as _cs
from v2 import prelocalized as _pl
from v2.contracts import drift_explain as _dx
from v2.contracts import verdict as _v3

_log = get_logger("squadcode.contracts.drift_i18n")

SUPPORTED = ("en", "ar")
_OFF = ("0", "off", "false", "no")
_P2 = ("envelope_mismatch", "request_body_mismatch", "wrong_service")
_KEYS_AS_IS = ("route_not_served", "checker_error", "finalize_divergence", "producer_unverifiable") + _P2


def enabled() -> bool:
    return True


def lang_of(lang: Any) -> str:
    """Template language: a supported one, else en."""
    lg = str(lang or "en").strip().lower()[:2]
    return lg if lg in SUPPORTED else "en"


def session_lang(session: Optional[dict]) -> str:
    """The request's language (customer_outbound.session_lang), else en."""
    try:
        from v2.customer_outbound import session_lang as _sl  # noqa: PLC0415
        return str(_sl(session) or "en").strip().lower() or "en"
    except Exception as e:  # noqa: BLE001
        _log.debug("drift_i18n.session_lang_failed", error=str(e)[:120])
        return "en"


def _wrap(text: str, requested: str) -> str:
    """Any non-English reader: mark pre-localized (no translate pass after)."""
    return _pl.mark(text) if text and str(requested or "en").strip().lower()[:2] != "en" else text


# ── structured facts ───────────────────────────────────────────────────────

def _key(row: dict, reason: str, side: str) -> str:
    """Template key — the same branch order as drift_explain._issue."""
    if reason == "unverifiable" and (row.get("param_only") or not row.get("no_facts")):
        return "dynamic"
    if reason == "unverifiable":
        return "unv_cons" if side == "consumer" else "unv_prod"
    if reason == "wrong_endpoint":
        return "wrong_ep_cons" if side == "consumer" else "wrong_ep_prod"
    if reason == "field_drift":
        if row.get("producer_missing") or (side == "producer" and not row.get("consumer_undeclared")):
            return "field_missing"
        return "field_extra"
    if reason in ("no_producer_impl", "no_registered_producer"):
        return "no_producer"
    if reason in _KEYS_AS_IS:
        return reason
    if reason == "stale_contract":
        return "stale_detail" if (not _dx._emitted(row) and row.get("detail")) else "stale"
    return "other"


def facts(row: dict, prod: dict, cons: dict, ep: str) -> dict:
    """Structured fields of one drift issue ({} on failure)."""
    try:
        row, prod, cons = row or {}, prod or {}, cons or {}
        reason = str(row.get("reason") or "")
        side = _dx._row_side(row)
        me = cons if side == "consumer" else prod
        f: dict = {"k": _key(row, reason, side), "reason": reason, "side": side,
                   "pn": str(prod.get("name") or ""), "cn": str(cons.get("name") or ""),
                   "me": str(me.get("name") or ""), "ep": str(ep or ""),
                   "where": [str(x) for x in me.get("mentions") or []]}
        if reason in ("wrong_endpoint", "stale_contract"):
            f["got"] = _dx._emitted(row)
        if reason == "field_drift":
            f["miss"] = _dx._fields(row.get("producer_missing"))
            f["extra"] = _dx._fields(row.get("consumer_undeclared"))
            f["agreed"] = _dx._fields(row.get("treaty_fields") or row.get("registered_fields"))
        det = str(row.get("detail") or "")
        if det.strip():
            f["det"] = det[:600]
        return f
    except Exception as e:  # noqa: BLE001
        _log.warning("drift_i18n.facts_failed", error=str(e)[:160])
        return {}


# ── small helpers ──────────────────────────────────────────────────────────

def _code(x: Any) -> str:
    return "`" + str(x or "").replace("`", "'").strip() + "`"


def code_list(names: list, lang: str, cap: int = 6) -> str:
    names = [str(n) for n in names or []]
    if lang != "ar":
        return _dx._code_list(names, cap)
    more = f" +{len(names) - cap} كمان" if len(names) > cap else ""
    return "، ".join(_code(n) for n in names[:cap]) + more


def _sep(lang: str) -> str:
    return "؛ " if lang == "ar" else "; "


def _comma(lang: str) -> str:
    return "، " if lang == "ar" else ", "


def _p2_det(det: str) -> str:
    return det.split(": ", 1)[1] if ": " in det else det


# ── English (byte-identical to drift_explain._issue / _p2_issue) ──────────

def _en(f: dict) -> tuple:
    k, ep = f.get("k") or "other", f.get("ep") or ""
    pn, cn = f.get("pn") or "the server", f.get("cn") or "the client"
    where = ", ".join(f"`{x}`" for x in f.get("where") or [])
    det = str(f.get("det") or "")
    if k == "dynamic":
        n = f.get("me") or ""
        return (f"*{n}* builds the route dynamically, so Squad couldn't confirm it is exactly `{ep}`",
                "Squad couldn't confirm the two parts of the system use the same address",
                f"check by hand that *{n}* uses exactly `{ep}`")
    if k == "unv_cons":
        hint = (f" — the path appears in {where}, but only through a variable/helper, "
                f"so Squad couldn't trace an actual request to *{pn}*") if where else (
            " — the request may be missing, or built in a way Squad can't trace")
        return (f"*{cn}*'s change has no call Squad can match to `{ep}` on *{pn}*{hint}",
                f"Squad couldn't confirm that {cn} actually connects to {pn} for this",
                f"in *{cn}*" + (f" ({where})" if where else "")
                + f", make sure it sends `{ep}` to *{pn}* and reads the agreed response")
    if k == "unv_prod":
        hint = (f" — the path appears in {where}, but not as a route registration Squad "
                f"could read") if where else ""
        return (f"*{pn}*'s change has no route Squad can match to `{ep}`{hint}",
                f"Squad couldn't confirm that {pn} actually offers this",
                f"make sure *{pn}* serves exactly `{ep}`")
    if k in ("wrong_ep_cons", "wrong_ep_prod"):
        got = f.get("got") or "a different endpoint"
        if k == "wrong_ep_cons":
            return (f"*{cn}* calls `{got}`, but *{pn}* serves `{ep}`",
                    f"{cn} asks {pn} at the wrong address", f"change *{cn}* to call `{ep}`")
        return (f"*{pn}* serves `{got}`, but the agreed endpoint (what *{cn}* calls) is `{ep}`",
                f"{pn} answers at a different address than {cn} uses", f"change *{pn}* to serve `{ep}`")
    if k == "field_missing":
        miss = list(f.get("miss") or [])
        return (f"*{pn}*'s response for `{ep}` is missing "
                + (_dx._code_list(miss) if miss else "agreed field(s)"),
                f"{pn} doesn't send back all the information {cn} needs",
                f"add {_dx._code_list(miss)} to *{pn}*'s `{ep}` response" if miss
                else f"return the agreed response from *{pn}*")
    if k == "field_extra":
        extra, agreed = list(f.get("extra") or []), list(f.get("agreed") or [])
        return (f"*{cn}* reads " + (_dx._code_list(extra) if extra else "field(s)")
                + f" from the `{ep}` response, which *{pn}* doesn't send"
                + (f" (agreed: {_dx._code_list(agreed)})" if agreed else ""),
                f"{cn} expects information that {pn} doesn't send",
                f"make *{cn}* read only the agreed fields"
                + (f" ({_dx._code_list(agreed)})" if agreed else "") + f", or add them to *{pn}*")
    if k == "no_producer":
        return (f"no change in *{pn}* serves `{ep}` — *{cn}* would call an endpoint that doesn't exist",
                f"{cn} relies on something {pn} doesn't offer yet",
                f"add `{ep}` to *{pn}* before merging *{cn}*")
    if k == "route_not_served":
        return (f"*{cn}* calls `{ep}`, which no service serves", f"{cn} calls an address nothing answers",
                f"point *{cn}* at an endpoint that exists, or add `{ep}` to *{pn}*")
    if k == "envelope_mismatch":
        return (f"*{pn}* and *{cn}* disagree on the response shape of `{ep}`: {_p2_det(det)[:220]}",
                f"{cn} expects the answer packaged differently than {pn} sends it",
                f"make *{cn}* read the shape *{pn}* returns (or return the agreed shape)")
    if k == "request_body_mismatch":
        return (f"the request body *{cn}* sends to `{ep}` doesn't match *{pn}*: {_p2_det(det)[:220]}",
                f"{cn} sends {pn} information in a form it doesn't accept",
                f"send exactly the fields *{pn}* requires for `{ep}`")
    if k == "wrong_service":
        return (f"*{cn}* sends `{ep}` to the wrong service: {_p2_det(det)[:220]}",
                f"{cn} asks the wrong system for this", f"point *{cn}*'s call for `{ep}` at *{pn}*'s base URL")
    if k in ("stale_detail", "stale"):
        plain = "both parts agree with each other, but the agreed plan is out of date"
        if k == "stale_detail":
            return (f"*{pn}* and *{cn}* agree with each other, but the contract for `{ep}` "
                    f"is out of date ({det[:200]})", plain,
                    "relock the contract to what both sides do (the code is consistent)")
        got = f.get("got") or "the same endpoint"
        return (f"*{pn}* and *{cn}* agree with each other on `{got}`, but the contract still says "
                f"`{ep}` — the contract is out of date", plain,
                f"update the contract to `{got}` (the code is consistent)")
    if k == "checker_error":
        return (f"the automatic check for `{ep}` hit an internal error",
                "Squad couldn't run the automatic check for this link", f"check both sides of `{ep}` by hand")
    if k == "finalize_divergence":
        d = det.strip()
        return (f"the two sides use different endpoints for `{ep}`" + (f" ({d[:160]})" if d else ""),
                "the two parts of the system use different addresses", f"make both sides use exactly `{ep}`")
    if k == "producer_unverifiable":
        return (f"Squad couldn't look up which routes *{pn}* serves, so `{ep}` is unconfirmed",
                "Squad couldn't confirm this link", f"check that *{pn}* serves `{ep}`")
    reason = f.get("reason") or ""
    return (f"the contract check didn't pass for `{ep}`" + (f" ({reason})" if reason else ""),
            "Squad couldn't confirm this link", f"check both sides of `{ep}` by hand")


# ── Arabic ─────────────────────────────────────────────────────────────────

def _w(where: str) -> str:
    """ (`path:line`) — or "" when the engine had no location."""
    return f" ({_code(where)})" if str(where or "").strip() else ""


def _shape_ar(label: str) -> str:
    s = str(label or "").strip()
    if s == "a bare list":
        return "قائمة مباشرة"
    if s == "an object":
        return "كائن"
    return _code(s)


def _names_ar(csv: str) -> str:
    return code_list([x for x in str(csv or "").split(",") if x.strip()], "ar")


_DET_AR = (
    (re.compile(r"^server returns (?P<p>.+?) \((?P<pw>[^()]*)\) but the client expects (?P<c>.+?) "
                r"\((?P<cw>[^()]*)\)$"),
     lambda m: (f"الخادم بيرجّع {_shape_ar(m['p'])}{_w(m['pw'])} بينما العميل بيتوقّع "
                f"{_shape_ar(m['c'])}{_w(m['cw'])}")),
    (re.compile(r"^client reads (?P<k>\S+) \((?P<cw>[^()]*)\) but the server returns (?P<p>.+?) "
                r"\((?P<pw>[^()]*)\)$"),
     lambda m: (f"العميل بيقرأ {_names_ar(m['k'])}{_w(m['cw'])} بينما الخادم بيرجّع "
                f"{_shape_ar(m['p'])}{_w(m['pw'])}")),
    (re.compile(r"^server requires (?P<f>\S+) \((?P<pw>[^()]*)\) but the client sends "
                r"(?P<s>\{[^}]*\}) \((?P<cw>[^()]*)\)$"),
     lambda m: (f"الخادم بيطلب {_names_ar(m['f'])}{_w(m['pw'])} بينما العميل بيبعت "
                f"{_code(m['s'])}{_w(m['cw'])}")),
    (re.compile(r"^field (?P<k>\S+): server expects (?P<a>\S+) \((?P<pw>[^()]*)\) but the client "
                r"sends (?P<b>\S+) \((?P<cw>[^()]*)\)$"),
     lambda m: (f"الحقل {_code(m['k'])}: الخادم بيتوقّع النوع {_code(m['a'])}{_w(m['pw'])} بينما "
                f"العميل بيبعت {_code(m['b'])}{_w(m['cw'])}")),
    (re.compile(r"^(?P<how>the client sends|the client change adds) (?P<f>\S+) \((?P<w>[^()]*)\) but "
                r"the server's request type \((?P<pw>[^()]*)\) does not declare it, so the server "
                r"drops it(?P<t> — the producer change that adds it delivered no diff \(its todo "
                r"failed\))?$"),
     lambda m: (("العميل بيبعت " if m["how"] == "the client sends" else "تعديل العميل بيضيف ")
                + f"{_names_ar(m['f'])}{_w(m['w'])} بس نوع الطلب عند الخادم{_w(m['pw'])} ما بيعرّفه، "
                "فالخادم بيتجاهله"
                + (" — وتعديل الخادم يلي بيضيفه ما طلّع أي تغيير (خطوته فشلت)" if m["t"] else ""))),
    (re.compile(r"^client calls (?P<m>[A-Z]+) (?P<u>\S+) on base '(?P<b>[^']*)' \((?P<why>[^()]*)\) "
                r"= (?P<svc>.+?), which does not serve it; it is served by (?P<prod>.+?) "
                r"\((?P<pf>[^()]*)\) - call at (?P<cf>\S+)$"),
     lambda m: (f"العميل بينادي {_code(m['m'] + ' ' + m['u'])} على العنوان الأساسي {_code(m['b'])}"
                f"{_w(m['why'])} = *{m['svc']}*، وهي ما بتخدمه؛ يلي بيخدمه هو *{m['prod']}*"
                f"{_w(m['pf'])} — الاستدعاء موجود بـ {_code(m['cf'])}")),
    (re.compile(r"^(?P<part>response|request) server \((?P<pw>[^()]*)\) and client \((?P<cw>[^()]*)\) "
                r"both use (?P<l>.+?); the contract says (?P<cl>.+)$"),
     lambda m: (("الرد" if m["part"] == "response" else "الطلب")
                + f": الخادم{_w(m['pw'])} والعميل{_w(m['cw'])} الاثنين بيستخدموا {_shape_ar(m['l'])}؛ "
                f"العقد بيقول {_shape_ar(m['cl'])}")),
    (re.compile(r"^request server \((?P<pw>[^()]*)\) and client \((?P<cw>[^()]*)\) agree on "
                r"(?P<s>\{[^}]*\}); the contract requires (?P<f>\S+)$"),
     lambda m: (f"الطلب: الخادم{_w(m['pw'])} والعميل{_w(m['cw'])} متفقين على {_code(m['s'])}؛ "
                f"العقد بيطلب {_names_ar(m['f'])}")),
    (re.compile(r"^producer and consumer \((?P<cf>[^()]*)\) both use (?P<a>[A-Z]+ \S+); the contract "
                r"says (?P<b>[A-Z]+ \S+) — the contract is the stale party \(code is consistent\); "
                r"relock it to the built route$"),
     lambda m: (f"الخادم والعميل{_w(m['cf'])} الاثنين بيستخدموا {_code(m['a'])}؛ العقد بيقول "
                f"{_code(m['b'])} — العقد هو القديم (الكود متّسق)، لازم ينقفل من جديد على المسار المبني")),
)


def detail_ar(det: str) -> str:
    """The engine's English detail sentence → Arabic, identifiers verbatim.
    Unknown wording → the raw evidence verbatim as code (never paraphrased)."""
    d = _p2_det(str(det or "").strip()).strip()
    if not d:
        return ""
    for rx, fn in _DET_AR:
        m = rx.match(d)
        if m:
            try:
                return fn(m)
            except Exception as e:  # noqa: BLE001
                _log.debug("drift_i18n.detail_render_failed", error=str(e)[:120])
                break
    return "تفاصيل الفحص: " + _code(d[:220])


def _ar(f: dict) -> tuple:
    k, ep = f.get("k") or "other", _code(f.get("ep") or "")
    pn, cn = f.get("pn") or "الخادم", f.get("cn") or "العميل"
    where = "، ".join(_code(x) for x in f.get("where") or [])
    det = str(f.get("det") or "")
    if k == "dynamic":
        n = f.get("me") or ""
        return (f"*{n}* بيبني مسار الطلب بشكل ديناميكي، فما قدر Squad يتأكد إنه بالضبط {ep}",
                "ما قدر Squad يتأكد إن جزأين النظام بيستخدموا نفس العنوان",
                f"تأكّد يدوياً إن *{n}* بيستخدم {ep} بالضبط")
    if k == "unv_cons":
        hint = (f" — المسار مذكور بـ {where}، بس عن طريق متغيّر أو دالة مساعدة، فما قدر Squad يتتبّع "
                f"طلب فعلي لـ *{pn}*") if where else " — يمكن الطلب ناقص، أو مبني بطريقة ما بيقدر Squad يتتبّعها"
        return (f"تعديل *{cn}* ما فيه ولا استدعاء بيقدر Squad يطابقه مع {ep} على *{pn}*{hint}",
                "ما قدر Squad يتأكد إن هالجزء من النظام فعلاً بيتصل بالجزء التاني لهالشغلة",
                f"بـ *{cn}*" + (f" ({where})" if where else "")
                + f"، تأكّد إنه بيبعت {ep} لـ *{pn}* وبيقرأ الرد المتفق عليه")
    if k == "unv_prod":
        hint = f" — المسار مذكور بـ {where}، بس مش كتسجيل مسار بيقدر Squad يقرأه" if where else ""
        return (f"تعديل *{pn}* ما فيه ولا مسار بيقدر Squad يطابقه مع {ep}{hint}",
                "ما قدر Squad يتأكد إن هالجزء من النظام فعلاً بيقدّم هالشي",
                f"تأكّد إن *{pn}* بيخدم {ep} بالضبط")
    if k in ("wrong_ep_cons", "wrong_ep_prod"):
        got = _code(f["got"]) if f.get("got") else "عنوان مختلف"
        if k == "wrong_ep_cons":
            return (f"*{cn}* بينادي {got}، بس *{pn}* بيخدم {ep}",
                    "جزء من النظام بيطلب الجزء التاني على العنوان الغلط", f"عدّل *{cn}* لينادي {ep}")
        return (f"*{pn}* بيخدم {got}، بس العنوان المتفق عليه (يلي بيناديه *{cn}*) هو {ep}",
                "جزء من النظام بيرد على عنوان غير يلي بيستخدمه الجزء التاني", f"عدّل *{pn}* ليخدم {ep}")
    if k == "field_missing":
        miss = list(f.get("miss") or [])
        return (f"رد *{pn}* على {ep} ناقصه " + (code_list(miss, "ar") if miss else "حقول متفق عليها"),
                "جزء من النظام ما بيرجّع كل المعلومات يلي بيحتاجها الجزء التاني",
                f"ضيف {code_list(miss, 'ar')} لرد *{pn}* على {ep}" if miss
                else f"رجّع الرد المتفق عليه من *{pn}*")
    if k == "field_extra":
        extra, agreed = list(f.get("extra") or []), list(f.get("agreed") or [])
        return (f"*{cn}* بيقرأ " + (code_list(extra, "ar") if extra else "حقول")
                + f" من رد {ep}، بينما *{pn}* ما بيبعتها"
                + (f" (المتفق عليه: {code_list(agreed, 'ar')})" if agreed else ""),
                "جزء من النظام بيتوقّع معلومات الجزء التاني ما بيبعتها",
                f"خلّي *{cn}* يقرأ بس الحقول المتفق عليها"
                + (f" ({code_list(agreed, 'ar')})" if agreed else "") + f"، أو ضيفها لـ *{pn}*")
    if k == "no_producer":
        return (f"ما في ولا تعديل بـ *{pn}* بيخدم {ep} — يعني *{cn}* رح ينادي عنوان مش موجود",
                "جزء من النظام معتمد على شي الجزء التاني لسا ما بيقدّمه",
                f"ضيف {ep} لـ *{pn}* قبل ما تعمل merge لـ *{cn}*")
    if k == "route_not_served":
        return (f"*{cn}* بينادي {ep}، وما في ولا خدمة بتخدمه", "جزء من النظام بيطلب عنوان ما حدا بيرد عليه",
                f"وجّه *{cn}* لعنوان موجود، أو ضيف {ep} لـ *{pn}*")
    if k == "envelope_mismatch":
        return (f"*{pn}* و *{cn}* مختلفين على شكل رد {ep}: {detail_ar(det)}",
                "جزء من النظام بيتوقّع الجواب بشكل غير يلي بيبعته الجزء التاني",
                f"خلّي *{cn}* يقرأ الشكل يلي بيرجّعه *{pn}* (أو رجّع الشكل المتفق عليه)")
    if k == "request_body_mismatch":
        return (f"جسم الطلب يلي بيبعته *{cn}* لـ {ep} مش مطابق لـ *{pn}*: {detail_ar(det)}",
                "جزء من النظام بيبعت معلومات للجزء التاني بشكل ما بيقبله",
                f"ابعت بالضبط الحقول يلي بيطلبها *{pn}* لـ {ep}")
    if k == "wrong_service":
        return (f"*{cn}* بيبعت {ep} للخدمة الغلط: {detail_ar(det)}", "جزء من النظام بيطلب هالشي من المكان الغلط",
                f"وجّه استدعاء *{cn}* لـ {ep} على العنوان الأساسي (base URL) تبع *{pn}*")
    if k in ("stale_detail", "stale"):
        plain = "الجزأين متفقين مع بعض، بس الخطة المتفق عليها صارت قديمة"
        if k == "stale_detail":
            return (f"*{pn}* و *{cn}* متفقين مع بعض، بس العقد تبع {ep} قديم ({detail_ar(det)})", plain,
                    "حدّث العقد ليطابق يلي بيعمله الطرفين (الكود متّسق)")
        got = _code(f["got"]) if f.get("got") else "نفس العنوان"
        return (f"*{pn}* و *{cn}* متفقين مع بعض على {got}، بس العقد لسا بيقول {ep} — العقد قديم", plain,
                f"حدّث العقد لـ {got} (الكود متّسق)")
    if k == "checker_error":
        return (f"الفحص التلقائي لـ {ep} واجه خطأ داخلي", "ما قدر Squad يشغّل الفحص التلقائي لهالرابط",
                f"افحص الطرفين تبع {ep} يدوياً")
    if k == "finalize_divergence":
        d = det.strip()
        return (f"الطرفين بيستخدموا عناوين مختلفة لـ {ep}" + (f" ({_code(d[:160])})" if d else ""),
                "جزأين النظام بيستخدموا عناوين مختلفة", f"خلّي الطرفين يستخدموا {ep} بالضبط")
    if k == "producer_unverifiable":
        return (f"ما قدر Squad يعرف شو المسارات يلي بيخدمها *{pn}*، فـ {ep} مش مؤكَّد",
                "ما قدر Squad يتأكد من هالرابط", f"تأكّد إن *{pn}* بيخدم {ep}")
    reason = f.get("reason") or ""
    return (f"فحص العقد ما نجح لـ {ep}" + (f" ({_code(reason)})" if reason else ""),
            "ما قدر Squad يتأكد من هالرابط", f"افحص الطرفين تبع {ep} يدوياً")


def issue_text(f: dict, lang: str) -> dict:
    """{"tech", "plain", "todo"} of one issue in lang (en fallback)."""
    try:
        tech, plain, todo = (_ar if lang_of(lang) == "ar" else _en)(f or {})
        return {"tech": tech, "plain": plain, "todo": todo}
    except Exception as e:  # noqa: BLE001
        _log.warning("drift_i18n.issue_text_failed", error=str(e)[:160])
        return {"tech": "", "plain": "", "todo": ""}


def impact(method: str, label: str, proven: bool, lang: str, field_names: Optional[list] = None) -> str:
    """Consequence of merging as-is (drift_explain._impact in en)."""
    if lang_of(lang) != "ar":
        return _dx._impact(method, label, proven, field_names)
    may, q = ("رح" if proven else "ممكن"), f"«{label}»"
    if field_names:   # the call goes through, only these fields are absent
        names = list(field_names)
        shown = "، ".join(_code(x) for x in names[:3]) + (f" +{len(names) - 3} كمان" if len(names) > 3 else "")
        return f"{q} رح يرد، بس {shown} {may} تكون ناقصة من الرد — وين ما الصفحة بتستخدمها بتطلع فاضية"
    if method == "GET":
        return f"{may} يفشل تحميل {q}"
    if method in ("POST", "PUT", "PATCH"):
        return f"{may} يفشل الحفظ ({q})"
    if method == "DELETE":
        return f"{may} يفشل الحذف ({q})"
    return f"{may} ما يشتغل {q}"


# ── frames (summary block / step note) ─────────────────────────────────────

FR: dict[str, dict[str, str]] = {
    "en": {
        "step": " (step {n})", "steps1": "step ", "stepsN": "steps ",
        "np_head": "*{i}. {label}* — {what}.",
        "np_neutral": "Not a proven problem — worth a quick check{steps}.",
        "np_impact": "If published as-is, {impact}.",
        "np_todo": "What to do: ask your developer to fix this{steps} before publishing these changes.",
        "t_head": "*{i}. {label}* — `{ep}`",
        "t_between": "• Between: *{pn}*{pstep} serves it ↔ {cons} calls it",
        "t_differs": "• What differs: {tech}.",
        "f_request_missing": "request is missing", "f_request_extra": "request sends unknown",
        "f_response_missing": "response is missing", "f_response_extra": "client reads unknown",
        "t_field": "• Field diff — {lab}: {names}",
        "t_type": "• Field diff — `{field}`: agreed {exp}, sent {got}",
        "s_request": "request body = {x}", "s_response": "response = {x}",
        "t_agreed": "• Agreed: {agreed}", "t_files": "• Files: {files}",
        "t_neutral": "• Not a proven problem — worth a manual check: {todo}.",
        "t_impact": "• If merged as-is: {impact}.",
        "t_todo": "• What to do: {todo}.{dont}", "t_dont": " Don't merge {prs} until then.",
        "h_neutral": "*ℹ️ {title}: {n} cross-service link{s} couldn't be checked automatically — "
                     "not a proven problem*",
        "h_plain": "*⚠️ Before publishing: {n} part(s) of this change don't line up yet*",
        "h_tech": "*⛔ {noun} — fix before merging*",
        "more_in_pr": "…and {n} more in the pull request (the contract check comment lists every one).",
        "neutral_short": "ℹ️ {n} cross-service link{s} couldn't be checked automatically — not a proven problem. "
                         "The contract check comment on the pull request lists {them}.",
        "n_mis1": "1 contract mismatch", "n_misN": "{n} contract mismatches",
        "n_prob1": "1 cross-service contract problem", "n_probN": "{n} cross-service contract problems",
        "note_head": "⚠️ *{step} — needs attention:* this step's change doesn't line up with another "
                     "part of the system yet.",
        "note_plain": "{n}. {label}: {what} — if published as-is, {impact}.",
        "note_tech": "{n}. `{ep}` ({pn}): {techs}.", "note_todo": "   → {todo}.",
        "note_plain_tail": "Please ask your developer to check this before publishing.",
        "note_tech_tail": "⛔ Don't merge {prs} until this is fixed (details in the summary).",
    },
    "ar": {
        "step": " (الخطوة {n})", "steps1": "الخطوة ", "stepsN": "الخطوات ",
        "np_head": "*{i}. {label}* — {what}.",
        "np_neutral": "مش مشكلة مثبتة — بس بتستاهل نظرة سريعة{steps}.",
        "np_impact": "إذا انتشر التعديل هيك، {impact}.",
        "np_todo": "شو لازم تعمل: اطلب من المطوّر يصلّح هالشي{steps} قبل ما تنشر هالتعديلات.",
        "t_head": "*{i}. {label}* — `{ep}`",
        "t_between": "• بين: *{pn}*{pstep} بيخدمه ↔ {cons} بيناديه",
        "t_differs": "• شو المختلف: {tech}.",
        "f_request_missing": "الطلب ناقصه", "f_request_extra": "الطلب بيبعت حقول مش معروفة",
        "f_response_missing": "الرد ناقصه", "f_response_extra": "العميل بيقرأ حقول مش معروفة",
        "t_field": "• فرق بالحقول — {lab}: {names}",
        "t_type": "• فرق بالحقول — `{field}`: المتفق عليه `{exp}`، والمبعوث `{got}`",
        "s_request": "جسم الطلب = `{x}`", "s_response": "الرد = `{x}`",
        "t_agreed": "• المتفق عليه: {agreed}", "t_files": "• الملفات: {files}",
        "t_neutral": "• مش مشكلة مثبتة — بتستاهل فحص يدوي: {todo}.",
        "t_impact": "• إذا اندمج هيك: {impact}.",
        "t_todo": "• شو لازم تعمل: {todo}.{dont}", "t_dont": " لا تدمج {prs} لحتى يخلص هالشي.",
        "h_neutral": "*ℹ️ {title}: {n} من الروابط بين الخدمات ما قدر Squad يفحصها تلقائياً — "
                     "مش مشكلة مثبتة*",
        "h_plain": "*⚠️ قبل النشر: في {n} جزء من هالتعديل لسا مش متوافق مع الباقي*",
        "h_tech": "*⛔ {noun} — صلّحها قبل الدمج*",
        "more_in_pr": "…و{n} كمان بطلب الدمج (تعليق فحص العقود فيه القائمة كاملة).",
        "neutral_short": "ℹ️ في {n} من الروابط بين الخدمات ما قدر Squad يفحصها تلقائياً — مش مشكلة مثبتة. "
                         "تعليق فحص العقود على طلب الدمج فيه التفاصيل.",
        "n_mis1": "تعارض واحد بالعقود", "n_misN": "تعارضات بالعقود ({n})",
        "n_prob1": "مشكلة واحدة بعقد بين الخدمات", "n_probN": "مشاكل بعقود بين الخدمات ({n})",
        "note_head": "⚠️ *{step} — بدها انتباه:* تعديل هالخطوة لسا مش متوافق مع جزء تاني من النظام.",
        "note_plain": "{n}. *{label}*: {what} — إذا انتشر التعديل هيك، {impact}.",
        "note_tech": "{n}. `{ep}` (*{pn}*): {techs}.", "note_todo": "   ← {todo}.",
        "note_plain_tail": "رجاءً اطلب من المطوّر يفحص هالشي قبل النشر.",
        "note_tech_tail": "⛔ لا تعمل merge لـ {prs} لحتى ينصلح هالشي (التفاصيل بالملخّص).",
    },
}
_FIELD_KEYS = ("request_missing", "request_extra", "response_missing", "response_extra")


def noun(items: list, lang: str) -> str:
    F = FR[lang_of(lang)]
    n = len(items or [])
    proven = bool(items) and all(i.get("kind") == "mismatch" for i in items)
    if proven:
        return F["n_mis1"] if n == 1 else F["n_misN"].format(n=n)
    return F["n_prob1"] if n == 1 else F["n_probN"].format(n=n)


def _texts(item: dict, lang: str) -> list[dict]:
    out = []
    for iss in item.get("issues") or []:
        f = iss.get("facts") if isinstance(iss, dict) else None
        if isinstance(f, dict) and f.get("k"):
            out.append(issue_text(f, lang))
        elif lang == "en":
            out.append({k: str((iss or {}).get(k) or "") for k in ("tech", "plain", "todo")})
        else:   # no structured facts → the generic sentence, never the English text
            out.append(issue_text({"k": "other", "reason": (iss or {}).get("reason") or "",
                                   "ep": item.get("endpoint") or ""}, lang))
    return out


def _impact_of(item: dict, lang: str) -> str:
    if lang == "en":
        return str(item.get("impact") or "")
    return impact(str(item.get("method") or ""), str(item.get("label") or ""),
                  item.get("kind") == "mismatch", lang, item.get("field_only") or None)


def _steps(sides: list, lang: str) -> str:
    s = sorted({x["step"] for x in sides if isinstance(x.get("step"), int)})
    if not s:
        return ""
    F = FR[lang]
    return (F["steps1"] if len(s) == 1 else F["stepsN"]) + _comma(lang).join(str(n) for n in s)


def _side_step(side: dict, lang: str) -> str:
    return FR[lang]["step"].format(n=side["step"]) if side.get("step") else ""


def render_item(i: int, item: dict, *, level: str, pr_by_project: dict, lang: str = "en") -> list[str]:
    """drift_explain.render_item in lang (en: identical lines)."""
    lang = lang_of(lang)
    F, sep, comma = FR[lang], _sep(lang), _comma(lang)
    prod, conss = item["producer"], item["consumers"]
    texts = _texts(item, lang)
    neutral = item.get("kind") != "mismatch"
    if level == "non_technical":
        what = sep.join(_dx._uniq(t["plain"] for t in texts))
        steps = _steps([prod] + conss, lang)
        st = f" ({steps})" if steps else ""
        head = F["np_head"].format(i=i, label=item["label"], what=what)
        if neutral:
            return [head, F["np_neutral"].format(steps=st), ""]
        return [head, F["np_impact"].format(impact=_impact_of(item, lang)), F["np_todo"].format(steps=st), ""]
    cons_names = comma.join(f"*{c['name']}*" + _side_step(c, lang) for c in conss)
    lines = [F["t_head"].format(i=i, label=item["label"], ep=item["endpoint"]),
             F["t_between"].format(pn=prod["name"], pstep=_side_step(prod, lang), cons=cons_names)]
    lines += [F["t_differs"].format(tech=t["tech"]) for t in texts]
    fd = item.get("fields") or {}
    for key in _FIELD_KEYS:
        if fd.get(key):
            lines.append(F["t_field"].format(lab=F["f_" + key], names=code_list(list(fd[key]), lang)))
    for tm in fd.get("type_mismatch") or []:
        if isinstance(tm, dict):
            lines.append(F["t_type"].format(field=tm.get("field"), exp=tm.get("expected"), got=tm.get("got")))
    shp = item.get("shape") or {}
    agreed = sep.join(x for x in (F["s_request"].format(x=shp["request"]) if shp.get("request") else "",
                                  F["s_response"].format(x=shp["response"]) if shp.get("response") else "")
                      if x)
    if agreed:
        lines.append(F["t_agreed"].format(agreed=agreed))
    files = [(f"*{s['name']}*" if lang == "ar" else s["name"]) + " — " + comma.join(_code(x) for x in s["files"][:3])
             for s in [prod] + conss if s.get("files")]
    if files and not (neutral and _dx.one_post_on()):   # the manual-check line names them
        lines.append(F["t_files"].format(files=sep.join(files)))
    todo = sep.join(_dx._uniq(t.get("todo") for t in texts))
    if neutral:
        return lines + [F["t_neutral"].format(todo=todo), ""]
    lines.append(F["t_impact"].format(impact=_impact_of(item, lang)))
    prs = _dx._prs_for(item, pr_by_project)
    dont = F["t_dont"].format(prs=" / ".join(_dx._pr_link(u) for u in prs)) if prs else ""
    return lines + [F["t_todo"].format(todo=todo, dont=dont), ""]


def summary_block(ctx: Optional[dict]) -> list[str]:
    """drift_explain.summary_block in ctx["lang"]; non-English → pre-localized.
    not-proven («couldn't check») items are ONE line pointing at the PR comment."""
    try:
        if ctx and ctx.get("explain") and ctx.get("items"):
            neutral, proven = _dx.split_neutral(ctx["items"])
            if neutral:
                req = str(ctx.get("lang") or "en")
                lang = "en" if ctx.get("ar_templates_off") else lang_of(req)
                F, n = FR[lang], len(neutral)
                note = F.get("neutral_short", FR["en"]["neutral_short"]).format(
                    n=n, s="s" if n != 1 else "", them="them" if n != 1 else "it")
                if proven:
                    return _summary_block({**ctx, "items": proven, "_tail_note": note})
                out = [note]
                if req[:2] != "en":
                    s, e = (_cs.SLOT_START, _cs.SLOT_END) if lang == "en" and _cs.wants(req) else (_pl.START, _pl.END)
                    out[0] = s + out[0] + e
                return out
    except Exception as e:  # noqa: BLE001
        _log.warning("drift_i18n.short_failed", error=str(e)[:200])
    return _summary_block(ctx)


def _summary_block(ctx: Optional[dict]) -> list[str]:
    try:
        if not ctx or not ctx.get("explain") or not ctx.get("items"):
            return []
        req = str(ctx.get("lang") or "en")
        lang = "en" if ctx.get("ar_templates_off") else lang_of(req)   # one dialect
        F, items, level = FR[lang], ctx["items"], ctx.get("level") or "technical"
        if _dx._neutral_only(items):
            n = len(items)
            title = _v3.NEUTRAL_TITLE_AR if lang == "ar" else _v3.NEUTRAL_TITLE
            head = F["h_neutral"].format(title=title, n=n, s="s" if n != 1 else "")
        elif level == "non_technical":
            head = F["h_plain"].format(n=len(items))
        else:
            nn = noun(items, lang)
            head = F["h_tech"].format(noun=nn[:1].upper() + nn[1:])
        out = [head]
        shown, more = _dx.card_items(items)   # top 3 + "N more in the PR"
        for n, it in enumerate(shown, 1):
            out += render_item(n, it, level=level, pr_by_project=ctx.get("pr_by_project") or {}, lang=lang)
        if more:
            out.append(F.get("more_in_pr", FR["en"]["more_in_pr"]).format(n=more))
        if ctx.get("_tail_note"):
            out.append(ctx["_tail_note"])
        if req[:2] != "en":   # no templates for this reader (tr, de…) → ONE slot, localized once
            s, e = (_cs.SLOT_START, _cs.SLOT_END) if lang == "en" and _cs.wants(req) else (_pl.START, _pl.END)
            out[0], out[-1] = s + out[0], out[-1] + e
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("drift_i18n.summary_failed", error=str(e)[:200])
        return _dx.summary_block({**ctx, "lang": ""}) if isinstance(ctx, dict) else []


def todo_note(items: list, todo_id: str, *, idx: int, total: int, level: str,
              pr_by_project: dict, lang: str) -> str:
    """drift_explain.render_todo_note in lang; non-English → pre-localized."""
    try:
        mine = [it for it in _dx._actionable(items) if todo_id in (it.get("blamed_todo_ids") or [])]
        if not mine:
            return ""
        from v2 import todo_messages as _tm  # noqa: PLC0415
        lg = lang_of(lang)
        F, sep = FR[lg], _sep(lg)
        plain = level == "non_technical"
        lines = [F["note_head"].format(step=_tm.step_label(idx, total, lg))]
        prs: list[str] = []
        for n, it in enumerate(mine, 1):
            texts = _texts(it, lg)
            if plain:
                lines.append(F["note_plain"].format(n=n, label=it["label"], impact=_impact_of(it, lg),
                                                    what=sep.join(_dx._uniq(t["plain"] for t in texts))))
            else:
                lines.append(F["note_tech"].format(n=n, ep=it["endpoint"], pn=it["producer"]["name"],
                                                   techs=sep.join(_dx._uniq(t["tech"] for t in texts))))
                todo = sep.join(_dx._uniq(t.get("todo") for t in texts))
                if todo:
                    lines.append(F["note_todo"].format(todo=todo))
            prs += [u for u in _dx._prs_for(it, pr_by_project) if u not in prs]
        if plain:
            lines.append(F["note_plain_tail"])
        elif prs:
            lines.append(F["note_tech_tail"].format(prs=" / ".join(_dx._pr_link(u) for u in prs)))
        return _wrap("\n".join(lines), lang)
    except Exception as e:  # noqa: BLE001
        _log.warning("drift_i18n.todo_note_failed", error=str(e)[:200])
        return ""


# ── merge-time alert (merge_guard) ─────────────────────────────────────────

_GENERIC_AR = {"impact": "ممكن تفشل الميزة بين الخدمتين", "todo": "وفّق الطرفين مع العقد المتفق عليه",
               "label": "عقد بين الخدمات"}


def compact_extra(item: dict) -> dict:
    """What merge_guard._compact persists so the alert can be re-rendered in
    the reader's language at merge time (structured, no prose)."""
    iss = [i for i in (item or {}).get("issues") or [] if isinstance(i, dict)]
    return {"method": (item or {}).get("method") or "", "contract_id": (item or {}).get("contract_id") or "",
            "facts": [i["facts"] for i in iss if isinstance(i.get("facts"), dict) and i["facts"].get("k")]}


def localize_plan(p: dict, lang: str) -> dict:
    """merge_guard plan with each RED item's tech / todo / impact rendered in
    lang from its persisted facts. Returns a COPY; p unchanged when the flag
    is off. ar: endpoints in code spans, no English prose (legacy items with
    no facts get the generic Arabic wording)."""
    try:
        if not isinstance(p, dict) or not p.get("red"):
            return p
        lg = lang_of(lang)
        sep = _sep(lg)
        red = []
        for it in p["red"]:
            it = dict(it or {})
            fs = [f for f in it.get("facts") or [] if isinstance(f, dict) and f.get("k")]
            if fs:
                txt = [issue_text(f, lg) for f in fs]
                it["tech"] = sep.join(_dx._uniq(t["tech"] for t in txt))
                it["todo"] = sep.join(_dx._uniq(t["todo"] for t in txt))
            elif lg != "en":
                it["tech"], it["todo"] = "", _GENERIC_AR["todo"]
            if lg != "en":
                it["impact"] = (impact(str(it.get("method") or ""), str(it.get("label") or ""), True, lg,
                                       it.get("field_only") or None)
                                if it.get("method") and it.get("label") else _GENERIC_AR["impact"])
                it["endpoint"] = _code(it["endpoint"]) if it.get("endpoint") else ""
                if not it["endpoint"] and it.get("label") == "cross-service contract":
                    it["label"] = _GENERIC_AR["label"]
            red.append(it)
        return {**p, "red": red}
    except Exception as e:  # noqa: BLE001
        _log.warning("drift_i18n.localize_plan_failed", error=str(e)[:200])
        return p


__all__ = ["FR", "SUPPORTED", "code_list", "compact_extra", "detail_ar", "enabled", "facts",
           "impact", "issue_text", "lang_of", "localize_plan", "noun", "render_item", "session_lang",
           "summary_block", "todo_note"]
