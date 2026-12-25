"""v2/orchestration/hold_build_state.py — a draft PR held for «no build proof» says what Squad's build is doing NOW.

sq-banner-pr (owner 2026-11-24, acmeapp#150): the hold said «there is no proof yet that the code builds:
Squad has not built this change yet» while Squad's deferred build (the build runs after finalize, in
the background, capped at 45 min) had been queued at 13:45:48 and was running from 13:47:39. The same sentence stayed
for a build that ended WITHOUT a verdict (record_build 'timeout', a closed PR, no checkout, an internal error) — the
PR sat at «not built yet» for ever and nobody could tell why.

Here (, env > feature_flags row > on; "off" = the previous sentence):
  * of(analysis, project_id) — PURE: the deferred build's state for a hold row: {"build_state": "running",
    "build_since": epoch} while queued / running (and not stale), {"build_state": "done", "build_why": …} when it
    ended without a verdict;
  * why(row, lang) — PURE: the hold's «why» for that state in en / ar (MSA) / lev, or '' (→ the old sentence).
Fixed text, no model. Never raises.
"""
from __future__ import annotations

import time
from typing import Any

from observability.logging import get_logger

_log = get_logger("squadcode.hold_build_state")

_OFF = ("0", "off", "false", "no")
_PENDING = ("queued", "running")


def on() -> bool:
    return True


def of(analysis: Any, project_id: str, now: float | None = None) -> dict:
    """PURE (+flag). The deferred build's state for project_id's hold row, {} when unknown / flag off."""
    try:
        if not project_id or not on():
            return {}
        an = analysis if isinstance(analysis, dict) else {}
        st = an.get("final_nowait") if isinstance(an.get("final_nowait"), dict) else {}
        b = (st.get("builds") or {}).get(project_id)
        if not isinstance(b, dict):
            return {}
        from v2.orchestration.final_no_wait import build_dead  # noqa: PLC0415
        now = time.time() if now is None else now
        if b.get("state") in _PENDING and not build_dead(b, now):
            return {"build_state": "running", "build_since": int(float(b.get("at") or 0))}
        if b.get("state") == "done" and not str(b.get("verdict") or ""):
            return {"build_state": "done", "build_why": str(b.get("why") or "")[:160]}
    except Exception as e:  # noqa: BLE001
        _log.debug("hold_build_state.of_failed", error=type(e).__name__)
    return {}


def _hhmm(ts: Any) -> str:
    try:
        return time.strftime("%H:%M", time.gmtime(float(ts))) if float(ts or 0) > 0 else ""
    except (TypeError, ValueError) as e:
        _log.debug("hold_build_state.bad_time", error=type(e).__name__)
        return ""


_TIMEOUT = ("Squad's build of this change did not finish within its time limit, so it proves nothing yet",
            "لم يكتمل بناء Squad لهذا التعديل ضمن المهلة المحددة له، فلا يثبت شيئًا بعد",
            "بناء Squad ما خلص بالوقت المحدد، فلسّا ما بيثبت شي")
_NO_TESTS = ("Squad's build of this change passes, but the project's tests could not run in Squad's sandbox, so "
             "nothing proves the behaviour yet",
             "ينجح بناء Squad لهذا التعديل، لكن تعذّر تشغيل اختبارات المشروع في بيئة Squad، فلا شيء يثبت السلوك بعد",
             "بناء Squad نجح، بس اختبارات المشروع ما قدرت تشتغل ببيئة Squad، فلسّا ما في شي بيثبت إنه بيشتغل صح")
_ENDED = {
    "pr_closed": ("the pull request was closed before Squad's build of it finished",
                  "أُغلق طلب الدمج قبل أن يكتمل بناء Squad له",
                  "طلب الدمج انسكّر قبل ما يخلص بناء Squad"),
    "no_workspace": ("Squad's build could not check out this branch",
                     "تعذّر على بناء Squad جلب هذا الفرع",
                     "بناء Squad ما قدر يجيب هالفرع"),
}
_IDX = {"en": 0, "ar": 1, "msa": 1, "lev": 2}


def why(row: dict, lang: str = "en") -> str:
    """PURE (+flag). The hold's «why» for the deferred build's state, '' when there is nothing specific to say."""
    try:
        if not on():
            return ""
        r = row or {}
        lg = str(lang or "en").lower()
        i = _IDX.get(lg[:3], _IDX.get(lg[:2], 0))
        if str(r.get("build") or "") == "timeout":
            return _TIMEOUT[i]
        if str(r.get("build") or "") == "tests_unavailable":
            return _NO_TESTS[i]
        state = str(r.get("build_state") or "")
        if state == "running":
            t = _hhmm(r.get("build_since"))
            return (("Squad is building this change now" + (f" (started {t} UTC)" if t else "")
                     + "; there is no proof yet that the code builds"),
                    ("يبني Squad هذا التعديل الآن" + (f" (بدأ الساعة {t} بتوقيت UTC)" if t else "")
                     + "، ولا يوجد دليل بعد على أنّ الكود يُبنى"),
                    ("Squad عم يبنيه هلّق" + (f" (بلّش الساعة {t} UTC)" if t else "")
                     + "، ولسّا ما في دليل إنه بيبني"))[i]
        if state == "done":
            w = str(r.get("build_why") or "")
            if w == "timeout":
                return _TIMEOUT[i]
            if w in _ENDED:
                return _ENDED[w][i]
            code = f"\x60{w[:80]}\x60" if w else ""
            return (("Squad's build of this change ended without a result" + (f" ({code})" if code else "")),
                    ("انتهى بناء Squad لهذا التعديل دون نتيجة" + (f" ({code})" if code else "")),
                    ("بناء Squad خلص بلا نتيجة" + (f" ({code})" if code else "")))[i]
    except Exception as e:  # noqa: BLE001
        _log.debug("hold_build_state.why_failed", error=type(e).__name__)
    return ""


__all__ = ["on", "of", "why"]
