"""v2/report_first.py — honour "report first / wait for my approval" requests.

Spike 2026-12-13 (spec fce5b15d): the owner wrote «First report the findings …
Wait for approval before implementation». Intake turned it into implementation
acceptance criteria and Squad shipped a 72+/77- contract change that was never
merged. Root cause = intake, not execution.

Rule:
  * detect()  — PURE, EN + AR: an explicit approval gate before implementing
                («wait for approval», «report first … before implementing»,
                «لا تنفذ قبل موافقتي», «اعرض النتائج أولاً وانتظر الموافقة» …).
                "investigate first" alone keeps the work intent (no gate).
  * apply()   — spec-gen post-parse: the spec becomes ONE report-only step
                (type verification) whose acceptance criteria are the report,
                never an implementation.
  * the pipeline hook (v2/single_agent/hook.py) answers it with a read-only
    findings report in the request's thread and opens no PR.
"""
from __future__ import annotations

import re

from observability.logging import get_logger

_log = get_logger("squadcode.report_first")

MARK = "[squad:report-only]"

_EN = re.compile(
    r"(wait(?:ing)?\s+for\s+(?:my|our)\s+(?:approval|confirmation|go[- ]ahead|ok\b|sign[- ]off)"
    r"|wait\s+for\s+(?:an?\s+|the\s+)?(?:approval|confirmation|go[- ]ahead|sign[- ]off)\s+before\s+(?:any\s+|you\s+)?"
    r"(?:implement|chang|cod|fix|start|proceed|mak|touch)"
    r"|(?:do\s*n[o']t|don't|never)\s+(?:implement|change|start|fix|touch|code)\w*\s+(?:anything\s+)?(?:until|before|unless)\s+"
    r"(?:i|we)\b"
    r"|(?:report|share|send|show)\s+(?:me\s+|us\s+)?(?:the\s+|your\s+)?(?:findings|analysis|report|results)\s+first\b.{0,120}?"
    r"(?:approv|confirm|then\s+(?:i|we)\s+(?:will\s+)?decide)"
    r"|(?:only|just)\s+(?:report|investigate|analy[sz]e)\b.{0,40}?\b(?:no|without)\s+(?:code\s+)?changes?)",
    re.I | re.S)
_AR = re.compile(
    r"((?:انتظر|استنى|استنا|بانتظار|ننتظر|نستنى)\s*(?:\S+\s+){0,2}?(?:موافقتي|موافقتنا|تأكيدي|تأكيدنا|إذني|اذني|موافقة\s*مني)"
    r"|(?:لا|ما|بلاش)\s*ت?(?:نفذ|نفّذ|عدل|عدّل|غير|غيّر|بلش|بدأ|شتغل)\S*\s+(?:\S+\s+){0,3}?(?:قبل|لحد|لحتى|حتى|الا|إلا)\s*"
    r"(?:ما\s+)?(?:أوافق|اوافق|نوافق|وافق|موافقتي|موافقتنا|تأكيدي)"
    r"|(?:قدّم|قدم|ارسل|أرسل|ابعت|اعرض|اكتب)\s*(?:لي\s+)?(?:التقرير|تقرير|النتائج|نتائج)\s*(?:\S+\s+){0,4}?"
    r"(?:أولا|أولاً|اولا|بالأول|بالاول).{0,80}?(?:موافق|وافق|قرر|نقرر|أقرر))",
    re.S)


def on() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001 — a flag read never breaks intake
        _log.debug("report_first.flag_read_failed", error=type(e).__name__)
        return True


def detect(text: str) -> bool:
    """PURE. True when the owner explicitly gates implementation on approval."""
    t = str(text or "")
    return bool(_EN.search(t) or _AR.search(t))


def criteria_for(lang_ar: bool) -> list[str]:
    if lang_ar:
        return ["تقرير بالنتائج يجيب عن كل نقطة في الطلب (الملفات والأسباب والتغيير المقترح ومخاطره).",
                "لا يتغير أي كود قبل موافقة صاحب الطلب على التنفيذ."]
    return ["A findings report answers every point of the request (files, root cause, the proposed "
            "change and its risks).",
            "No code is changed until the owner approves the implementation."]


def apply(parsed: dict, message: str, tenant_id: str = "") -> bool:
    """spec-gen post-parse hook: a report-first request becomes ONE report-only step
    with report acceptance criteria. Mutates `parsed`; returns True when applied.
    Never raises."""
    try:
        if not (isinstance(parsed, dict) and on() and detect(message)):
            return False
        todos = parsed.get("todos") or []
        pids: list = []
        for t in todos:
            for p in (t.get("project_ids") or []) if isinstance(t, dict) else []:
                if p and p not in pids:
                    pids.append(p)
        pids = pids or list(parsed.get("edit_project_ids") or [])
        ar = bool(re.search(r"[\u0600-\u06FF]", str(message or "")))
        crit = criteria_for(ar)
        title = "تقرير بالنتائج (بدون تعديل كود)" if ar else "Findings report (no code changes)"
        first = todos[0] if todos and isinstance(todos[0], dict) else {}
        sid = str(first.get("id") or "t1")
        parsed["todos"] = [{
            "description": (f"{MARK} The owner asked for a findings report FIRST and will approve any "
                            "implementation later. Investigate and report: what was found (files, code "
                            "facts), the root cause, and the proposed change with its risks. Do NOT "
                            "change any file."),
            "acceptance": crit[0], "project_ids": pids, "reference_project_ids": [],
            "id": sid, "covers": [],
            "data": {"stable_id": sid, "title": title, "todo_type": "verification",
                     "primary_artifact": title, "done_when": crit[1], "risk": "low",
                     "edit_project_ids": pids, "depends_on_todos": [], "touches_files_glob": [],
                     "report_only": True},
        }]
        parsed["acceptance_criteria"] = crit
        parsed["acceptance_criteria_structured"] = [
            {"criterion": c, "covered_by_todo_titles": [title]} for c in crit]
        parsed["contracts"], parsed["dag"] = [], []
        parsed["report_first"] = True
        _log.info("report_first.applied", tenant_id=(tenant_id or "")[:32], dropped_todos=len(todos),
                  projects=len(pids))
        return True
    except Exception as e:  # noqa: BLE001 — never break spec generation
        _log.warning("report_first.apply_failed", error=str(e)[:200])
        return False
