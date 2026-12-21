"""Owner chat for external services + the ONE question before planning (sq-external, 2026-11-22).

Typed in any channel (chat/router, exact phrases - rules, no LLM, whatever the router mode):
  «ضيف خدمة خارجية اسمها مدار (Orbit)، هي محرك التمارين والاختبارات، التوثيق https://…/openapi.json»
  "add external service Orbit - the practice/test engine, docs https://…/openapi.json"
      -> owner / admin only: the record is created or merged into the one Squad found in the code; the reply
         says what Squad already knows from the code and the only things still missing.
  «شو الخدمات الخارجية؟» / "list external services"            -> anyone in the workspace: the list.
  «شيل الخدمة الخارجية مدار» / "remove external service Orbit"   -> owner / admin: dismissed (not external).
A secret pasted in chat is NEVER stored: it is cut out and the reply says to keep it in the server setting.

Before planning (spec_orchestrator, after the extend-or-new question): a request that names a service Squad found
in the code but nobody described yet (status candidate, never asked) gets ONE plain question (kind
external_service). The answer is stored as the owner's description («كمّل» / "continue" = go on with what the code
shows), the record becomes confirmed, and the request proceeds with the answer attached. Never asked twice.
"""
from __future__ import annotations

import asyncio
import re
import time
from typing import Any, Optional

from observability.logging import get_logger
from v2.external_services import enabled
from v2.external_services import registry as _reg

_log = get_logger("squadcode.external_services")

KIND = "external_service"
ANSWER_MARK = "[external service answered]"
_EXT_AR = r"(?:ال)?خدم(?:ة|ه|ات)\s+(?:ال)?خارجي(?:ة|ه)|(?:ال)?خدم(?:ة|ه)\s+(?:من\s+)?(?:برّ?ا|بره|برة)"
_ADD_AR = re.compile(r"(?:ضيّ?ف|ضيف|أضف|اضف|أضيف|اضيف|سجّ?ل|سجل|عرّ?ف|زيد|حط|حطّ)\S*\s+(?:لي\s+|إلي\s+)?(?:" + _EXT_AR + r")")
_HAS_AR = re.compile(r"(?:في|فيه|عندي|عنا|عندنا)\s+(?:" + _EXT_AR + r")\s+(?:اسمها|اسمه|اسمو|إسمها|بتسمى|بيسمى)")
_LIST_AR = re.compile(r"^\s*(?:شو|ايش|إيش|وين|اعرض|ورجيني|فرجيني)?\s*(?:هي\s+)?(?:ال)?خدمات\s+(?:ال)?خارجي(?:ة|ه)\s*[؟?]*\s*$"
                      r"|(?:شو|ايش|إيش)\s+(?:هي\s+)?(?:ال)?خدمات\s+(?:ال)?خارجي(?:ة|ه)")
_RM_AR = re.compile(r"(?:شيل|احذف|إحذف|امسح|الغ[يِ]?|ألغ[يِ]?)\S*\s+(?:" + _EXT_AR + r")\s+(\S+)")
_ADD_EN = re.compile(r"\b(?:add|register|record)\s+(?:an?\s+|the\s+)?external\s+(?:service|api|dependency|system)\b",
                     re.I)
_HAS_EN = re.compile(r"\bthere(?:'s| is)\s+an?\s+external\s+(?:service|api)\s+(?:called|named)\b", re.I)
_LIST_EN = re.compile(r"\b(?:list|show)\s+(?:the\s+)?external\s+services\b|\bwhat\s+external\s+services\b", re.I)
_RM_EN = re.compile(r"\b(?:remove|delete|drop)\s+(?:the\s+)?external\s+(?:service|api)\s+(\S+)", re.I)
_NAME = re.compile(r"(?:اسمها|اسمه|اسمو|إسمها|إسمه|بتسمى|بيسمى|called|named|name(?:d)?\s*[:=]?)\s*[«\"']?"
                   r"([^\s«»\"'،,.:؛;()]+)", re.I)
_PAREN = re.compile(r"\(([^()]{1,40})\)")
_OR_ALIAS = re.compile(r"(?:أو|او|aka|a\.k\.a\.?|يعني|or)\s+[«\"']?([A-Za-z\u0600-\u06FF][\w\u0600-\u06FF-]{1,30})", re.I)
_URL = re.compile(r"https?://[^\s<>«»\"')]+", re.I)
_SPEC_URL = re.compile(r"openapi|swagger|/docs\b|api-docs|\.ya?ml\b|\.json\b|redoc", re.I)
_HDR = re.compile(r"\b(X-[A-Za-z0-9-]{2,40}|Authorization|Api-Key|api-key)\b")
_BEARER = re.compile(r"\bbearer\b|بيرر", re.I)
_SECRET_VAL = re.compile(r"(?:(?:key|token|secret|password|مفتاح|المفتاح|توكن|كلمة\s*السر|باسورد)\s*[:=]?\s*)"
                         r"([A-Za-z0-9_\-./+]{12,})|\b((?=[A-Za-z0-9_\-]*\d)(?=[A-Za-z0-9_\-]*[A-Za-z])"
                         r"[A-Za-z0-9_\-]{24,})\b", re.I)
_SANDBOX = re.compile(r"sandbox|staging|test|تجريب|ستيجنغ", re.I)
_CONTINUE = re.compile(r"^\s*(?:كمّ?ل|كمل|كملي|يلا|تمام|ما\s*بعرف|مش\s*عارف|continue|go\s*on|skip|proceed|ok|okay)\W*$",
                       re.I)
_NOT_EXT = re.compile(r"^\s*(?:لا|لأ|مش|no|not)\b.*(?:خارجي|external|مش\s*خدمة|not\s*a\s*service)", re.I)
_YES_ALIAS = re.compile(r"(?:نفس|اي|إي|ايه|إيه|أيوه|ايوا|نعم|yes|same)", re.I)
_NO_ALIAS = re.compile(r"(?:\bلا\b|مش\s+نفس|غير|\bno\b|different|not\s+the\s+same)", re.I)


def _ar(lang: str, text: str = "") -> bool:
    return str(lang or "").startswith("ar") or bool(re.search(r"[\u0600-\u06FF]", text or ""))


def _t(en: str, ar: str, lang: str, text: str = "") -> str:
    return ar if _ar(lang, text) else en


def strip_secrets(text: str) -> tuple:
    """PURE. (text without anything that looks like a secret value, True when something was cut)."""
    cut = False

    def _sub(m: re.Match) -> str:
        nonlocal cut
        val = m.group(1) or m.group(2) or ""
        if val.lower().startswith(("http", "x-")) or _URL.match(val):
            return m.group(0)
        cut = True
        return m.group(0).replace(val, "[secret removed]")
    return _SECRET_VAL.sub(_sub, str(text or "")), cut


def parse(text: str) -> Optional[dict]:
    """PURE. {'op': 'add'|'list'|'remove', ...} | None (not ours)."""
    s = str(text or "").strip()
    if not s or s.startswith("/") or len(s) > 2000:
        return None
    src = _source_parse(s)
    if src:
        return src
    m = _RM_AR.search(s) or _RM_EN.search(s)
    if m:
        return {"op": "remove", "name": m.group(1).strip("«»\"'،,.؟?")}
    if (_LIST_AR.search(s) or _LIST_EN.search(s)) and not (_ADD_AR.search(s) or _ADD_EN.search(s)):
        return {"op": "list"}
    if not (_ADD_AR.search(s) or _HAS_AR.search(s) or _ADD_EN.search(s) or _HAS_EN.search(s)):
        return None
    clean, cut = strip_secrets(s)
    nm = _NAME.search(clean)
    if nm is None:      # "add external service Orbit - …" / «ضيف خدمة خارجية مدار، …»: the word right after
        am = _ADD_EN.search(clean) or _ADD_AR.search(clean)
        nm = re.compile(r"\s*[«\"']?([^\s«»\"'،,.:؛;()\-–—]+)").match(clean, am.end()) if am else None
        if nm and re.fullmatch(r"(?:هي|هو|اللي|which|that|is|for|to|-)", nm.group(1), re.I):
            nm = None
    name = nm.group(1).strip() if nm else ""
    aliases = []
    tail = clean[nm.end():] if nm else clean
    head = tail[:80]
    for pm in _PAREN.finditer(head):
        aliases += [a.strip() for a in re.split(r"[,،/]| أو | or ", pm.group(1)) if a.strip()]
    for am in _OR_ALIAS.finditer(head):
        aliases.append(am.group(1))
    urls = [u.rstrip(".,،") for u in _URL.findall(clean)]
    gh = [u for u in urls if _GITHUB.search(u)]   # sq-external2: a github.com link is its SOURCE repo, not its address
    urls = [u for u in urls if u not in gh]
    openapi = next((u for u in urls if _SPEC_URL.search(u)), "")
    sandbox = next((u for u in urls if u != openapi and _SANDBOX.search(u)), "")
    base = next((u for u in urls if u not in (openapi, sandbox)), "")
    hdr = next((h for h in _HDR.findall(clean) if h.lower() != "authorization"), "")
    if not hdr and _BEARER.search(clean):
        hdr = "Authorization: Bearer"
    what = tail
    for u in urls + gh:
        what = what.replace(u, "")
    what = _PAREN.sub("", what) if aliases else what
    what = re.sub(r"^[\s،,.:\-–—]+|[\s،,.:\-–—]+$", "", re.sub(r"\s+", " ", what))[:400]
    return {"op": "add", "name": name, "aliases": [a for a in dict.fromkeys(aliases) if a and a != name][:4],
            "what": what, "openapi_url": openapi, "base_url": base, "sandbox_url": sandbox, "header": hdr,
            "secret_cut": cut, "source_repo": _src_repo(gh[0]) if gh else ""}


_GITHUB = re.compile(r"^https?://(?:www\.)?github\.com/[^/\s]+/[^/\s]+", re.I)


def _src_repo(url: str) -> str:
    from v2.external_services import source_repo as _src  # noqa: PLC0415
    return _src.repo_of(url)


def _source_parse(s: str) -> Optional[dict]:
    """«الخدمة X كودها بـ <github link>»."""
    try:
        from v2.external_services import source_repo as _src  # noqa: PLC0415
        return _src.parse(s)
    except Exception as e:  # noqa: BLE001
        _log.debug("external_source_parse_failed", error=str(e)[:120])
        return None


# ── replies ───────────────────────────────────────────────────────────────────

def known_line(rec: dict, lang: str) -> str:
    """PURE. What Squad already knows about it from the code, one plain paragraph."""
    d = rec.get("discovered") or {}
    ar = _ar(lang)
    parts = []
    users = sorted({u["repo"] for u in d.get("used_by") or []})
    if users:
        f = (d.get("used_by") or [{}])[0].get("file") or ""
        parts.append((f"{' و'.join(users)} بيحكي معها" if ar else f"{', '.join(users)} calls it")
                     + (f" ({f})" if f else ""))
    prox = sorted({m["repo"] for m in d.get("mentions") or []} - set(users))
    if prox:
        parts.append(f"{' و'.join(prox)} بيوصلها عن طريقه" if ar else f"{', '.join(prox)} reaches it through that")
    keys = list(dict.fromkeys(s["key"] for s in d.get("settings") or [] if s.get("key")))
    if keys:
        main = next((k for k in keys if not k.isupper()), keys[0])
        env = next((k for k in keys if k.isupper() and k != main and k.endswith(main.upper())), "")
        tail = (f" (بالسيرفر {env})" if ar else f" (env {env})") if env else ""
        parts.append((f"الرابط بإعداد {main}" if ar else f"its address is in the setting {main}") + tail)
    hdr = (d.get("auth") or {}).get("header") or ""
    sec = next((s["key"] for s in reversed(d.get("secrets") or [])), "")
    if hdr:
        parts.append((f"المفتاح بينبعت بالهيدر {hdr}" if ar else f"the key goes in the {hdr} header")
                     + (f" (إعداد {sec})" if ar and sec else f" (setting {sec})" if sec else ""))
    n = len(d.get("paths") or [])
    if n:
        parts.append(f"و{n} {'مسارات' if 3 <= n <= 10 else 'مسار'} API مستعملة" if ar else f"{n} API paths in use")
    if not parts:
        return ""
    return ("من الكود لقيت: " if ar else "From the code: ") + ("، ".join(parts) if ar else "; ".join(parts)) + "."


def missing_line(rec: dict, lang: str) -> str:
    o = rec.get("owner") or {}
    d = rec.get("discovered") or {}
    ar = _ar(lang)
    miss = []
    if not o.get("openapi_url"):
        miss.append("رابط توثيق الـAPI (OpenAPI/Swagger) إذا موجود" if ar else "an API docs link (OpenAPI / Swagger) "
                    "if there is one")
    if not o.get("sandbox_url"):
        miss.append("رابط تجريبي (sandbox) إذا بدك فحص الرحلة يجرّبها" if ar else "a sandbox URL if you want the "
                    "journey check to try it")
    if not d.get("settings") and not o.get("base_url"):
        miss.append("وين محطوط رابطها (اسم الإعداد)" if ar else "which setting holds its address")
    if not miss:
        return ""
    return ("ناقصني بس (اختياري): " if ar else "Only missing (optional): ") + ("، ".join(miss) if ar else "; ".join(miss)) + "."


def _name(rec: dict) -> str:
    ns = _reg.names_of(rec)
    return ns[0] + (f" ({', '.join(ns[1:3])})" if len(ns) > 1 else "")


def _short(tenant_id: str = "") -> bool:
    """owner-chat-minimal (owner 2026-11-22): owner chat lines are ONE short line / ONE short question; what Squad
    found in the code stays in the workspace's external-services doc (registry), never in the chat."""
    from v2 import owner_minimal as _om  # noqa: PLC0415
    return _om.enabled(tenant_id)


def added_reply(rec: dict, lang: str, secret_cut: bool = False, *, short: Optional[bool] = None) -> str:
    ar = _ar(lang)
    if short if short is not None else _short():
        line = f"✅ سجّلت «{_name(rec)}» كخدمة خارجية." if ar else f"✅ Saved «{_name(rec)}» as an external service."
        if secret_cut:
            line += " 🔒 ما خزّنت المفتاح." if ar else " 🔒 The key you sent was not stored."
        return line
    lines = [f"✅ سجّلت «{_name(rec)}» كخدمة خارجية." if ar else f"✅ Saved «{_name(rec)}» as an external service."]
    k = known_line(rec, lang)
    if k:
        lines.append(k)
    lines.append("من هلّق كل خطة أو طلب بيلمسها رح يعرف شو هي وكيف نحكي معها، وفحص العقود ما رح يعتبر نداءاتها "
                 "غلط." if ar else "From now on every plan that touches it knows what it is and how to call it, and "
                 "the contract check no longer flags its calls.")
    m = missing_line(rec, lang)
    if m:
        lines.append(m)
    if secret_cut:
        lines.append("🔒 ما خزّنت المفتاح اللي بعتّه — خلّيه بإعدادات السيرفر، أنا بس بحتاج اسم الإعداد." if ar else
                     "🔒 I did not store the key you sent — keep it in the server settings; I only need the setting's "
                     "name.")
    return "\n".join(lines)


def list_reply(doc: dict, lang: str, *, short: Optional[bool] = None) -> str:
    recs = _reg.live(doc)
    ar = _ar(lang)
    if (short if short is not None else _short()) and recs:
        names = ("، " if ar else ", ").join(("✅ " if r.get("status") == "confirmed" else "🔎 ") + _name(r)
                                            for r in recs[:12])
        return (f"الخدمات الخارجية: {names}" if ar else f"External services: {names}")
    if not recs:
        return ("ما في خدمات خارجية معروفة لهلّق. لتضيف وحدة اكتب: «ضيف خدمة خارجية اسمها … هي …»" if ar else
                "No external services known yet. To add one: \"add external service <name> - <what it does>\"")
    rows = []
    for r in recs[:20]:
        st = ("✅" if r.get("status") == "confirmed" else "🔎")
        what = _reg._what(r)
        rows.append(f"{st} {_name(r)}" + (f" — {what[:90]}" if what else ""))
    foot = ("✅ = أكّدتها أنت، 🔎 = لقيتها بالكود. لتوصف وحدة: «ضيف خدمة خارجية اسمها … هي …»؛ لتشيل وحدة: "
            "«شيل الخدمة الخارجية …»" if ar else "✅ = confirmed by you, 🔎 = found in the code. Describe one: \"add "
            "external service <name> - …\"; remove one: \"remove external service <name>\"")
    return ("الخدمات الخارجية اللي بيحكي معها كودك:\n" if ar else "External services your code talks to:\n") \
        + "\n".join(rows) + "\n" + foot


def handle(tenant_id: str, user: Optional[dict], text: str, lang: str = "", *, is_owner=None) -> Optional[str]:
    """Sync core of the typed intake (tests call it directly). None = not ours."""
    req = parse(text)
    if not req or not enabled(tenant_id):
        return None
    lang = lang or ("ar" if _ar("", text) else "en")
    doc = _reg.load(tenant_id, fresh=True)
    if req["op"] == "list":
        if not doc.get("services"):
            doc = _reg.refresh(tenant_id) or doc
        return list_reply(doc, lang, short=_short(tenant_id))
    own = is_owner if is_owner is not None else __import__("v2.repro_setting", fromlist=["_"]).is_owner
    if not own(tenant_id, user):
        return _t("Only the workspace owner can change the external services list.",
                  "بس صاحب المساحة بيقدر يغيّر قائمة الخدمات الخارجية.", lang, text)
    by = str((user or {}).get("id") or "")
    if req["op"] == "source":
        from v2.external_services import source_repo as _src  # noqa: PLC0415
        if not _src.enabled(tenant_id):
            return None
        _audit(tenant_id, user, "source_repo", {"name": req.get("name"), "repo": req.get("repo")})
        return _src.handle(tenant_id, user, req, lang)
    if req["op"] == "remove":
        doc, rec = _reg.dismiss(doc, req["name"])
        if rec is None:
            return _t(f"I don't know an external service called «{req['name']}».",
                      f"ما بعرف خدمة خارجية اسمها «{req['name']}».", lang, text)
        _reg.save(tenant_id, "", doc)
        _audit(tenant_id, user, "dismiss", {"name": rec.get("name")})
        return _t(f"OK — «{_name(rec)}» is no longer treated as an external service.",
                  f"تمام — «{_name(rec)}» ما عاد تنحسب خدمة خارجية.", lang, text)
    if not req.get("name"):
        return _t("What's the service called? e.g. \"add external service Orbit - the practice/test engine\"",
                  "شو اسم الخدمة؟ مثلاً: «ضيف خدمة خارجية اسمها مدار، هي محرك التمارين والاختبارات»", lang, text)
    fields = {k: req.get(k) for k in ("what", "openapi_url", "base_url", "sandbox_url", "header", "aliases")}
    fields["notes"] = ""
    doc = _reg.upsert_owner(doc, req["name"], fields, by=by)
    _reg.save(tenant_id, "", doc)
    rec = _reg.find(doc, req["name"]) or {}
    if req.get("source_repo"):   # sq-external2: «ضيف خدمة خارجية اسمها X … كودها github.com/o/r» -> link it too
        from v2.external_services import source_repo as _src  # noqa: PLC0415
        if _src.enabled(tenant_id):
            line = _src.handle(tenant_id, user, {"op": "source", "name": rec.get("name") or req["name"],
                                                 "repo": req["source_repo"]}, lang)
            return added_reply(_reg.find(_reg.load(tenant_id, fresh=True), req["name"]) or rec, lang,
                               bool(req.get("secret_cut")), short=_short(tenant_id)) + "\n" + line
    _audit(tenant_id, user, "upsert", {"name": rec.get("name"), "has_openapi": bool(req.get("openapi_url")),
                                       "secret_cut": bool(req.get("secret_cut"))})
    return added_reply(rec, lang, bool(req.get("secret_cut")), short=_short(tenant_id))


def _audit(tenant_id: str, user: Optional[dict], what: str, details: dict) -> None:
    try:
        from security import audit  # noqa: PLC0415
        uid = str((user or {}).get("id") or "unknown")
        audit.record(f"tenant.external_service.{what}", tenant_id=tenant_id, actor=uid, actor_name=uid,
                     target=tenant_id, channel="chat", details=details)
    except Exception as e:  # noqa: BLE001
        _log.debug("external_audit_failed", error=str(e)[:120])


def is_phrase(text: str) -> bool:
    return parse(text) is not None


async def maybe_typed(*, tenant_id: str, phone: str, channel: str, text: str) -> Optional[str]:
    """chat/router hook. None = not ours."""
    try:
        if not is_phrase(text) or not enabled(tenant_id):
            return None
        from chat import pending  # noqa: PLC0415
        user = pending.resolve_user(tenant_id, phone, channel)
        if not user:
            return None
        log_op = (parse(text) or {}).get("op")
        _log.info("chat_intent", tenant_id=tenant_id, channel=channel, decision=f"external_service_{log_op}")
        return await asyncio.to_thread(handle, tenant_id, user, text)
    except Exception as e:  # noqa: BLE001
        _log.warning("external_intake_failed", error=str(e)[:200])
        return None


# ── the ONE question before planning ─────────────────────────────────────────

def to_ask(doc: dict, text: str) -> Optional[dict]:
    """PURE. The service this request names that Squad found in the code but nobody described or was asked."""
    if ANSWER_MARK in str(text or ""):
        return None
    for r in _reg.mentioned(doc, text):
        if r.get("status") == "candidate" and not r.get("asked_at") and r.get("discovered"):
            return r
    return None


def question(rec: dict, lang: str = "en", *, short: Optional[bool] = None, doc: Optional[dict] = None) -> str:
    ar = _ar(lang)
    d = dict(rec.get("discovered") or {})
    d["maybe_aliases"] = [a for a in d.get("maybe_aliases") or [] if not _reg.find_other(rec, a, doc)]
    name = _name(rec)
    if short if short is not None else _short():   # ONE short question, ≤ 2 lines
        alias = (d.get("maybe_aliases") or [""])[0]
        if ar:
            q = f"لقيت بالكود خدمة اسمها «{name}». شو هي باختصار؟" + (f" و«{alias}» نفس الخدمة؟" if alias else "")
            return q + "\nأو اكتب «كمّل»."
        q = f"The code talks to a service called «{name}». What is it, in a line?" + (
            f" Is «{alias}» the same service?" if alias else "")
        return q + "\nOr reply \"continue\"."
    k = known_line(rec, lang)
    alias = (d.get("maybe_aliases") or [""])[0]
    lines = [(f"قبل ما أبلّش: لقيت بالكود خدمة اسمها «{name}». هي مش من مشاريعك هون، فما بقدر شوف كودها."
              if ar else f"Before I start: the code talks to a service called «{name}». It isn't one of your "
              "projects here, so I can't see its code.")]
    if k:
        lines.append(k)
    lines.append("شو هي باختصار؟ وإذا عندك رابط توثيق الـAPI (أو رابط تجريبي) ابعتلي ياه."
                 if ar else "What is it, in a line? If you have its API docs link (or a sandbox URL), send it.")
    if alias:
        lines.append(f"وبالكود مكتوب «{d.get('name') or rec.get('name')}/{alias}» — «{alias}» اسم تاني لنفس الخدمة؟"
                     if ar else f"The code also writes «{d.get('name') or rec.get('name')}/{alias}» — is «{alias}» "
                     "another name for the same service?")
    lines.append("(أو اكتب «كمّل» وبشتغل باللي لقيته بالكود)" if ar else "(or reply \"continue\" and I'll go with "
                 "what the code shows)")
    return "\n".join(lines)


def record_answer(doc: dict, rec_key: str, answer: str, *, by: str = "") -> dict:
    """PURE. The answer into the record (owner wins; «كمّل» = confirmed as the code shows)."""
    rec = next((r for r in doc.get("services") or [] if r.get("key") == rec_key), None)
    if rec is None:
        return doc
    clean, _cut = strip_secrets(answer)
    if _NOT_EXT.search(clean):
        return _reg.dismiss(doc, rec.get("name") or rec_key)[0]
    fields: dict = {"aliases": []}
    if not _CONTINUE.match(clean):
        urls = [u.rstrip(".,،") for u in _URL.findall(clean)]
        fields["openapi_url"] = next((u for u in urls if _SPEC_URL.search(u)), "")
        fields["sandbox_url"] = next((u for u in urls if u != fields["openapi_url"] and _SANDBOX.search(u)), "")
        what = clean
        for u in urls:
            what = what.replace(u, "")
        fields["what"] = re.sub(r"\s+", " ", what).strip(" ،,.")[:400]
        for a in (rec.get("discovered") or {}).get("maybe_aliases") or []:
            if a.lower() in clean.lower() and _YES_ALIAS.search(clean) and not _NO_ALIAS.search(clean):
                fields["aliases"].append(a)
    return _reg.upsert_owner(doc, rec.get("name") or rec_key, fields, by=by)


def clarified(original: str, rec: dict, answer: str) -> str:
    ans = strip_secrets(answer)[0].strip()
    said = "continue with what the code shows" if _CONTINUE.match(ans) else ans[:600]
    return (f"{str(original or '').strip()}\n\n{ANSWER_MARK} {rec.get('name')}: is an external service (not a repo "
            f"of this workspace). Owner: {said}")


async def ask(orch: Any, *, text: str, phone: str, channel: str, chat_id: str, tenant_id: str, workspace_id: str,
              lang: str = "en") -> bool:
    """Standalone request: open the ONE question. True = asked (the caller stops and closes its intake)."""
    try:
        if not enabled(tenant_id) or __import__("v2.thread_followup", fromlist=["_"]).current():
            return False
        doc = await asyncio.to_thread(_reg.load, tenant_id, workspace_id)
        rec = to_ask(doc, text)
        if rec is None:
            return False
        from clarification import state as _cs  # noqa: PLC0415
        from v2.orchestration import session_manager as _sm  # noqa: PLC0415
        msg = question(rec, lang, short=_short(tenant_id), doc=doc)
        clar = _cs.open_clarification(phone=phone, tenant_id=tenant_id, workspace_id=workspace_id, channel=channel,
                                      chat_id=chat_id, original_text=text, questions=[msg.splitlines()[0]],
                                      confidence=0.0)
        if not clar:
            return False
        _sm.update(clar, data={"clar_kind": KIND, "ext_key": rec["key"], "workspace_id": workspace_id})
        for r in doc.get("services") or []:
            if r.get("key") == rec["key"]:
                r["asked_at"] = time.time()
        await asyncio.to_thread(_reg.save, tenant_id, workspace_id, doc)
        await orch.wa_send(phone, msg, channel, chat_id)
        _log.info("external_service_asked", clar_sid=str(clar)[:16], service=rec.get("name"))
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("external_service_ask_failed", error=str(e)[:200])
        return False


def _data(session: Any) -> dict:
    import json  # noqa: PLC0415
    d = (session or {}).get("data") if isinstance(session, dict) else None
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except ValueError as e:
            _log.debug("external_session_data_unreadable", error=str(e)[:80])
            d = {}
    return d if isinstance(d, dict) else {}


def on_answer(pending: Any, text: str) -> Optional[str]:
    """clarification/gate hook: the clarified request when 'pending' is this question; None otherwise."""
    d = _data(pending)
    if d.get("clar_kind") != KIND:
        return None
    tenant = str((pending or {}).get("tenant_id") or "")
    ws = str(d.get("workspace_id") or (pending or {}).get("workspace_id") or "")
    rec: dict = {"name": d.get("ext_key") or "the service"}
    try:
        from clarification import state as _cs  # noqa: PLC0415
        _cs.record_answer_and_advance(session=pending, answer=strip_secrets(text)[0][:1000], next_questions=None,
                                      new_confidence=1.0)
    except Exception as e:  # noqa: BLE001
        _log.warning("external_service_record_failed", error=str(e)[:160])
    try:
        doc = _reg.load(tenant, ws, fresh=True)
        doc = record_answer(doc, str(d.get("ext_key") or ""), text, by=str((pending or {}).get("phone") or ""))
        _reg.save(tenant, ws, doc)
        rec = next((r for r in doc.get("services") or [] if r.get("key") == d.get("ext_key")), rec)
    except Exception as e:  # noqa: BLE001
        _log.warning("external_service_answer_store_failed", error=str(e)[:160])
    _log.info("external_service_answered", clar_sid=str((pending or {}).get("id") or "")[:16],
              cont=bool(_CONTINUE.match(str(text or ""))))
    return clarified(str(d.get("original_text") or (pending or {}).get("original_text") or ""), rec, text)


__all__ = ["ANSWER_MARK", "KIND", "added_reply", "ask", "clarified", "handle", "is_phrase", "known_line",
           "list_reply", "maybe_typed", "on_answer", "parse", "question", "record_answer", "strip_secrets", "to_ask"]
