"""v2/step_post_owner.py — a step post («⚙️ الخطوة N من M: …») talks to the owner, in her chat dialect, in step order.

Owner, 2026-11-25 (Acme follow-up spec_79a55c5f7c6e454f, request thread 03:08–03:41 UTC): the eight step posts
were the planner's engineering brief in Modern Standard Arabic, full of internals —
    «… وإضافة نقاط إدارة لإنشاء الكوبون وتعديله … محمية بنفس حماية نقاط إدارة الفانل الأخرى (توكن مستخدم بدور مدير)»
    «… مع نقطتي قراءة وحفظ محميتين بتوكن مدير، وجعل حاسب الضريبة والإيصال …»
    «نقطة عرض السعر عند فتح صفحة الدفع تعيد المبلغ والعملة والسطور ومفتاح Stripe …»
    «الخلفية ترجع أصلاً لكل كوبون …»
— in a thread whose plan card spoke Levantine; and they arrived 2, 3, 6, 7, 4, 5, 8 because the
steps run in parallel DAG layers and each one posted the moment it started.

Rules (all tenants, all channels; flags default ON, "off" = the previous behaviour):
  step-post-owner owner_parts: the step's text is ONE short plain sentence — the step's own «done when» line
                      (the line the owner approved on the plan card) when it is plain, else the step description's
                      plain sentences (a sentence naming internals — admin endpoints, tokens, roles, the backend, an
                      API route, a code name — is dropped; a few internal nouns are said plainly: «نقاط إدارة X» →
                      «إدارة X», «حاسب الضريبة» → «حساب الضريبة», «نقطة عرض السعر» → «عرض السعر»), at most two
                      sentences. For an Arabic reader the title and the sentence then go through the SAME owner
                      register layer the plan card uses (owner_gate.to_register: MSA → the reader's stored dialect,
                      one model pass) and owner_vocab (her own words, no «أفضل تخمين», no «الوكيل»).
  step-post-order OrderGate: a step post is held until every lower-numbered step of the same spec has been posted
                      (or was settled without a post: skipped / failed before it started); then the held posts go out
                      in step order. A held step that already finished goes out with its outcome, exactly once.
                      Safety: a post held longer than SQ_STEP_POST_HOLD_MAX_S (45 min) is let out at the next step
                      event, and the DAG driver / finalize flush every held post.
PURE helpers + an in-process gate; never raise.
"""
from __future__ import annotations

import os
import re
import time
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.step_post_owner")

_OFF = ("0", "off", "false", "no")
_AR = re.compile("[\u0621-\u064A]")


def _flag(name: str, tenant_id: str = "") -> bool:
    try:
        from flags.service import env_or_flag  # noqa: PLC0415
        v = env_or_flag(name, "on", tenant_id=tenant_id or None)
    except Exception as e:  # noqa: BLE001 — flag store down → env / default on
        _log.debug("step_post_owner.flag_read_failed", flag=name, error=type(e).__name__)
        v = os.getenv(name, "on") or "on"
    return str(v if v is not None else "on").strip().lower() not in _OFF


# ── 1. the plain text ─────────────────────────────────────────────────────────────────────────────────────────
# a sentence carrying one of these is about HOW Squad builds it, not what the owner gets → dropped
_AR_DROP = re.compile(
    "توكن|رمز (?:الدخول|المصادقة|الوصول)|بدور (?:مدير|أدمن)|محمي(?:ة|تين|ين)? بنفس حماية|محمي(?:ة|تين|ين)? بتوكن|"
    "نقطة نهاية|نقاط النهاية|نقاط نهاية|نقطتي|واجهة برمجة|الواجهة البرمجية|ترحيل|ملف تغيير قاعدة البيانات|"
    "الاستدعاء|استدعاء|الاستجابة|استجابة|ملاحظة:|لا تبحث عنه|في مكانه|في مكانها|مكوّنات النظام التصميمي|"
    "الخلفية|الواجهة الأمامية|الباك ?إند|الفرونت ?إند|السيرفر|الخادم")
_EN_DROP = re.compile(r"(?i)\b(?:token|endpoint|api|route|middleware|migration|dto|controller|backend|frontend|"
                      r"server|schema|payload|response|request body|auth(?:orization)?|role|in place)\b")
# internal nouns said plainly (kept meaning; applied before the drop test)
_AR_PLAIN = (
    (re.compile("نقاط إدارة"), "إدارة"), (re.compile("نقطة إدارة"), "إدارة"),
    (re.compile("نقطة عرض السعر"), "عرض السعر"), (re.compile("حاسب الضريبة"), "حساب الضريبة"),
    (re.compile("حاسبة الضريبة"), "حساب الضريبة"), (re.compile("(?<![\u0621-\u064A])نموذج الكوبون"), "الكوبون"),
)
# Squad's own spec wording (the planner's executor brief, live run #2: «There must be exactly one such script in the
# repository — if an open change for it already exists, extend that change rather than adding a second parallel
# version.», «add the hello.py script the requester asked for») is never shown to the requester
_EN_SPEC = re.compile(r"(?i)\b(?:the requester|requester's|exactly one such|parallel version|an open change|"
                      r"extend that change|existing open change|plain python interpreter|no extra packages|"
                      r"executor|the planner|this todo|this step must)\b")
_SENT = re.compile(r"(?<=[.!?؟؛])\s+")
_PAREN_CODE = re.compile(r"\s*\((?:ملاحظة:[^()\n]*|[^()\n]*[A-Za-z]{3,}[^()\n]*)\)")
_MAX_CHARS = 240


def _code_terms(text: str) -> list:
    try:
        from v2 import step_plain as _sp  # noqa: PLC0415
        return _sp.code_terms(text)
    except Exception as e:  # noqa: BLE001
        _log.debug("step_post_owner.code_terms_failed", error=type(e).__name__)
        return []


def _data(todo: Optional[dict]) -> dict:
    d = (todo or {}).get("data") or {}
    if isinstance(d, str):
        import json  # noqa: PLC0415
        try:
            d = json.loads(d)
        except ValueError as e:
            _log.debug("step_post_owner.bad_todo_data", error=type(e).__name__)
            d = {}
    return d if isinstance(d, dict) else {}


def _plain_nouns(s: str) -> str:
    for rx, rep in _AR_PLAIN:
        s = rx.sub(rep, s)
    return s


def _unkeep(s: str, keep: tuple) -> str:
    """s with the requester's own words (her file / code names, «squad-core») blanked: they are not internals."""
    for k in sorted({x for x in keep or () if x and len(x) >= 3}, key=len, reverse=True):
        s = re.sub(r"(?<![\w])" + re.escape(k) + r"(?![\w])", "x", s)
    return s


def internal(sentence: str, keep: tuple = ()) -> bool:
    """PURE. The sentence talks about Squad's / the code's internals (the requester's own words in keep excepted)."""
    s = _unkeep(sentence or "", keep)
    if _EN_SPEC.search(s):
        return True
    if _AR.search(s):
        if _AR_DROP.search(s):
            return True
        latin = [w for w in re.findall(r"[A-Za-z][A-Za-z0-9_]{2,}", s) if w.lower() not in ("stripe",)]
        return bool(_code_terms(s)) or bool(_EN_DROP.search(" ".join(latin)))
    return bool(_EN_DROP.search(s)) or bool(_code_terms(s))


def plain_sentence(text: str, keep: tuple = ()) -> str:
    """PURE. The plain sentences of a step text (internals dropped, at most two, ≤ 240 chars); '' when none."""
    t = _PAREN_CODE.sub("", _plain_nouns(str(text or "")))
    t = re.sub(r"\s+", " ", t).strip()
    if not t:
        return ""
    kept: list = []
    for s in _SENT.split(t):
        s = s.strip()
        if not s or internal(s, keep):
            continue
        if kept and len(" ".join(kept)) + len(s) > _MAX_CHARS:
            break
        kept.append(s)
        if len(kept) >= 2:
            break
    out = " ".join(kept).strip()
    if len(out) > _MAX_CHARS:
        out = out[:_MAX_CHARS].rsplit(" ", 1)[0].rstrip(" ،,;؛:") + "…"
    return out


def plain_title(title: str) -> str:
    """PURE. The title without a project prefix («Main App:», «V1:») and with internal nouns said plainly."""
    t = str(title or "").strip()
    try:
        from v2 import plan_card_owner as _pco  # noqa: PLC0415
        t = _pco.plain_title(t)
    except Exception as e:  # noqa: BLE001
        _log.debug("step_post_owner.title_prefix_failed", error=type(e).__name__)
    t = _PAREN_CODE.sub("", _plain_nouns(t))
    return re.sub(r"\s+", " ", t).strip()


def owner_parts(title: str, desc: str, todo: Optional[dict] = None, keep: tuple = ()) -> tuple:
    """PURE. (title, one short plain sentence) for the step post. The «done when» line wins when it is plain.
    keep = the requester's own words (owner_internals.requester_terms) — never a reason to drop a sentence."""
    try:
        nt = plain_title(title)
        d = _data(todo)
        dw = str(d.get("done_when") or (todo or {}).get("acceptance") or "").strip()
        body = plain_sentence(dw, keep) if dw else ""
        if not body:
            body = plain_sentence(desc, keep)
        if body and nt and body.rstrip(".") == nt.rstrip("."):
            body = ""
        return nt, body
    except Exception as e:  # noqa: BLE001
        _log.warning("step_post_owner.parts_failed", error=type(e).__name__)
        return title, desc


def dialect_for(session: Optional[dict]) -> str:
    """The reader's stored Arabic dialect key (translate_polish: stored SQ_AR_DIALECT, else the product register)."""
    try:
        from v2 import translate_polish as _tp  # noqa: PLC0415
        s = session or {}
        return _tp.arabic_dialect(user_id=str(s.get("phone") or ""), tenant_id=str(s.get("tenant_id") or "")) or "msa"
    except Exception as e:  # noqa: BLE001
        _log.debug("step_post_owner.dialect_failed", error=type(e).__name__)
        return "msa"


async def in_register(parts: list, dialect: str, *, rewrite=None) -> list:
    """The Arabic parts in the reader's register (owner_gate.to_register — the plan card's layer). Never raises."""
    try:
        from v2 import owner_gate as _og  # noqa: PLC0415
        todo = [p for p in parts if p and _og.needs_register(p, dialect)]
        if not todo:
            return list(parts)
        got = await _og.to_register(todo, dialect, rewrite=rewrite)
        return [got.get(p, p) if p else p for p in parts]
    except Exception as e:  # noqa: BLE001
        _log.warning("step_post_owner.register_failed", error=type(e).__name__)
        return list(parts)


def owner_words(text: str, session: Optional[dict]) -> str:
    try:
        from v2 import owner_vocab as _ov  # noqa: PLC0415
        return _ov.for_session(text, session) or text
    except Exception as e:  # noqa: BLE001
        _log.debug("step_post_owner.vocab_failed", error=type(e).__name__)
        return text


# ── 2. the order gate ─────────────────────────────────────────────────────────────────────────────────────────
def hold_max_s() -> float:
    try:
        return float(os.getenv("SQ_STEP_POST_HOLD_MAX_S", "2700") or 2700)
    except ValueError as e:
        _log.debug("step_post_owner.bad_hold_max", error=type(e).__name__)
        return 2700.0


class OrderGate:
    """In-process: per spec, which step numbers are on screen (or settled without a post) and which posts wait.
    A held item is a dict carrying at least {idx, todo_id}; the caller posts what release() hands back."""

    def __init__(self) -> None:
        self._s: dict = {}

    def _st(self, spec_id: str) -> dict:
        st = self._s.get(spec_id)
        if st is None:
            if len(self._s) > 500:
                self._s.clear()
            st = self._s[spec_id] = {"settled": set(), "held": {}, "inflight": set()}
        return st

    def known(self, spec_id: str) -> bool:
        return spec_id in self._s

    def seed(self, spec_id: str, settled_idxs) -> None:
        self._st(spec_id)["settled"].update(int(i) for i in settled_idxs or [])

    def settle(self, spec_id: str, idx: int) -> None:
        st = self._st(spec_id)
        st["settled"].add(int(idx))
        st["held"].pop(int(idx), None)
        st["inflight"].discard(int(idx))

    def has_held(self, spec_id: str) -> bool:
        return bool((self._s.get(spec_id) or {}).get("held"))

    def may_post(self, spec_id: str, idx: int) -> bool:
        st = self._st(spec_id)
        return all(j in st["settled"] for j in range(int(idx)))

    def hold(self, spec_id: str, item: dict, now: Optional[float] = None) -> None:
        st = self._st(spec_id)
        cur = st["held"].get(int(item["idx"])) or {}
        st["held"][int(item["idx"])] = {**cur, **item, "since": cur.get("since") or (now or time.time())}

    def held(self, spec_id: str, todo_id: str = "", idx: Optional[int] = None) -> Optional[dict]:
        st = self._s.get(spec_id) or {}
        for i, it in (st.get("held") or {}).items():
            if (todo_id and it.get("todo_id") == todo_id) or (idx is not None and i == int(idx)):
                return it
        return None

    def release(self, spec_id: str, *, now: Optional[float] = None, everything: bool = False) -> list:
        """The held items that may go out now, in step order (popped → in flight until settle()). A held item past
        the hold limit goes out too (never stuck behind a step that will never post); everything=True: all of
        them (the run ended). A step that starts while a lower one is in flight waits too (may_post)."""
        st = self._s.get(spec_id)
        if not st or not st["held"]:
            return []
        out: list = []
        now = now or time.time()
        for i in sorted(st["held"]):
            it = st["held"][i]
            late = (now - float(it.get("since") or now)) > hold_max_s()
            if not (everything or late or all(j in st["settled"] or j in st["inflight"] for j in range(i))):
                continue
            out.append(st["held"].pop(i))
            st["inflight"].add(i)
        return out


GATE = OrderGate()

__all__ = ["GATE", "OrderGate", "dialect_for", "in_register", "internal",
           "owner_parts", "owner_words", "plain_sentence", "plain_title"]
