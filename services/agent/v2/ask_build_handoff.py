"""v2/ask_build_handoff.py — continue an /ask (or /analyze) answer into a build.

Live case 2026-11-24 10:57 (Acme, Slack DM, ASK-CP8VYY): the /ask footer was
`_Saved as `ASK-…`. Reply `/build ASK-…` …_` (italic + code). Copying it gave the text
«_`/build ASK-CP8VYY`_», which is not a slash command (leading _), so it became a NEW
request → discovery → a clarifying question about «cancel the build»; then
/sq-build _`ASK-CP8VYY`_ looked the ref up WITH the markdown characters → «no saved
analysis, run /analyze first» although the ASK row existed.

This module:
  * clean_ref()        — the bare AN-/ASK- code out of any formatting (_ * ~ backticks, quotes …)
  * unwrap_command()   — «_`/build X`_» → the plain slash command
  * is_continue()      — a plain «كمّل» / «نفّذ» / «ابني» / "build it" / "go ahead" …
  * rewrite_inbound()  — the plain-message hook (commands adapter): a wrapped command is
                         unwrapped; a plain continue right after the person's latest saved
                         answer becomes /build <that ref> — never a new request, never a
                         clarifying question.
  * remember_ask() / last_ask() — the last /ask question+answer per person, so /build can
                         re-derive the request itself when the saved row is not available.
Never raises.
"""
from __future__ import annotations

import re
import time
import unicodedata
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.ask_build_handoff")

_OFF = ("0", "off", "false", "no", "disabled")
# A plain continue only binds to an answer the person got recently.
CONTINUE_WINDOW_H = 24
_META_KEY = "last_ask"

_REF_RE = re.compile(r"(?<![A-Za-z0-9])((?:ASK|AN)-[0-9A-Za-z]{4,10})(?![A-Za-z0-9])", re.IGNORECASE)
# formatting characters people carry over when they copy a chat line
_WRAP = "_*~`'\"«»“”‘’„>|.,،!?؟ \t\r\n\u200e\u200f\u200b\u00a0"
_MD_WRAP = "_*~`'\"«»“”‘’„>| \t\r\n\u200e\u200f\u200b\u00a0"   # formatting only, keeps «?»


def enabled() -> bool:
    return True


# ── refs + wrapped commands ───────────────────────────────────────────

def clean_ref(raw: str) -> str:
    """_`ASK-cp8vyy`_ → 'ASK-CP8VYY'. Falls back to the stripped, upper-cased input."""
    s = raw or ""
    m = _REF_RE.search(s)
    if m:
        return m.group(1).upper()
    return s.strip(_WRAP).replace("`", "").replace("*", "").strip().upper()


def find_ref(text: str) -> str:
    m = _REF_RE.search(text or "")
    return m.group(1).upper() if m else ""


def unwrap_command(text: str) -> Optional[str]:
    """«_`/build ASK-X`_» → '/build ASK-X'. None when the text is already a plain command
    or is not a (wrapped) command at all."""
    s = (text or "").strip()
    if not s or s.startswith("/") or "\n" in s:
        return None
    inner = s.strip(_MD_WRAP)
    if not inner.startswith("/") or len(inner) > 300:
        return None
    inner = inner.replace("`", "").replace("*", "")
    inner = re.sub(r"_+(?=\s|$)", "", inner).strip()
    return inner or None


# ── plain «continue» phrases ──────────────────────────────────────────

_AR_DIAC = re.compile(r"[\u064B-\u0652\u0670\u0640]")   # tashkeel + tatweel


def _norm(text: str) -> str:
    s = unicodedata.normalize("NFKC", text or "").lower()
    s = _AR_DIAC.sub("", s)
    s = s.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا").replace("ى", "ي").replace("ة", "ه")
    s = _REF_RE.sub(" ", s)
    s = re.sub(r"/(sq-)?build\b", " ", s)
    s = re.sub(r"[^\w\s'-]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


_VERBS = {
    # ar (normalized: no tashkeel, ا for أإآ, ي for ى, ه for ة)
    "كمل", "كملها", "كمله", "كملي", "اكمل", "تابع", "تابعها",
    "نفذ", "نفذها", "نفذه", "نفذي", "ابني", "ابنيها", "ابنيه", "ابن", "ابنها", "ابنه",
    "ابدا", "ابدء", "ابدا فيها", "ابدا بالتنفيذ", "اشتغل", "اشتغل عليها", "اشتغل عليه",
    "طبق", "طبقها", "طبقه", "سويها", "سويه", "اعملها", "اعمله", "امشي", "امشي فيها",
    "يلا", "تمم", "كمل عليها", "كمل فيها",
    # en
    "build", "build it", "go", "go ahead", "continue", "proceed",
    "do it", "implement", "implement it", "start", "start building",
    "start it", "ship it", "make it", "go on", "carry on",
    # tr / de / es / fr / pt
    "devam", "devam et", "yap", "uygula", "başla", "basla", "weiter", "mach", "mach es",
    "bau es", "los", "continúa", "continua", "hazlo", "constrúyelo", "construyelo",
    "vas-y", "vas y", "construis", "faz", "faça", "faca", "constrói", "constroi",
    # fa / zh
    "ادامه", "ادامه بده", "بساز", "继续", "开始", "构建",
}
_LEAD = {"يلا", "تمام", "اوكي", "اوك", "طيب", "اي", "ايوا", "ايه", "نعم", "حسنا", "خلص", "ok", "okay",
         "yes", "yeah", "sure", "great", "please", "now", "then", "so", "tamam", "evet", "ja",
         "sí", "si", "oui", "sim"}
_TAIL = {"please", "now", "pls", "plz", "لو سمحت", "من فضلك", "الان", "هلق", "هلا", "هسه", "هسا",
         "بليز", "الحين", "lütfen", "bitte", "por favor", "stp"}
_OBJ = {"الخطه", "الحل", "الطلب", "هاد", "هذا", "هيك", "it", "this", "that", "the plan",
        "the fix", "the solution", "plan"}


def is_continue(text: str) -> bool:
    """A short plain «go on and build it» message (any of our languages)."""
    s = _norm(text)
    if not s or len(s) > 60:
        return False
    words = s.split()
    if len(words) > 6:
        return False
    while len(words) > 1 and words[0] in _LEAD:
        words = words[1:]
    changed = True
    while changed and len(words) > 1:
        changed = False
        for t in sorted(_TAIL, key=len, reverse=True):
            tw = t.split()
            if len(words) > len(tw) and words[-len(tw):] == tw:
                words = words[: -len(tw)]
                changed = True
                break
    core = " ".join(words)
    if core in _VERBS:
        return True
    for o in sorted(_OBJ, key=len, reverse=True):
        if core.endswith(" " + o) and core[: -len(o) - 1] in _VERBS:
            return True
    return False


# ── the person's latest saved answer ──────────────────────────────────

def latest_saved(tenant_id: str, phone: str, hours: int = CONTINUE_WINDOW_H) -> Optional[dict]:
    if not tenant_id or not phone:
        return None
    try:
        from v2 import analysis_store  # noqa: PLC0415
        return analysis_store.latest_for_phone(tenant_id, phone, hours=hours)
    except Exception as e:  # noqa: BLE001
        _log.debug("ask_build_handoff.latest_failed", error=type(e).__name__)
        return None


def _ts(v) -> float:
    try:
        return v.timestamp() if hasattr(v, "timestamp") else float(v or 0)
    except (TypeError, ValueError) as e:
        _log.debug("ask_build.ts_unreadable", error=type(e).__name__)
        return 0.0


def _session_newer_than(tenant_id: str, phone: str, since: float) -> bool:
    """True when the person has an open request that moved AFTER the saved answer — a plain
    «كمّل» then belongs to that request, not to the answer."""
    try:
        from v2.orchestration import session_manager  # noqa: PLC0415
        s = session_manager.get_active_session(phone, tenant_id)
    except Exception as e:  # noqa: BLE001
        _log.debug("ask_build_handoff.session_lookup_failed", error=type(e).__name__)
        return False
    if not s:
        return False
    return _ts(s.get("updated_at") or s.get("created_at")) > since


def rewrite_inbound(*, text: str, phone: str, tenant_id: str) -> Optional[str]:
    """The text the command layer should dispatch instead, or None (= unchanged)."""
    try:
        if not text or not enabled():
            return None
        cmd = unwrap_command(text)
        if cmd:
            _log.info("ask_build.unwrapped_command", tenant_id=tenant_id,
                      command=cmd.split()[0][:20])
            return cmd
        if text.lstrip().startswith("/"):
            return None
        if not is_continue(text):
            return None
        ref = find_ref(text)
        if ref:
            _log.info("ask_build.continue", tenant_id=tenant_id, ref=ref, how="named")
            return f"/build {ref}"
        row = latest_saved(tenant_id, phone)
        if not row or not row.get("ref_code"):
            return None
        if _session_newer_than(tenant_id, phone, _ts(row.get("created_at"))):
            return None
        _log.info("ask_build.continue", tenant_id=tenant_id, ref=row["ref_code"], how="latest")
        return f"/build {row['ref_code']}"
    except Exception as e:  # noqa: BLE001
        _log.warning("ask_build.rewrite_failed", error=str(e)[:200])
        return None


# ── last /ask per person (for re-deriving when the row is unavailable) ──

def remember_ask(phone: str, *, tenant_id: str, question: str, answer: str = "",
                 ref: str = "", lang: str = "") -> None:
    if not phone or not question or not enabled():
        return
    try:
        from agent import session as sess  # noqa: PLC0415
        sess.set_meta(phone, _META_KEY, {
            "tenant_id": tenant_id, "question": question[:4000], "answer": (answer or "")[:8000],
            "ref": ref, "lang": lang, "ts": time.time(),
        })
    except Exception as e:  # noqa: BLE001
        _log.debug("ask_build.remember_failed", error=type(e).__name__)


def last_ask(phone: str, tenant_id: str, hours: int = CONTINUE_WINDOW_H) -> Optional[dict]:
    try:
        from agent import session as sess  # noqa: PLC0415
        v = sess.get_meta(phone, _META_KEY) or None
    except Exception as e:  # noqa: BLE001
        _log.debug("ask_build.last_ask_failed", error=type(e).__name__)
        return None
    if not isinstance(v, dict) or not v.get("question"):
        return None
    if tenant_id and v.get("tenant_id") and v["tenant_id"] != tenant_id:
        return None
    if time.time() - float(v.get("ts") or 0) > hours * 3600:
        return None
    return v


def qa_answer(report: dict) -> str:
    qa = (report or {}).get("qa") or {}
    return (qa.get("answer") or "").strip() if isinstance(qa, dict) else ""


def grounding_with_qa(raw: str, question: str, answer: str) -> str:
    """Put the person's question and the saved answer in front of the planner's grounding."""
    if not answer or answer[:200] in (raw or ""):
        return raw
    head = f"Owner question:\n{question.strip()}\n\nSaved answer (what to build from):\n{answer.strip()}"
    return head + ("\n\n" + raw if raw else "")
